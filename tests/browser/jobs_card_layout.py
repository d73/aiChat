"""Verify the main Jobs card layout with both board presentations in headless Chromium."""

import argparse
import json
import os
import re
from datetime import datetime, timezone
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

from playwright.sync_api import TimeoutError, expect, sync_playwright

from side_panels import QuietHandler, mock_chat_routes

NOW = 1_800_000_000
LONG_CHANNEL = "enterprise-observability-platform-v2-" + "services_" * 6
LONG_TITLE = "Allow long channel names across the enterprise observability platform and preserve full title access"

CONTROL_IDLE_CLOCK = r"""(() => {
    window.jobsTestNow = TEST_NOW;
    Date.now = () => window.jobsTestNow;
    const schedule = window.setTimeout.bind(window);
    const cancel = window.clearTimeout.bind(window);
    let token = 0;
    window.setTimeout = (callback, delay, ...args) => {
        if (callback.name !== 'refreshIdleLabels') return schedule(callback, delay, ...args);
        window.idleTick = { callback, delay, token: --token };
        return token;
    };
    window.clearTimeout = id => {
        if (id === window.idleTick?.token) delete window.idleTick;
        if (!(id < 0)) cancel(id);
    };
})();"""


def timestamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc)


def check_board(page, url, mode, width, screenshots):
    errors = []
    sockets = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script(CONTROL_IDLE_CLOCK.replace("TEST_NOW", str(NOW * 1000)))

    job = {
        "id": 14, "uid": "job-14", "title": LONG_TITLE, "channel": LONG_CHANNEL,
        "status": "done", "created_at": NOW - 2400, "sort_order": 10,
        "assignee": "available-worker", "waiting_on": "Derek", "body": "Remove this list preview.",
        "watchdog": {"stalled": True},
        "messages": [
            {"id": 1, "timestamp": NOW - 359},
            {"id": 2, "timestamp": NOW - 22, "deleted": True},
            {"id": 3, "timestamp": "invalid"},
            {"id": 4, "timestamp": NOW - 900},
        ],
    }
    fallback = {
        "id": 5, "uid": "job-5", "title": "Check the portable build", "channel": "termgrid",
        "status": "done", "created_at": NOW - 660, "sort_order": 8, "messages": [
            {"id": 1, "timestamp": NOW - 30, "deleted": True},
            {"id": 2, "timestamp": None},
        ],
    }
    closed = {
        "id": 6, "uid": "job-6", "title": "Expand aiChat channel names", "channel": "aichat",
        "status": "archived", "created_at": NOW - 3600, "messages": [],
    }
    todo = {
        "id": 12, "uid": "job-12", "title": "Prepare release notes", "channel": "aichat",
        "status": "open", "created_at": NOW - 440, "messages": [],
    }
    jobs = [job, fallback, closed, todo]

    def send(kind, **fields):
        sockets[-1].send(json.dumps({"type": kind, **fields}))

    def connect(socket):
        sockets.append(socket)
        send("settings", data={"username": "Reviewer"})
        send("agents", data={"available-worker": {"label": "available-worker", "color": "#21bc89", "base": "codex", "state": "named"}})
        send("jobs", data=jobs)
        send("history_complete", has_more={})

    def api(route):
        path = urlsplit(route.request.url).path
        if path.endswith(("/messages", "/roles", "/active-all")):
            return route.fulfill(json=[])
        if path == "/api/sessions/active":
            return route.fulfill(body="null", content_type="application/json")
        return route.fulfill(json={})

    mock_chat_routes(page, connect)
    page.route("**/api/**", api)
    page.goto(url)
    try:
        page.wait_for_function("soundEnabled")
    except TimeoutError as error:
        raise AssertionError(f"Chat initialization failed: {errors}") from error
    panel = page.locator("#jobs-panel")
    panel.evaluate("(element, width) => element.style.setProperty('--panel-size', width + 'px')", width)
    if mode == "workflow":
        page.evaluate("""async () => {
            await jobsBoardReady;
            const update = registerJobPresentation('board-test', {awaiting_approval: 'Awaiting approval', done: 'Done'});
            update([
                {uid: 'job-14', stage: 'awaiting_approval', attention: true,
                    assignments: [{name: 'Available Workflow Worker', task: 'change', role: 'code', state: 'busy'}]},
                {uid: 'job-5', stage: 'done', assignments: []},
            ]);
        }""")
    page.locator("#jobs-toggle").click()
    expect(panel).to_have_css("width", f"{width}px")
    card = panel.locator('.job-card[data-id="14"]')
    title = card.get_by_role("button", name=f"Job #14: {LONG_TITLE}", exact=True)
    channel = card.locator(".job-channel")
    idle = card.locator(".job-idle")
    tooltip = page.locator(".job-card-tooltip")
    expect(card.locator(".job-card-header .job-id")).to_have_text("#14")
    expect(channel).to_have_text("#" + LONG_CHANNEL)
    expect(title).to_have_text(LONG_TITLE)
    expect(card.locator(".job-card-header .job-stalled-badge")).to_have_text("Stalled")
    expect(card.locator(".job-msg-count, .job-card-preview, .job-card-footer time")).to_have_count(0)
    expect(card.locator(".job-card-footer .job-waiting-on")).to_have_text("Waiting on: Derek")
    if mode == "workflow":
        expect(card.locator(".job-stage-badge")).to_have_text("Awaiting approval")
        expect(card.locator(".job-attention-dot")).to_be_visible()
        expect(card.locator(".job-assignment-worker")).to_have_text("Available Workflow Worker")
        expect(panel.locator('.job-card[data-id="5"] .job-idle')).to_have_count(0)
    else:
        expect(card.locator(".job-status-dot.done")).to_be_visible()
        expect(card.locator(".job-assignment-manual")).to_have_text("Assigned: available-worker")
        assigned = card.locator(".job-assignment-manual")
        expect(assigned).to_have_css("color", "rgb(33, 188, 137)")
        for prop in ("padding", "border-radius", "background-color", "line-height"):
            value = assigned.evaluate("(el, prop) => getComputedStyle(el).getPropertyValue(prop)", prop)
            expect(card.locator(".job-waiting-on")).to_have_css(prop, value)
        expect(panel.locator('.job-card[data-id="5"] .job-idle')).to_have_text("11m")
        expect(panel.locator('.job-card[data-id="5"] .job-idle')).to_have_attribute("data-hint", re.compile("created"))
        panel.locator(".jobs-group-header.archived").click()
    if width == 260:
        pills = card.locator(".job-assignment").all()
        assert pills[1].bounding_box()["y"] > pills[0].bounding_box()["y"]
    expect(panel.locator('.job-card[data-id="6"] .job-idle')).to_have_count(0)
    expect(panel.locator('.job-card[data-id="6"] .job-card-footer')).to_have_count(0)
    expect(panel.locator('.job-card[data-id="12"] .job-idle')).to_have_text("7m")
    expect(idle).to_be_hidden()
    assert page.evaluate("window.idleTick.delay") == 1_000
    title.focus()
    page.evaluate("window.cardBeforeIdleTick = document.querySelector('.job-card[data-id=\"14\"]')")
    page.evaluate("() => { window.jobsTestNow += 1000; window.idleTick.callback(); }")
    expect(idle).to_have_text("6m")
    expect(idle).to_have_attribute("datetime", timestamp(NOW - 359).isoformat(timespec="milliseconds").replace("+00:00", "Z"))
    expect(idle).to_have_attribute("data-hint", re.compile("Idle 6 min · last message"))
    expect(title).to_be_focused()
    assert page.evaluate("window.cardBeforeIdleTick === document.querySelector('.job-card[data-id=\"14\"]')")

    grip = panel.locator(".side-panel-grip").bounding_box()
    edge = grip["x"] + grip["width"]
    assert card.bounding_box()["x"] >= edge
    if mode == "manual":
        heading = panel.locator(".jobs-group-header.done")
        assert title.bounding_box()["x"] == heading.evaluate(
            "el => el.getBoundingClientRect().left + parseFloat(getComputedStyle(el).paddingLeft)")
        # Compact themes can reduce the card inset to just a few pixels.
        theme = page.add_style_tag(content="#jobs-panel .job-card { padding: 7px !important; }")
        for selector in (".job-card-header", ".job-title", ".job-card-footer"):
            assert card.locator(selector).bounding_box()["x"] >= edge + 7
        if screenshots:
            panel.screenshot(path=screenshots / f"compact-{width}.png", animations="disabled")
        theme.evaluate("el => el.remove()")

    header = card.locator(".job-card-header").bounding_box()
    assert all(
        header["x"] <= bounds["x"] and bounds["x"] + bounds["width"] <= header["x"] + header["width"] + 1
        for bounds in (channel.bounding_box(), idle.bounding_box())
    )
    assert title.evaluate("element => element.scrollWidth > element.clientWidth")
    assert title.evaluate("element => getComputedStyle(element).whiteSpace") == "nowrap"

    page.mouse.move(0, 0)
    if tooltip.count():
        page.keyboard.press("Escape")
    channel.hover()
    expect(tooltip).to_have_text("#" + LONG_CHANNEL)
    tooltip.hover()
    expect(tooltip).to_be_visible()
    page.keyboard.press("Escape")
    expect(tooltip).to_have_count(0)
    page.mouse.move(0, 0)
    title.press("Shift+Tab")
    expect(channel).to_be_focused()
    expect(tooltip).to_have_text("#" + LONG_CHANNEL)
    page.keyboard.press("Tab")
    expect(title).to_be_focused()
    expect(tooltip).to_have_text(LONG_TITLE)
    tip = tooltip.bounding_box()
    assert tip["x"] >= 0 and tip["x"] + tip["width"] <= page.viewport_size["width"]
    if screenshots and width == 260:
        page.screenshot(path=screenshots / f"{mode}-260-full-title.png", animations="disabled")
    page.keyboard.press("Escape")
    expect(tooltip).to_have_count(0)
    expect(title).to_be_focused()

    page.evaluate("""() => {
        jobUnread[14] = 100;
        renderJobsList();
    }""")
    badge = card.locator(".job-unread-dot")
    expect(badge).to_have_text("99+")
    expect(card.get_by_role("img", name="100 unread messages")).to_be_visible()
    expect(title).to_be_focused()
    page.keyboard.press("Escape")
    if screenshots:
        panel.screenshot(path=screenshots / f"{mode}-{width}.png", animations="disabled")

    title.press("Enter")
    detail = panel.locator("#jobs-conversation-view")
    expect(detail).to_be_visible()
    page.wait_for_function("!window.idleTick")
    detail.get_by_role("button", name="Back to Jobs").click()
    expect(title).to_be_focused()
    expect(badge).to_have_count(0)

    # Job event data refreshes the activity source before the next idle tick.
    send("job", action="message", data={"job_id": 14, "message": {
        "id": 100, "timestamp": NOW + 1, "sender": "Coordinator", "type": "chat", "text": "New update",
    }})
    expect(badge).to_have_text("1")
    expect(idle).to_be_hidden()
    send("job", action="message_delete", data={"job_id": 14, "message_id": 100})
    expect(idle).to_have_text("6m")
    expect(title).to_be_focused()

    if mode == "manual" and width == 420:
        # Job order still persists through the existing drag/drop path.
        fallback_card = panel.locator('.job-card[data-id="5"]')
        data_transfer = page.evaluate_handle("new DataTransfer()")
        fallback_card.dispatch_event("dragstart", {"dataTransfer": data_transfer})
        with page.expect_request("**/api/jobs/reorder") as reorder:
            card.dispatch_event("drop", {"dataTransfer": data_transfer, "clientY": card.bounding_box()["y"] + 1})
        assert reorder.value.post_data_json == {"status": "done", "ordered_ids": [5, 14]}

    page.locator("#inbox-toggle").click()
    page.wait_for_function("!window.idleTick")
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parents[2]
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"))
            url = f"http://127.0.0.1:{server.server_port}/static/index.html"
            for mode in ("manual", "workflow"):
                for width in (420, 260):
                    page = browser.new_page(viewport={"width": 1280 if width == 420 else 670, "height": 900},
                                            reduced_motion="reduce")
                    page.set_default_timeout(8000)
                    check_board(page, url, mode, width, args.screenshots)
                    page.close()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
    print("PASS: Three-row Jobs cards, idle tick, full-name access, unread, and drag/drop in manual and workflow modes")


if __name__ == "__main__":
    main()
