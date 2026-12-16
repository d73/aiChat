"""Exercise channel child navigation against isolated WebSocket and HTTP fixtures."""
import json
import os
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from side_panels import QuietHandler, mock_chat_routes


def check(page, url):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("window.__SESSION_TOKEN__='fixture-token'")
    sockets = []

    def connect(socket):
        sockets.append(socket)
        socket.send(json.dumps({"type": "settings", "data": {
            "username": "Reviewer", "channels": ["general", "work"],
            "ui_prefs": {"sidebar_mode": "sidebar", "channel_attention": "highlight"},
        }}))
        socket.send(json.dumps({"type": "history_complete", "has_more": {}}))

    mock_chat_routes(page, connect)
    page.route("**/api/messages/17", lambda route: route.fulfill(json={
        "channel": "work", "id": 17, "uid": "decision", "type": "decision",
        "metadata": {"choices": ["Yes", "No"], "resolved": False},
    }))
    page.goto(url)
    side = page.locator("#channel-sidebar")
    expect(side).to_be_visible()
    page.evaluate("async () => { await jobDetailReady; await jobsBoardReady; }")
    jobs = [
        {"id": 1, "channel": "general", "status": "done", "title": "Another wait", "waiting_on": "worker"},
        {"id": 2, "channel": "work", "status": "open", "title": "Review", "waiting_on": "Reviewer"},
        {"id": 3, "channel": "work", "status": "done", "title": "Decision",
         "decision_cards": [{"message_id": 17, "message_uid": "decision"}]},
    ] + [{"id": i, "channel": "work", "status": "archived", "title": "Closed", "waiting_on": "Reviewer"}
         for i in range(10, 115)]
    sockets[-1].send(json.dumps({"type": "jobs", "data": jobs}))
    work = side.get_by_role("group", name="Jobs in #work")
    expect(work.locator(".sidebar-job-open")).to_have_count(2)
    expect(side.locator("#sidebar-attention-count")).to_have_text("2")
    closed = work.get_by_role("button", name="Closed (105)")
    closed.press("Enter")
    expect(work.locator(".job-trash-btn")).to_have_count(105)
    expect(closed).to_be_focused()
    closed.click()
    expect(work.locator(".job-trash-btn")).to_have_count(0)
    side.locator("#sidebar-needs-you").click()
    cards = page.locator("#jobs-list .job-card")
    expect(cards).to_have_count(2)
    expect(page.locator('#jobs-list .job-card[data-id="1"]')).to_have_count(0)
    sockets[-1].send(json.dumps({"type": "job", "action": "message", "data": {
        "job_id": 1, "message": {"id": 23, "sender": "worker", "text": "@Reviewer please check"},
    }}))
    expect(side.locator("#sidebar-attention-count")).to_have_text("3")
    expect(cards).to_have_count(3)
    page.locator("#jobs-filter-attention").click()
    expect(cards).to_have_count(108)
    page.evaluate("closeSidePanel('jobs')")
    work.locator('[data-job-id="2"]').press("Enter")
    expect(page.locator("#job-detail-id")).to_have_text("#2")
    expect(page.locator("#jobs-conv-input-text")).to_be_visible()
    assert page.evaluate("window.activeChannel") == "work"
    page.keyboard.press("Escape")
    expect(page.locator("#jobs-list-view")).to_be_visible()
    page.evaluate("closeSidePanel('jobs')")
    side.locator("#sidebar-all-jobs").click()
    expect(cards).to_have_count(108)
    assert not errors, errors


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root))) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"))
                for width in (1100, 650):
                    page = browser.new_page(viewport={"width": width, "height": 740})
                    page.set_default_timeout(5000)
                    check(page, f"http://127.0.0.1:{server.server_port}/static/index.html")
                    page.close()
                browser.close()
        finally:
            server.shutdown()
    print("PASS: sidebar navigation, attention, closed groups and keyboard in both layouts")
