"""Read-only deadline preview for standard Moodle assignments and quizzes."""

import json
import os
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error, sync_playwright

from auth_probe import PORTALS, check


COURSES = {
    "IBSIB": (6151, 3290, 6116, 6325, 6288, 6133, 6121, 6297),
    "LMS": (20240, 20247, 20471, 20246, 20154, 20139, 20135, 20136, 20437),
    "HUM": (12720,),
}
ACTIVITY_PATH = re.compile(r"/mod/(assign|quiz)/view\.php")
DUE = {
    "assign": re.compile(r"^(?:Срок сдачи|Due(?: date)?)\s*:\s*(.+)$", re.I | re.M),
    "quiz": re.compile(r"^(?:Закрывается|Закрыт[оа]?|Closes?|Closed)\s*:\s*(.+)$", re.I | re.M),
}
OPENING = {
    "assign": re.compile(
        r"^(?:Открыто(?: с)?|Открывается|Открытие(?: задания)?|Начало при[её]ма (?:ответов|работ)|"
        r"(?:Разрешить )?отправк[ау] (?:ответов )?с|Ответы принимаются с|Allow submissions from|"
        r"Submissions? (?:open(?:ed)?|start(?:ed)?)|(?:Assignment )?Open(?:s|ed)?)\s*:\s*(.+)$",
        re.I | re.M,
    ),
    "quiz": re.compile(
        r"^(?:Открывается|Открыт[оа]?|Открытие(?: теста)?|Начало тестирования|"
        r"(?:Quiz )?Open(?:s|ed)?)\s*:\s*(.+)$", re.I | re.M,
    ),
}
SUBMISSION = re.compile(
    r"^(?:Состояние ответа на задание|Статус отправки|Submission status)"
    r"[^\S\r\n]*:?[^\S\r\n]*(?:\n[^\S\r\n]*)?([^\r\n]+)$",
    re.I | re.M,
)
SUBMITTED = re.compile(
    r"^(?:Отправлено для оценивания|Отправлено на оценку|Submitted for grading)$",
    re.I,
)


QUIZ_FINISHED = re.compile(
    r"^(?:Состояние|Статус|State|Status)[^\S\r\n]*:?[^\S\r\n]*\n?"
    r"[^\S\r\n]*(?:Завершен[аоы]?|Завершён[аоы]?|Finished|Submitted)\s*$",
    re.I | re.M,
)
QUIZ_ATTEMPTS = re.compile(
    r"^(?:Ваши попытки|Your attempts|Summary of your previous attempts)\s*$",
    re.I | re.M,
)


def changes(previous, current):
    if previous is None:
        return ["Сохранён первый снимок для сравнения при следующем запуске.", ""]
    rows = ["## Изменения с предыдущей успешной проверки", ""]
    completed = 0
    for key, item in sorted(current.items()):
        old = previous.get(key)
        if item["status"] == "completed":
            completed += bool(old and old["status"] != "completed")
            continue
        label = f"[{item['label']}]({item['url']})"
        if old is None:
            rows.append(f"- Новая активность: {label} · {item['deadline'] or 'срок не указан'}")
            continue
        if old["deadline"] != item["deadline"]:
            rows.append(f"- Срок изменился: {label} · {old['deadline'] or 'без срока'} → "
                        f"{item['deadline'] or 'без срока'}")
        if old["status"] != item["status"]:
            rows.append(f"- Статус изменился: {label} · "
                        f"{STATUS[old['status']]} → {STATUS[item['status']]}")
    if completed:
        rows.append(f"- Зафиксирована сдача активностей: {completed}.")
    missing = sum(key not in current and item["status"] != "completed"
                  for key, item in previous.items())
    if missing:
        rows.append(f"- Активностей из прошлого снимка больше не видно: {missing}.")
    return [*rows, ""] if len(rows) > 2 else [*rows, "Изменений нет.", ""]


STATUS = {
    "completed": "Сдано",
    "pending": "Ответ ещё не отправлен",
    "unknown": "Статус требует проверки",
    "inaccessible": "Требуется зачисление на курс",
}


def read_page(page, url, path):
    target = urlsplit(url)
    retryable = {408, 429, 500, 502, 503, 504}
    for attempt in range(2):
        try:
            response = page.goto(url, wait_until="domcontentloaded")
            code = response.status if response is not None else None
            problem = f"HTTP {code}" if code is not None else "NO_HTTP_RESPONSE"
            retry = code is None or code in retryable
        except Error:
            problem, retry, code = "NAVIGATION_ERROR", True, None
        if code is not None and 200 <= code < 300:
            break
        if not retry or attempt == 1:
            return problem
        time.sleep(2)

    current = urlsplit(page.url)
    if current.path.startswith("/login") or page.locator("body.notloggedin, form#login").count():
        return "LOGIN_REQUIRED"
    if (
        ACTIVITY_PATH.fullmatch(path)
        and (current.scheme, current.netloc, current.path)
        == (target.scheme, target.netloc, "/enrol/index.php")
        and page.locator('a[href*="/login/logout.php"][href*="sesskey="]').count()
    ):
        return "COURSE_ENROLMENT_REQUIRED"
    if (
        (current.scheme, current.netloc, current.path) != (target.scheme, target.netloc, path)
        or parse_qs(current.query).get("id") != parse_qs(target.query).get("id")
    ):
        return "UNEXPECTED_REDIRECT"
    if not page.locator('a[href*="/login/logout.php"][href*="sesskey="]').count():
        return "AUTHENTICATION_NOT_CONFIRMED"
    return None


def discover_courses(page):
    """Use the same read-only Moodle service as the course overview."""
    try:
        page.wait_for_function("typeof window.require === 'function'", timeout=12_000)
        return page.evaluate("""async () => {
            let timer;
            try {
                const timeout = new Promise((_, reject) => {
                    timer = setTimeout(() => reject(new Error('Course list timed out')), 25000);
                });
                const fetchCourses = async () => {
                    const ajax = await new Promise((resolve, reject) =>
                        window.require(['core/ajax'], resolve, reject));
                    const courses = new Map();
                    let offset = 0;
                    for (let pageNumber = 0; pageNumber < 100; pageNumber++) {
                        const result = await ajax.call([{
                            methodname: 'core_course_get_enrolled_courses_by_timeline_classification',
                            args: { classification: 'allincludinghidden', limit: 50, offset }
                        }])[0];
                        if (!Array.isArray(result?.courses) || !Number.isInteger(result.nextoffset)) {
                            return null;
                        }
                        if (!result.courses.length) {
                            return Object.fromEntries(courses);
                        }
                        if (result.nextoffset <= offset) {
                            return null;
                        }
                        for (const course of result.courses) {
                            if (!Number.isInteger(course.id) || course.id < 1) return null;
                            courses.set(course.id, course.fullname || course.displayname || '');
                        }
                        offset = result.nextoffset;
                    }
                    return null;
                };
                return await Promise.race([fetchCourses(), timeout]);
            } catch {
                return null;
            } finally {
                clearTimeout(timer);
            }
        }""")
    except Error:
        return None


def scan(page, name, host, output, snapshot):
    origin = f"https://{host}"
    activities = {}
    errors = []
    enrolled = discover_courses(page)
    known = set(COURSES[name])
    found = {int(course) for course in (enrolled or {})}
    print(f"{name}: COURSES_DISCOVERED={len(found)} NEW_COURSES={len(found - known)}"
          if enrolled is not None else f"{name}: COURSE_DISCOVERY_UNAVAILABLE", flush=True)
    if enrolled is None:
        errors.append("COURSE_DISCOVERY_UNAVAILABLE — проверены только известные курсы")
    for course in sorted(known | found):
        problem = read_page(page, f"{origin}/course/view.php?id={course}", "/course/view.php")
        if problem == "LOGIN_REQUIRED":
            return problem
        if problem:
            errors.append(f"course #{course}: {problem}")
            continue
        subject = (enrolled or {}).get(str(course), "")
        if not subject:
            heading = page.locator("#page-header h1").first
            subject = heading.inner_text() if heading.count() else ""
        subject = " ".join(subject.split())[:240]
        for href in page.locator("a[href]").evaluate_all("(links) => links.map(a => a.href)"):
            link = urlsplit(href)
            match = ACTIVITY_PATH.fullmatch(link.path)
            ids = parse_qs(link.query).get("id", [])
            if link.scheme == "https" and link.netloc == host and match and len(ids) == 1:
                if re.fullmatch(r"[0-9]+", ids[0]):
                    activities[ids[0]] = (match[1], link.path, subject)

    rows = []
    inaccessible = []
    unknown = 0
    excluded = 0
    for activity_id, (kind, path, subject) in sorted(activities.items(), key=lambda pair: int(pair[0])):
        url = f"{origin}{path}?id={activity_id}"
        key = f"{host}:{activity_id}"
        item = {"label": f"{kind} #{activity_id}", "url": url, "subject": subject,
                "deadline": None, "opening": None, "status": "unknown"}
        problem = read_page(page, url, path)
        if problem == "LOGIN_REQUIRED":
            return problem
        if problem == "COURSE_ENROLMENT_REQUIRED":
            inaccessible.append(f"{kind} #{activity_id}")
            item["status"] = "inaccessible"
            snapshot[key] = item
            continue
        if problem:
            errors.append(f"{kind} #{activity_id}: {problem}")
            continue
        main = page.locator("#region-main")
        if main.count() != 1:
            errors.append(f"{kind} #{activity_id}: CONTENT_REGION_MISSING")
            continue
        heading = page.locator("#page-header h1").first
        if heading.count():
            title = " ".join(heading.inner_text().split())
            if title:
                item["label"] = title[:240]
        body = main.inner_text()
        date_text = "\n".join(
            page.locator('.activity-dates, [data-region="activity-dates"]').all_inner_texts()
        ) + "\n" + body
        opening = OPENING[kind].search(date_text)
        if opening:
            item["opening"] = opening[1].strip()
        submission = SUBMISSION.search(body) if kind == "assign" else None
        assignment_done = submission and SUBMITTED.fullmatch(submission[1].strip())
        quiz_done = kind == "quiz" and QUIZ_ATTEMPTS.search(body) and QUIZ_FINISHED.search(body)
        if assignment_done or quiz_done:
            item["status"] = "completed"
            snapshot[key] = item
            excluded += 1
            continue
        due = DUE[kind].search(date_text)
        deadline = due[1].strip() if due else ""
        if re.fullmatch(r"[\w,. /:\-]+", deadline) and re.search(r"\d{1,2}:\d{2}", deadline):
            item["deadline"] = deadline
        else:
            unknown += 1
        if submission and re.fullmatch(
            r"Нет ответа|Нет попыток|Не отправлено|No submission|Draft \(not submitted\)|Черновик",
            submission[1].strip(), re.I,
        ):
            item["status"] = "pending"
        snapshot[key] = item
        if item["deadline"]:
            rows.append(f"- [{item['label']}]({url}) · {deadline} · {STATUS[item['status']]}")

    output.extend([
        f"## {name}", "",
        f"Курсов в списке СДО: {len(found)}. Новых относительно исходного списка: {len(found - known)}.", "",
        f"Активности: {len(activities)}. Сданы: {excluded}. "
        f"Без распознанного срока: {unknown}. Ошибки чтения: {len(errors)}.", "",
        *(f"- Ошибка чтения {error}" for error in errors), "",
        *(f"- Требуется зачисление на курс: {activity}" for activity in inaccessible),
        *rows, "",
    ])
    return "SCAN_INCOMPLETE" if errors or len(activities) == len(inaccessible) else "SCAN_COMPLETE"


def read_grades(page, host):
    path = "/grade/report/overview/index.php"
    if read_page(page, f"https://{host}{path}", path):
        return None
    table = page.locator("#overview-grade")
    if not table.count():
        report = page.locator("body#page-grade-report-overview-index")
        return [] if report.count() and not report.locator(".alert-danger, .notifyproblem").count() else None
    return table.locator("tbody tr").evaluate_all("""rows => rows.flatMap(row => {
        const subject = row.querySelector('td.c0')?.innerText.trim();
        const grade = row.querySelector('td.c1')?.innerText.trim();
        return subject && grade ? [{ subject: subject.slice(0, 240), grade: grade.slice(0, 80) }] : [];
    })""")


def main():
    output = [
        "# Предпросмотр дедлайнов СПбПУ", "",
        "Время показано в том виде, в каком его выводит СДО.", "",
    ]
    failed = False
    snapshot = {}
    grades_path = os.getenv("ABSURD_GRADES_CURRENT")
    partial_path = os.getenv("ABSURD_DEADLINES_PARTIAL")
    grades = {}
    trigger = os.getenv("GITHUB_EVENT_NAME", "local")
    print(f"TRIGGER: {trigger}", flush=True)
    output.extend([f"Тип запуска GitHub Actions: `{trigger}`.", ""])
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        for name, host in PORTALS.items():
            portal_output, portal_snapshot = [], {}

            def read_portal(page, key, domain):
                result = scan(page, key, domain, portal_output, portal_snapshot)
                if grades_path and result != "LOGIN_REQUIRED":
                    try:
                        rows = read_grades(page, domain)
                        if rows is not None:
                            grades[key] = rows
                    except Error:
                        pass
                return result

            for attempt in range(2):
                portal_output.clear()
                portal_snapshot.clear()
                result = check(browser, name, host, read_portal)
                if result != "LOGIN_REQUIRED" or attempt == 1:
                    break
                print(f"{name}: SESSION_EXPIRED_RETRY", flush=True)
            output.extend(portal_output)
            snapshot.update(portal_snapshot)
            print(f"{name}: {result}", flush=True)
            output.append(f"{name}: {result}\n")
            failed |= result != "SCAN_COMPLETE"
    if grades_path and grades:
        Path(grades_path).write_text(json.dumps(grades, ensure_ascii=False), encoding="utf-8")
    if partial_path and snapshot:
        Path(partial_path).write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
    if not failed:
        prior_path = os.getenv("DEADLINE_PREVIOUS")
        current_path = os.getenv("DEADLINE_CURRENT")
        if current_path:
            prior = Path(prior_path) if prior_path else None
            previous = json.loads(prior.read_text(encoding="utf-8")) if prior and prior.exists() else None
            output.extend(changes(previous, snapshot))
            Path(current_path).write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
    else:
        output.extend(["Сравнение пропущено: проверка одного или нескольких порталов неполная.", ""])
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as file:
            file.write("\n".join(output))
    else:
        print("\n".join(output))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
