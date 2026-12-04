"""Exercise the Notepad template verification row in a disposable dChatroom."""

import argparse
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from agent_pill_order import free_ports, server
from away_ui import open_room


URL = "**/api/settings/decision-email-template/verify"
PATH = r"C:\Users\DL\Documents\Github\Temp\dchatroom test data\decision_email.html"


def open_away(page):
    settings = page.get_by_role("button", name="Settings", exact=True)
    if settings.get_attribute("aria-expanded") != "true":
        settings.click()
    away = page.locator('details[data-section="away"]')
    if away.get_attribute("open") is None:
        away.locator("summary").click()


def cache_marked(page):
    page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
        body="window.marked = {setOptions() {}, parse: text => text};",
    ))


def exercise(browser, directory):
    context = browser.new_context(viewport={"width": 360, "height": 800}, color_scheme="dark",
                                  permissions=["clipboard-read", "clipboard-write"])
    page = context.new_page()
    cache_marked(page)
    fixture = {"state": "default", "path": PATH, "checked_at": "2026-12-04T15:25:50Z", "diagnostics": []}
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def verify_route(route):
        assert route.request.method == "GET"
        if fixture.get("unavailable"):
            return route.fulfill(status=503, json={"error": "Unavailable"})
        return route.fulfill(json=fixture)

    page.route(URL, verify_route)
    with server(directory, free_ports()) as url:
        open_room(page, url)
        open_away(page)
        row = page.get_by_role("region", name="Decision email template")
        expect(row).to_be_visible()
        badge = row.locator("#decision-template-state")
        status = row.get_by_role("status")
        path = row.locator("#decision-template-path")
        verify = row.get_by_role("button", name="Verify template")
        copy = row.get_by_role("button", name="Copy template file path")
        expect(badge).to_have_text("Default")
        expect(status).to_contain_text("built-in template")
        expect(path).to_have_text(PATH)
        assert path.evaluate("el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= innerWidth")
        expect(verify).to_have_attribute("title", "Check the custom template file now")
        copy.press("Space")
        expect(status).to_have_text("Template file path copied.")
        assert page.evaluate("navigator.clipboard.readText()") == PATH

        fixture.update(state="custom", saved_at="2026-12-04T14:11:00Z")
        verify.press("Enter")
        expect(verify).to_be_focused()
        expect(badge).to_have_text("Custom · valid")
        expect(status).to_have_text("Template is valid. Decision emails use your custom file.")
        expect(row.locator("#decision-template-help")).to_contain_text("File saved")
        dark = badge.evaluate("el => getComputedStyle(el).color")
        page.evaluate("saveAppearanceSettings({theme_mode: 'light'})")
        expect(page.locator("html")).to_have_attribute("data-theme", "light")
        assert badge.evaluate("el => getComputedStyle(el).color") != dark

        fixture.update(state="invalid", diagnostics=[
            {"line": 8, "message": "Unknown placeholder {{refrence}}."},
            {"message": "Missing required placeholder {{reference}}."},
            *({"message": f"Other problem {index}"} for index in range(5)),
        ])
        verify.press("Space")
        expect(badge).to_have_text("Invalid · using default")
        expect(status).to_have_count(0)
        alert = row.get_by_role("alert")
        expect(alert).to_contain_text("Decision emails use the built-in template")
        expect(alert.locator("li")).to_have_count(5)
        expect(alert.locator("li").first).to_have_text("Line 8: Unknown placeholder {{refrence}}.")

        fixture["unavailable"] = True
        verify.press("Enter")
        expect(row.locator("#decision-template-failure")).to_contain_text("could not verify")
        expect(badge).to_have_text("Invalid · using default")
        expect(path).to_have_text(PATH)

        viewer = browser.new_page()
        cache_marked(viewer)
        viewer.route(URL, lambda route: route.fulfill(status=403, json={"error": "Operator access required"}))
        open_room(viewer, url)
        with viewer.expect_response(lambda response: response.url.endswith("/verify") and response.status == 403):
            open_away(viewer)
        expect(viewer.get_by_role("region", name="Decision email template")).to_have_count(0)
        expect(viewer.locator("#decision-template-path")).to_have_text("")
        viewer.close()
    context.close()
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="decision-template-check-", dir=args.work_dir) as temporary, sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("DCHATROOM_TEST_BROWSER"))
        exercise(browser, Path(temporary))
        browser.close()
    print("PASS: template check states, keyboard, announcements, clipboard, theme, wrapping, and operator visibility")


if __name__ == "__main__":
    main()
