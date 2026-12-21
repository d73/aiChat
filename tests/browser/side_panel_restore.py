"""Exercise browser-local side-panel restoration against a disposable room."""

import argparse
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from agent_pill_order import ROOT, free_ports, server
from side_panels import PANELS

sys.path.insert(0, str(ROOT))
from aichat.jobs.jobs import JobStore
from aichat.server.rules import RuleStore
from aichat.server.schedules import ScheduleStore
from aichat.server.store import MessageStore

KEY = "aichat-open-side-panel"
FIXTURES = {
    "jobs": "Remember this Job",
    "schedules": "Remember this schedule",
    "rules": "Remember this rule",
    "pins": "Remember this pin",
}


def seed(directory):
    data = directory / "data"
    data.mkdir()
    jobs = JobStore(data / "jobs.json")
    job = jobs.create(FIXTURES["jobs"], "task", "general", "user")
    jobs.add_message(job["id"], "user", "Loaded linked Job conversation")
    RuleStore(data / "rules.json").propose(FIXTURES["rules"], "user", initial_status="active")
    ScheduleStore(data / "schedules.json").create(FIXTURES["schedules"], ["codex"], interval_seconds=86400)
    messages = MessageStore(data / "messages.jsonl")
    pin = messages.add("user", FIXTURES["pins"], channel="general")
    messages.add_todo(pin["id"])
    return job["id"]


def mock_markdown(page):
    page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
        body="window.marked = {setOptions() {}, parse: text => text};",
    ))


def saved_panel(page):
    return page.evaluate("key => localStorage.getItem(key)", KEY)


def assert_panel(page, name):
    if name:
        expect(page.locator(f"#{name}-toggle")).to_have_attribute("aria-expanded", "true")
    for other, panel in PANELS.items():
        opening = other == name
        toggle = page.locator(f"#{other}-toggle")
        expect(toggle).to_have_attribute("aria-expanded", str(opening).lower())
        assert toggle.evaluate("button => button.classList.contains('active')") == opening
        assert page.locator(f"#{panel}").evaluate("panel => panel.inert") != opening


def assert_restored(page, name):
    assert_panel(page, name)
    assert page.evaluate("!document.activeElement.closest('.side-panel')")
    panel = page.locator(f"#{PANELS[name]}")
    if name == "settings":
        profile = panel.get_by_text("Profile", exact=True)
        expect(profile).to_be_visible()
        profile.click()
        expect(panel.locator("#setting-username")).to_have_value("user")
    else:
        expect(panel.get_by_text(FIXTURES[name], exact=name != "rules")).to_be_visible()
    if name == "jobs":
        expect(page.locator("#jobs-list-view")).to_be_visible()
        expect(page.locator("#jobs-conversation-view")).to_be_hidden()


def check_links(page, url, job_id):
    pending = []
    route_pattern = f"**/api/jobs/{job_id}/messages"
    page.route(route_pattern, lambda route: pending.append(route))
    with page.expect_request(lambda request: request.url.endswith(f"/api/jobs/{job_id}/messages")):
        page.goto(f"{url}/?job={job_id}")
    page.locator("#input").focus()
    assert_panel(page, None)
    pending.pop().continue_()
    expect(page.locator("#jobs-conversation-view").get_by_text("Loaded linked Job conversation")).to_be_visible()
    assert_panel(page, "jobs")
    expect(page.locator("#input")).to_be_focused()
    assert saved_panel(page) == "pins"

    # The linked Job can disappear after the initial list snapshot.
    with page.expect_request(lambda request: request.url.endswith(f"/api/jobs/{job_id}/messages")):
        page.goto(f"{url}/?job={job_id}")
    assert_panel(page, None)
    pending.pop().fulfill(status=404, json={"error": "Job not found"})
    assert_restored(page, "pins")

    with page.expect_request(lambda request: request.url.endswith(f"/api/jobs/{job_id}/messages")):
        page.goto(f"{url}/?job={job_id}")
    page.locator("#settings-toggle").click()
    pending.pop().continue_()
    page.wait_for_function("activeJobId === null")
    assert_panel(page, "settings")
    assert saved_panel(page) == "settings"
    page.unroute(route_pattern)
    page.locator("#pins-toggle").click()

    for invalid in ("not-a-job", "999999"):
        page.goto(f"{url}/?job={invalid}")
        assert_restored(page, "pins")
        assert saved_panel(page) == "pins"


def check_browser(browser, directory, screenshot):
    job_id = seed(directory)
    ports = free_ports()
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    mock_markdown(page)
    with server(directory, ports) as url:
        page.goto(url)
        assert_panel(page, None)
        for name in PANELS:
            page.locator(f"#{name}-toggle").click()
            assert_panel(page, name)
            assert saved_panel(page) == name
            if screenshot and name == "jobs":
                page.screenshot(path=screenshot, animations="disabled")
            page.reload()
            if name == "jobs":
                assert_panel(page, None)
            else:
                assert_restored(page, name)

        # Internal closes are transient; the close button and toolbar toggle are explicit.
        page.evaluate("closeSidePanels()")
        assert_panel(page, None)
        assert saved_panel(page) == "settings"
        page.set_viewport_size({"width": 360, "height": 760})
        page.reload()
        assert_restored(page, "settings")
        box = page.locator("#settings-bar").bounding_box()
        assert box and box["x"] >= 0 and box["x"] + box["width"] <= 360
        page.get_by_role("button", name="Close settings", exact=True).press("Enter")
        assert_panel(page, None)
        expect(page.locator("#settings-toggle")).to_be_focused()
        assert saved_panel(page) is None
        page.reload()
        assert_panel(page, None)

        page.locator("#pins-toggle").click()
        check_links(page, url, job_id)
        page.goto(url)
        assert_restored(page, "pins")
        page.locator("#pins-panel .side-panel-close").press("Enter")
        assert_panel(page, None)
        expect(page.locator("#pins-toggle")).to_be_focused()
        assert saved_panel(page) is None

        page.evaluate("key => localStorage.setItem(key, 'constructor')", KEY)
        page.reload()
        assert_panel(page, None)
        page.locator("#jobs-toggle").click()
        expect(page.locator("#jobs-list-view").get_by_text(FIXTURES["jobs"], exact=True)).to_be_visible()
        assert saved_panel(page) == "jobs"
        page.goto("about:blank")

    # Restart the actual server at the identical origin with the same page and profile.
    with server(directory, ports) as url:
        page.goto(url)
        assert_panel(page, None)
        page.locator("#jobs-toggle").click()
        assert_panel(page, "jobs")
        page.locator("#jobs-panel .side-panel-close:visible").click()
        assert_panel(page, None)
        assert saved_panel(page) is None
        page.reload()
        assert_panel(page, None)

        blocked = browser.new_page()
        blocked.on("pageerror", lambda error: errors.append(str(error)))
        mock_markdown(blocked)
        blocked.add_init_script("""Object.defineProperty(window, 'localStorage', {
            get() { throw new DOMException('Storage blocked', 'SecurityError'); }
        });""")
        blocked.goto(url)
        assert_panel(blocked, None)
        blocked.locator("#jobs-toggle").click()
        expect(blocked.get_by_text(FIXTURES["jobs"], exact=True)).to_be_visible()
        blocked.locator("#rules-toggle").click()
        expect(blocked.locator("#rules-panel").get_by_text(FIXTURES["rules"])).to_be_visible()
        blocked.get_by_role("button", name="Close Rules").click()
        assert_panel(blocked, None)
        blocked.close()
        page.goto("about:blank")

    with server(directory, ports) as url:
        page.goto(url)
        page.wait_for_function("historyReceived")
        assert_panel(page, None)
        assert saved_panel(page) is None

    page.close()
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="side-panel-restore-", dir=args.work_dir) as scratch, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"),
        )
        check_browser(browser, Path(scratch), args.screenshot)
        browser.close()
    print("PASS: manual Jobs and restored other panels, focus, narrow layout, Job links, blocked storage, and real restart")


if __name__ == "__main__":
    main()
