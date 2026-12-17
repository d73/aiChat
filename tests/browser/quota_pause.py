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
    assert "monthly spend limit" in pill.get_attribute("data-hint")
    expect(pill.locator(".status-quota-retry")).to_have_text("4:10am")
    if screenshots:
        page.locator("#agent-status").screenshot(path=screenshots / "quota-presence.png", animations="disabled")

    agent = page.locator("#status-a1")
    for label in ("Idle", "Working", "Blocked on You", "Idle"):
        page.evaluate("""label => presenceUi.updateStatus({a1: {
            label: 'a1', available: true, busy: label === 'Working', managed_status: label
        }})""", label)
        expect(agent).to_have_attribute("aria-label", "a1 · " + agent.get_attribute("data-hint"))
        assert agent.get_attribute("data-hint").startswith(label)
        if label == "Blocked on You":
            expect(agent).to_contain_text(label)
        else:
            expect(agent.locator(".pill-detail")).to_have_count(0, timeout=500)
            assert ("working" if label == "Working" else "available") in agent.get_attribute("class").split()
            if screenshots:
                agent.screenshot(path=screenshots / f"pill-{label}.png", animations="disabled")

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
    page.goto(url)
    page.evaluate("""theme => {
        document.documentElement.dataset.theme = theme;
        applyAgentConfig({a1: {label: 'a1', color: '#60a5fa', state: 'active'}});
    }""", theme)
    pill = page.locator("#status-a1")
    dot = pill.locator(".status-dot")
    for status, detail in (
        ("Working", None),
        ("Working · running tests", "running tests"),
        ("Working · running command", None),
        ("Waiting for approval", "Waiting for approval"),
        ("Idle", None),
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
        badge = pill.locator(".pill-detail")
        if detail is None:
            expect(badge).to_have_count(0)
        else:
            expect(badge).to_have_text(detail)
            assert badge.bounding_box()["width"] <= 85
        if status == "Working · running command":
            expect(pill).to_have_text("a1", use_inner_text=True)
            expect(pill).to_have_attribute("data-hint", status)
            expect(dot).to_be_visible()
            expect(dot).to_have_css("background-color", "rgb(96, 165, 250)")
        expect(pill).to_have_attribute("aria-label", "a1 · " + pill.get_attribute("data-hint"))
        if screenshots:
            state = status.removeprefix("Working · ") if status.startswith("Working · ") else status.split()[0]
            pill.screenshot(path=screenshots / f"{theme}-340-{state}-{detail or 'dot'}.png",
                            animations="disabled")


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
