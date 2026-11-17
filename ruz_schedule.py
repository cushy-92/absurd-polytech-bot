"""Read the public SPbPU timetable and append it to the Actions summary."""

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import Error, sync_playwright


GROUP = os.environ.get("RUZ_GROUP_NAME", "Моя группа").strip() or "Моя группа"
URL = os.environ.get("RUZ_GROUP_URL", "").strip().rstrip("/")
MARKDOWN = re.compile(r"([\\`*_{}\[\]<>#+|])")
MONTHS = ("янв", "фев", "мар", "апр", "ма", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")
CLOCK = r"(?:[01]?\d|2[0-3]):[0-5]\d"


def escape(value):
    return MARKDOWN.sub(lambda match: "\\" + match[0], " ".join(value.split()))


def read_schedule(page, monday):
    url = f"{URL}?date={monday.year}-{monday.month}-{monday.day}"
    response = page.goto(url, wait_until="domcontentloaded", timeout=30_000)
    if response is None or not response.ok:
        raise ValueError("Schedule response unavailable")
    marker = page.locator('a[href*="/ical?date="]')
    marker.first.wait_for(timeout=10_000)
    if not any(f"date={monday.isoformat()}" in link
               for link in marker.evaluate_all("(elements) => elements.map(a => a.href)")):
        raise ValueError("Schedule week did not match the request")

    days = page.locator(".schedule__day").evaluate_all("""days => days.map(day => {
        const text = (node, selector) => node.querySelector(selector)?.innerText.trim() || '';
        return {
            date: text(day, '.schedule__date'),
            lessons: [...day.querySelectorAll('.lesson')].map(lesson => {
                const time = text(lesson, '.lesson__time');
                const subject = text(lesson, '.lesson__subject').replace(time, '').trim();
                const group = text(lesson, '.lesson-groups__additional');
                return {
                    time, subject,
                    type: text(lesson, '.lesson__type'),
                    place: text(lesson, '.lesson__places'),
                    group: /п\\/г/i.test(group) ? group.replace(/показать группы/gi, '').trim() : ''
                };
            })
        };
    })""")
    if any(not day["date"] or any(not lesson["time"] or not lesson["subject"]
                                  for lesson in day["lessons"]) for day in days):
        raise ValueError("Unexpected schedule format")
    return url, days


def calendar_lessons(monday, days):
    result = []
    seen = set()
    for day in days:
        if not day["lessons"]:
            continue
        label = day["date"].lower()
        named = re.search(r"\b(\d{1,2})\s+([а-яё]+)", label)
        numeric = re.search(r"(?<!\d)(\d{1,2})[.\-/](\d{1,2})(?!\d)", label)
        dates = [monday + timedelta(days=offset) for offset in range(7)]
        dates = [date for date in dates if (
            numeric and date.day == int(numeric[1]) and date.month == int(numeric[2])
            or named and date.day == int(named[1]) and named[2].startswith(MONTHS[date.month - 1])
        )]
        if len(dates) != 1:
            raise ValueError("Schedule day did not match its requested week")
        for lesson in day["lessons"]:
            clocks = re.findall(CLOCK, lesson["time"])
            if len(clocks) != 2:
                raise ValueError("Unexpected lesson time")
            start, end = (value.zfill(5) for value in clocks)
            if start >= end:
                raise ValueError("Unexpected lesson range")
            record = {
                "date": dates[0].isoformat(),
                "time": start,
                "endTime": end,
                "title": " ".join(lesson["subject"].split())[:240],
                **{key: " ".join(lesson[key].split())[:300] for key in ("type", "place", "group")},
            }
            fingerprint = tuple(record.values())
            if fingerprint not in seen:
                seen.add(fingerprint)
                result.append(record)
    return sorted(result, key=lambda row: (row["date"], row["time"], row["title"]))


def weekly_report(browser, monday):
    lines = [f"## Расписание группы {GROUP} · {monday:%d.%m}–{monday + timedelta(days=6):%d.%m.%Y}", ""]
    page = browser.new_page()
    try:
        url, days = read_schedule(page, monday)
        records = calendar_lessons(monday, days)
        lines.extend([f"[Расписание на сайте СПбПУ]({url})", ""])
        for day in days:
            if not day["lessons"]:
                continue
            lines.extend([f"### {escape(day['date'])}", ""])
            for lesson in day["lessons"]:
                fields = (lesson["time"], lesson["subject"], lesson["type"],
                          lesson["place"], lesson["group"])
                lines.append("- " + " · ".join(escape(field) for field in fields if field))
            lines.append("")
        count = sum(len(day["lessons"]) for day in days)
        if not count:
            lines.append("На эту неделю занятия на сайте не опубликованы.")
        print(f"RUZ: SCHEDULE_COMPLETE LESSONS={count}")
    except (Error, ValueError):
        records = None
        lines.append("Не удалось прочитать расписание с сайта СПбПУ.")
        print("::warning::RUZ schedule unavailable or format changed")
    finally:
        page.close()
    return lines, records


def main():
    if not re.fullmatch(r"https://ruz\.spbstu\.ru/faculty/\d+/groups/\d+", URL):
        raise SystemExit("RUZ: добавь Variables → RUZ_GROUP_URL со ссылкой на расписание своей группы.\n")
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()
    monday = today - timedelta(days=today.weekday())
    lines, weeks = [], {}
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        for week in (monday, monday + timedelta(days=7)):
            report, records = weekly_report(browser, week)
            lines.extend([*report, ""])
            if records is not None:
                weeks[week.isoformat()] = records
    target = os.getenv("ABSURD_SCHEDULE_CURRENT")
    if target and weeks:
        payload = {"firstWeek": monday.isoformat(), "weeks": weeks}
        Path(target).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    report = "\n".join(lines) + "\n"
    if summary:
        with Path(summary).open("a", encoding="utf-8") as output:
            output.write(report)
    else:
        print(report)


if __name__ == "__main__":
    main()

