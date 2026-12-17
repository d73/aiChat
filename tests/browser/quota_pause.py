"""Verify aiChat quota-pause rendering and operator controls in hidden Chromium."""

import argparse
import json
import os
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import time

from playwright.sync_api import expect, sync_playwright

from side_panels import QuietHandler, mock_chat_routes


class FixtureServer(ThreadingHTTPServer):
    request_queue_size = 64


def expect_name_and_dot(pill, *, unknown=False):
    expect(pill).to_have_text("a1 ⓘ" if unknown else "a1", use_inner_text=True)
    expect(pill.locator(":scope > :not([hidden])")).to_have_count(3 if unknown else 2)
    unknown_icon = pill.locator(".status-unknown")
    if unknown:
        expect(unknown_icon).to_be_visible()
    else:
        expect(unknown_icon).to_be_hidden()
    expect(pill.locator(".status-label")).to_have_text("a1")
    expect(pill.locator(".status-dot")).to_be_visible()


def check_quota(page, url, screenshots):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    settings = {
        "channels": ["general"], "quota_handoff_grace_minutes": 10,
        "quota_handoff_editable": True,
    }
    pause = {
        "episode": "fixture", "reason": "both", "retry_at": "2026-12-13T12:10:00Z",
        "state": "waiting", "deadline": time() + 8 * 60,
    }
    job = {"id": 42, "uid": "job-fixture", "title": "Report on synthetic usage", "type": "job",
           "status": "done", "lifecycle": {"core_id": "core.active", "version": 1}, "channel": "general",
           "messages": [], "assignee": "a1", "quota_pause_card": pause}
    saves, choices = [], []

    def update_setting(route):
        saves.append(route.request.post_data_json)
        route.fulfill(json=saves[-1])

    def choose(route):
        choices.append(route.request.post_data_json)
        route.fulfill(json=job)

    sockets = []

    def connect(socket):
        sockets.append(socket)
        socket.on_message(lambda _frame: None)

    mock_chat_routes(page, connect)
    page.route("**/api/jobs/42", lambda route: route.fulfill(json=job))
    page.route("**/api/jobs/42/quota-handoff", choose)
    page.route("**/api/settings/quota-handoff", update_setting)
    page.add_init_script("window.__SESSION_TOKEN__ = 'fixture';")
    page.goto(url)
    page.wait_for_function("window.ws?.readyState === WebSocket.OPEN")
    page.evaluate("""settings => {
        applySettings(settings);
        applyAgentConfig({a1: {label: 'a1', color: '#60a5fa', state: 'active'}});
        presenceUi.updateStatus({a1: {label: 'a1', available: false,
            quota_pause: {reason: 'both', retry_at: '2026-12-13T12:10:00Z'}}});
    }""", settings)
    pill = page.locator(".status-pill.quota-paused")
    expect(pill).to_have_count(1)
    assert "offline" not in pill.get_attribute("class").split()
    expect_name_and_dot(pill)
    expect(pill).to_have_attribute(
        "data-hint", "Quota paused · retries ~4:10am (usage limit and monthly spend limit)",
    )
    expect(pill).to_have_attribute(
        "aria-label", "a1 · Quota paused (usage limit and monthly spend limit) · retries ~4:10am",
    )
    pill.click()
    popover = page.locator('.pill-popover[data-agent="a1"]')
    expect(popover).to_be_visible()
    pill.click()
    expect(popover).to_have_count(0)
    if screenshots:
        page.locator("#agent-status").screenshot(path=screenshots / "quota-presence.png", animations="disabled")

    sockets[0].send(json.dumps({"type": "history_complete", "has_more": {}}))
    record = {
        "id": 1, "sender": "system", "type": "system", "channel": "general", "time": "04:10:00",
        "text": "a1 · Quota paused · usage limit and monthly spend limit · retries ~4:10am · active Jobs preserved",
        "metadata": {"agent_status": True},
    }
    sockets[0].send(json.dumps({"type": "message", "data": record}))
    status = page.get_by_text("a1 · Quota paused", exact=False)
    expect(status).to_be_visible()
    if screenshots:
        status.screenshot(path=screenshots / "quota-status.png", animations="disabled")

    page.evaluate("job => Hub.emit('jobs', {data: [job]})", job)
    page.locator("#jobs-toggle").click()
    page.evaluate("() => openJobConversation(42)")
    card = page.locator("#job-quota-card")
    expect(card).to_be_visible()
    expect(card).to_contain_text("a1 is quota-paused on Job #42")
    expect(card).to_contain_text("Auto-handoff in 8m")
    expect(card).to_contain_text("Ownership and checkpoint are preserved")
    if screenshots:
        card.screenshot(path=screenshots / "quota-job-card.png", animations="disabled")
    card.get_by_role("button", name="Keep waiting").click()
    expect(card.get_by_role("status")).to_have_text("Keeping current handoff policy.")
    assert choices == [{"choice": "wait", "episode": "fixture"}]

    page.locator("#settings-toggle").click()
    page.get_by_text("Server & Data", exact=True).click()
    control = page.get_by_label("Quota auto-handoff", exact=True)
    expect(control).to_have_value("10")
    expect(control).to_be_editable()
    if screenshots:
        page.locator(".quota-handoff-setting").screenshot(
            path=screenshots / "quota-grace-setting.png", animations="disabled",
        )
    control.fill("0")
    control.press("Enter")
    expect(page.locator("#quota-grace-feedback")).to_have_text("✓ Saved")
    assert saves == [{"quota_handoff_grace_minutes": 0}]
    control.fill("1441")
    control.press("Enter")
    expect(page.locator("#quota-grace-feedback")).to_contain_text("Enter a whole number from 0 to 1440")
    assert len(saves) == 1
    page.evaluate("settings => applySettings({...settings, quota_handoff_editable: false})", settings)
    expect(control).not_to_be_editable()
    assert not errors, errors


def check_activity_pill(page, url, screenshots, theme):
    mock_chat_routes(page, lambda socket: socket.on_message(lambda _frame: None))
    page.route("**/api/managed/a1/request", lambda route: route.fulfill(
        json={"kind": "permission", "detail": "Review the fixture request", "choices": ["Accept"]},
    ))
    page.goto(url)
    page.evaluate("""theme => {
        document.documentElement.dataset.theme = theme;
        applyAgentConfig({a1: {label: 'a1', color: '#60a5fa', state: 'active'}});
    }""", theme)
    pill = page.locator("#status-a1")
    dot = pill.locator(".status-dot")
    for status in (
        "Working",
        "Working · running command",
        "Working · reading files",
        "Working · editing files",
        "Working · searching",
        "Working · running tests",
        "Waiting for approval",
        "Blocked on You",
        "Sign-in required",
        "Rate-Limited",
        "Status unavailable",
        "Check prior work",
        "Idle",
    ):
        page.evaluate("""status => {
            const payload = {a1: {label: 'a1', available: true,
                busy: status.startsWith('Working'), managed_status: status}};
            presenceUi.updateStatus(payload);
            const observer = new MutationObserver(() => {});
            observer.observe(document.querySelector('#status-a1'),
                {attributes: true, attributeFilter: ['aria-label']});
            presenceUi.updateStatus(payload);
            if (observer.takeRecords().length) throw new Error('Repeated status changed aria-label');
            observer.disconnect();
        }""", status)
        expect_name_and_dot(pill)
        dot_class = "working" if status.startswith("Working") else "available"
        assert dot_class in pill.get_attribute("class").split()
        expect(dot).to_have_css("background-color", "rgb(96, 165, 250)")
        needs_review = status in ("Waiting for approval", "Blocked on You")
        hint = f"{status} · Review request" if needs_review else status
        expect(pill).to_have_attribute("data-hint", hint)
        expect(pill).to_have_attribute("aria-label", f"a1 · {hint}")
        if screenshots:
            pill.screenshot(path=screenshots / f"{theme}-340-{status}.png",
                            animations="disabled")
        if needs_review:
            pill.click()
            dialog = page.get_by_role("dialog")
            expect(dialog).to_contain_text("Review the fixture request")
            dialog.get_by_role("button", name="Close").click()
            expect(dialog).to_have_count(0)

    page.evaluate("""() => presenceUi.updateStatus({a1: {
        label: 'a1', available: true, busy: true, activity_known: false
    }})""")
    expect_name_and_dot(pill, unknown=True)
    expect(pill).to_have_attribute("data-hint", "Activity unknown · screen unavailable")
    expect(pill).to_have_attribute("aria-label", "a1 · Activity unknown · screen unavailable")
    assert "available" in pill.get_attribute("class").split()
    if screenshots:
        pill.screenshot(path=screenshots / f"{theme}-340-Unknown.png", animations="disabled")

    page.evaluate("() => presenceUi.updateStatus({a1: {label: 'a1', available: false}})")
    expect_name_and_dot(pill)
    assert "offline" in pill.get_attribute("class").split()
    assert pill.get_attribute("aria-label") is None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parents[2]
    server = FixtureServer(("127.0.0.1", 0), partial(QuietHandler, directory=root))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"))
            page = browser.new_page(viewport={"width": 1280, "height": 900}, timezone_id="America/Los_Angeles",
                                    locale="en-US")
            check_quota(page, f"http://127.0.0.1:{server.server_port}/static/index.html", args.screenshots)
            for theme in ("dark", "light"):
                narrow = browser.new_page(viewport={"width": 340, "height": 720})
                check_activity_pill(narrow, f"http://127.0.0.1:{server.server_port}/static/index.html",
                                    args.screenshots, theme)
                narrow.close()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
    print("PASS: quota presence, /status, Job decision card and settings")


if __name__ == "__main__":
    main()
