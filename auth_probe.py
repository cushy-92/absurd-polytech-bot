"""Test ordinary Moodle login without storing browser state or student data."""

import os
import re
from urllib.parse import urlsplit

from playwright.sync_api import Error, sync_playwright


SSO_HOST = "cas.spbstu.ru"
SSO_LABEL = re.compile(r"вход\s+по\s+единой\s+(?:уч[её]тной\s+)?записи", re.I)


PORTALS = {
    "IBSIB": "dl-ibmst.spbstu.ru",
    "LMS": "lms.spbstu.ru",
    "HUM": "dl-hum.spbstu.ru",
}


def check(browser, name, host, on_authenticated=None):
    username = os.getenv(f"SDO_{name}_USERNAME")
    password = os.getenv(f"SDO_{name}_PASSWORD")
    if not username or not password:
        return "MISSING_SECRETS"

    origin = f"https://{host}"
    with browser.new_context() as context:
        # Restrict requests to this HTTPS origin, including form submissions.
        context.route("**/*", lambda route: (
            route.continue_()
            if urlsplit(route.request.url).netloc in {host, SSO_HOST}
            and urlsplit(route.request.url).scheme == "https"
            else route.abort()
        ))
        page = context.new_page()
        page.set_default_timeout(12_000)
        try:
            response = page.goto(f"{origin}/login/index.php", wait_until="domcontentloaded")
            if response is None or not response.ok:
                return "LOGIN_PAGE_UNAVAILABLE"

            sso = page.get_by_text(SSO_LABEL).filter(visible=True)
            if sso.count() != 1:
                return "SSO_BUTTON_NOT_CONFIRMED"
            sso.click()
            page.wait_for_load_state("domcontentloaded")
            destination = urlsplit(page.url)
            if (destination.scheme, destination.netloc, destination.path) != (
                "https", SSO_HOST, "/login"
            ):
                return "SSO_DESTINATION_NOT_CONFIRMED"

            form = page.locator("form").filter(
                has=page.locator('input[name="password"]:visible')
            )
            if form.count() != 1:
                return "LOGIN_FORM_UNRECOGNIZED"
            form.locator('input[name="username"]').fill(username)
            form.locator('input[name="password"]').fill(password)
            form.locator('button[type="submit"], input[type="submit"]').first.click()
            page.wait_for_load_state("domcontentloaded")
            if page.locator("#loginerrormessage:visible, #login #loginerror:visible").count():
                return "LOGIN_REJECTED"

            if urlsplit(page.url).netloc == SSO_HOST:
                return "SSO_SIGN_IN_NOT_COMPLETED"

            response = page.goto(f"{origin}/my/", wait_until="domcontentloaded")
            if response is None or not response.ok:
                return "DASHBOARD_UNAVAILABLE"
            if urlsplit(page.url).path.rstrip("/") != "/my":
                return "DASHBOARD_REDIRECTED"
            if page.locator('a[href*="/login/logout.php"][href*="sesskey="]').count() == 0:
                return "AUTHENTICATED_USER_NOT_CONFIRMED"
            if page.locator('body.notloggedin, input[type="password"]').count():
                return "AUTHENTICATED_USER_NOT_CONFIRMED"
            if on_authenticated is not None:
                return on_authenticated(page, name, host)
            return "AUTHENTICATED"
        except Error:
            return "BROWSER_OR_NETWORK_ERROR"


def main():
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        results = {}
        for name, host in PORTALS.items():
            results[name] = check(browser, name, host)
            print(f"{name}: {results[name]}", flush=True)
    return int(any(result != "AUTHENTICATED" for result in results.values()))


if __name__ == "__main__":
    raise SystemExit(main())


