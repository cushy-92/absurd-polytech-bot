"""Publish successful PolytechBot deadline and timetable snapshots to Absurd."""

import argparse
from datetime import datetime
from getpass import getpass
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


PROJECT = "absurd-146c4"
API_KEY = "AIzaSyDDw5f87RqQXO3BazKn6LFn31ZNsCkVpmI"
AUTH = f"https://identitytoolkit.googleapis.com/v1/accounts:signUp?key={API_KEY}"
TOKEN = f"https://securetoken.googleapis.com/v1/token?key={API_KEY}"
DOCUMENTS = f"https://firestore.googleapis.com/v1/projects/{PROJECT}/databases/(default)/documents"
UID = re.compile(r"[A-Za-z0-9_-]{20,128}")
ACTIVITY = re.compile(
    r"https://(?P<host>dl-ibmst\.spbstu\.ru|lms\.spbstu\.ru|dl-hum\.spbstu\.ru)"
    r"/mod/(?:assign|quiz)/view\.php\?id=(?P<id>[0-9]+)"
)
MONTHS = (
    "января january jan", "февраля february feb", "марта march mar",
    "апреля april apr", "мая may", "июня june jun", "июля july jul",
    "августа august aug", "сентября september sep", "октября october oct",
    "ноября november nov", "декабря december dec",
)
MONTH = {
    name: index for index, names in enumerate(MONTHS, start=1) for name in names.split()
}
SCHEDULE_KEY = "$ruz-schedule"
GRADES_KEY = "$sdo-grades"


def parse_deadline(text):
    if not isinstance(text, str):
        return None
    clock = re.search(r"\b(\d{1,2}):(\d{2})(?:\s*([ap])\.?m\.?)?", text.lower())
    if not clock:
        return None
    hour, minute = map(int, clock.group(1, 2))
    if clock[3]:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if clock[3] == "p" else 0)
    iso = re.search(r"\b(\d{4})-(\d{2})-(\d{2})(?!\d)", text)
    numeric = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b", text)
    named = re.search(r"\b(\d{1,2})\s+([а-яёa-z]+)\.?[,]?\s+(\d{4})\b", text.lower())
    if iso:
        year, month, day = map(int, iso.groups())
    elif numeric:
        day, month, year = map(int, numeric.groups())
    elif named and named[2] in MONTH:
        day, month, year = int(named[1]), MONTH[named[2]], int(named[3])
    else:
        return None
    try:
        due = datetime(year, month, day, hour, minute)
    except ValueError:
        return None
    return due.date().isoformat(), due.strftime("%H:%M")


def merge(snapshot, previous):
    rows = {row["key"]: row for row in previous}
    skipped = 0
    for key, item in snapshot.items():
        match = ACTIVITY.fullmatch(item.get("url", ""))
        if not match or key != f"{match['host']}:{match['id']}":
            continue
        status = item.get("status")
        prior = rows.get(key, {})
        details = {field: prior[field] for field in ("subject", "openDate", "openTime")
                   if field in prior}
        if item.get("subject"):
            details["subject"] = item["subject"][:240]
        if opening := parse_deadline(item.get("opening")):
            details["openDate"], details["openTime"] = opening
        if status == "completed" and key in rows:
            rows[key] = {**rows[key], **details, "completed": True}
            continue
        if status not in ("pending", "unknown"):
            continue
        due = parse_deadline(item.get("deadline"))
        if not due:
            skipped += bool(item.get("deadline"))
            if prior and details:
                rows[key] = {**prior, **details}
            continue
        date, clock = due
        rows[key] = {
            "key": key, "title": (item.get("label") or key)[:240],
            "date": date, "time": clock, "url": item["url"], "completed": False,
            **details,
        }
    return list(rows.values()), skipped


def request(url, *, method="GET", data=None, form=None, token=None, missing_ok=False):
    headers = {}
    payload = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(data).encode()
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        payload = urlencode(form).encode()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with urlopen(Request(url, data=payload, headers=headers, method=method), timeout=25) as response:
            return json.load(response)
    except HTTPError as error:
        if error.code == 404 and missing_ok:
            return None
        # Do not print URLs, tokens, or provider response bodies to workflow logs.
        raise RuntimeError(f"Firebase HTTP {error.code}") from None
    except URLError:
        raise RuntimeError("Не удалось подключиться к Firebase") from None


def register():
    result = request(AUTH, method="POST", data={"returnSecureToken": True})
    print(f"UID бота для Absurd: {result['localId']}")
    print("Запиши следующее значение в GitHub Actions secret ABSURD_BOT_REFRESH_TOKEN.")
    print(f"Токен бота: {result['refreshToken']}")


def merge_schedule(previous, update):
    if update is None:
        return previous
    current = datetime.fromisoformat(update["firstWeek"]).date().isoformat()
    weeks = {week: rows for week, rows in (previous or {}).get("weeks", {}).items()
             if week >= current}
    weeks.update(update["weeks"])
    return {"key": SCHEDULE_KEY, "kind": "ruz-schedule", "weeks": weeks}


def merge_grades(previous, update):
    if update is None:
        return previous
    portals = {**(previous or {}).get("portals", {}), **update}
    return {"key": GRADES_KEY, "portals": portals}


def publish(snapshot_path, schedule_path=None, grades_path=None):
    grade_updates = json.loads(grades_path.read_text(encoding='utf-8')) if grades_path and grades_path.is_file() else None
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8")) if snapshot_path and snapshot_path.is_file() else None
    schedule = json.loads(schedule_path.read_text(encoding="utf-8")) if schedule_path and schedule_path.is_file() else None
    if snapshot is None and schedule is None and not grade_updates:
        raise RuntimeError("Нет успешных снимков дедлайнов или расписания для синхронизации.")
    if snapshot is not None and not isinstance(snapshot, dict):
        raise RuntimeError("Некорректный снимок PolytechBot.")
    owner = os.environ.get("ABSURD_OWNER_UID", "")
    refresh = os.environ.get("ABSURD_BOT_REFRESH_TOKEN") or getpass("Токен бота: ")
    if not UID.fullmatch(owner) or not refresh:
        raise RuntimeError("Нужны ABSURD_OWNER_UID и ABSURD_BOT_REFRESH_TOKEN.")
    session = request(TOKEN, method="POST", form={
        "grant_type": "refresh_token", "refresh_token": refresh,
    })
    token, bot_uid = session["id_token"], session["user_id"]
    url = f"{DOCUMENTS}/polytechDeadlines/{owner}"
    saved = request(url, token=token, missing_ok=True)
    previous = []
    if saved and saved["fields"]["botUid"]["stringValue"] == bot_uid:
        previous = json.loads(saved["fields"]["snapshot"]["stringValue"])
    prior_schedule = next((row for row in previous if row["key"] == SCHEDULE_KEY), None)
    grades = next((row for row in previous if row["key"] == GRADES_KEY), None)
    grades = merge_grades(grades, grade_updates)
    rows = [row for row in previous if row["key"] not in (SCHEDULE_KEY, GRADES_KEY)]
    if snapshot is not None:
        rows, skipped = merge(snapshot, rows)
    schedule_row = merge_schedule(prior_schedule, schedule)
    payload = [*rows, *(row for row in (schedule_row, grades) if row is not None)]
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > 200_000:
        raise RuntimeError("Данные PolytechBot превышают лимит Absurd.")
    condition = {"currentDocument.updateTime": saved["updateTime"]} if saved else {
        "currentDocument.exists": "false"
    }
    request(f"{url}?{urlencode(condition)}", method="PATCH", token=token, data={
        "fields": {"botUid": {"stringValue": bot_uid}, "snapshot": {"stringValue": encoded}}
    })
    if snapshot is not None:
        print(f"Absurd: синхронизировано дедлайнов: {len(rows)}, срок не распознан у {skipped}.")
    if schedule is not None:
        count = sum(len(week) for week in schedule["weeks"].values())
        print(f"Absurd: синхронизировано пар: {count}, недель: {len(schedule['weeks'])}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("register", help="Создать отдельную учётную запись бота. Запускать локально.")
    sender = sub.add_parser("publish")
    sender.add_argument("snapshot", type=Path, nargs="?")
    sender.add_argument("--schedule", type=Path)
    sender.add_argument("--grades", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "register":
            if os.environ.get("GITHUB_ACTIONS") == "true":
                parser.exit(1, "Регистрацию запускай только локально.\n")
            register()
        else:
            publish(args.snapshot, args.schedule, args.grades)
    except (RuntimeError, KeyError, ValueError, OSError) as error:
        message = str(error) if isinstance(error, RuntimeError) else "Некорректные данные синхронизации."
        parser.exit(1, f"Absurd: {message}\n")


if __name__ == "__main__":
    main()
