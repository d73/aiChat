"""Check Sessions in the full chat shell with isolated HTTP and WebSocket fixtures."""

import json
import os
import re
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

from side_panels import QuietHandler, mock_chat_routes


def check_sessions(page, url):
    errors = []
    sockets = []
    frames = []
    requests = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def accept_dialog(dialog):
        dialog.accept()

    def connect(socket):
        sockets.append(socket)
        socket.on_message(lambda frame: frames.append(json.loads(frame)))
        socket.send(json.dumps({"type": "history_complete", "has_more": {}}))

    def session_api(route):
        request = route.request
        parsed = urlsplit(request.url)
        endpoint = parsed.path.rsplit("/", 1)[-1]
        requests.append(endpoint)
        if endpoint == "templates":
            route.fulfill(json=[template])
        elif endpoint == "active-all":
            route.fulfill(json=[session])
        elif endpoint == "active":
            channel = parse_qs(parsed.query).get("channel", [""])[0]
            route.fulfill(body=json.dumps(session if channel == "general" else None),
                          content_type="application/json")
        elif endpoint == "start":
            assert request.post_data_json == {
                "template_id": "review", "channel": "general",
                "cast": {"reviewer": "codex"}, "goal": "Review changes",
                "started_by": username,
            }
            route.fulfill(status=409, json={"error": "A session is already active"})
        elif endpoint == "end":
            route.fulfill(status=409, json={"error": "Session could not be ended"})
        else:
            raise AssertionError(f"Unexpected Sessions endpoint {endpoint}")

    def send(event):
        sockets[0].send(json.dumps(event))

    template = {
        "id": "review", "name": "Code Review", "description": "Review a change",
        "roles": ["reviewer"],
        "phases": [{"name": "Read", "participants": ["reviewer"]},
                   {"name": "Report", "participants": ["reviewer"]}],
    }
    session = {
        "id": "session-1", "channel": "general", "template_name": "Code Review",
        "phase_name": "Read", "current_phase": 0, "total_phases": 2,
        "state": "waiting", "waiting_on": "codex",
    }
    page.on("dialog", accept_dialog)
    mock_chat_routes(page, connect)
    page.route(re.compile(r"/api/sessions/"), session_api)
    page.goto(url)
    username = page.evaluate("username")
    bar = page.locator("#session-bar")
    expect(bar).to_be_visible()
    expect(bar.locator(".session-phase")).to_have_text("Read (1/2)")
    expect(bar.locator(".session-waiting")).to_have_text("Waiting for codex")
    assert requests == ["templates", "active-all", "active"], requests

    page.evaluate("agentConfig = {codex: {state: 'active'}}")
    page.locator("#session-launch-btn").press("Enter")
    launcher = page.locator("#session-launcher-modal")
    expect(launcher).to_have_css("display", "flex")
    goal = launcher.locator("#session-goal-input")
    expect(goal).to_be_focused()
    goal.fill("Review changes")
    launcher.get_by_text("Code Review", exact=True).click()
    choices = launcher.locator(".session-cast-select")
    expect(choices).to_have_count(2)
    choices.first.select_option(label=username)
    expect(choices.last).to_have_value(username)
    choices.first.select_option("codex")
    expect(choices.last).to_have_value("codex")
    with page.expect_event("dialog") as start_error:
        launcher.get_by_role("button", name="Start Session").click()
    assert start_error.value.message == "A session is already active"
    expect(launcher).to_have_count(0)

    send({"type": "session", "action": "update", "data": {
        **session, "current_phase": 1, "phase_name": "Report", "state": "paused",
    }})
    expect(bar.locator(".session-phase")).to_have_text("Report (2/2)")
    expect(bar.locator(".session-waiting")).to_have_text("Paused")
    end = bar.get_by_role("button", name="End Session")
    end.press("Enter")
    bar.get_by_role("button", name="Cancel").press("Enter")
    expect(bar.locator("#session-end-confirm")).to_have_count(0)
    end.press("Enter")
    with page.expect_event("dialog") as end_error:
        bar.get_by_role("button", name="Confirm end session").press("Enter")
    assert end_error.value.message == "Session could not be ended"
    expect(bar.locator("#session-end-confirm")).to_have_count(0)

    send({"type": "message", "data": {
        "id": 51, "type": "session_draft", "sender": "codex", "text": "Draft",
        "channel": "general", "timestamp": 1796148000,
        "metadata": {"draft_id": "review-draft", "proposed_by": "codex",
                     "valid": True, "template": template},
    }})
    draft = page.locator("#message-51.session-draft-card")
    expect(draft.locator(".session-draft-phase-detail")).to_have_count(2)
    draft.get_by_role("button", name="Request Changes").click()
    editor = draft.locator("textarea")
    expect(editor).to_be_focused()
    editor.press("Escape")
    expect(editor).to_have_count(0)
    draft.get_by_role("button", name="Request Changes").click()
    editor.fill("Add time for discussion")
    editor.press("Enter")
    expect(editor).to_have_count(0)
    assert any(frame["type"] == "message" and "Add time for discussion" in frame["text"]
               for frame in frames), frames

    send({"type": "session", "action": "complete", "data": {
        **session, "output_message_id": 51,
    }})
    expect(draft).to_have_class(re.compile(r"\bsession-output\b"))
    expect(bar).to_be_hidden()
    assert not errors, errors


def main():
    root = Path(__file__).resolve().parents[2]
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(QuietHandler, directory=str(root)),
    )
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"),
            )
            page = browser.new_page()
            check_sessions(page, f"http://127.0.0.1:{server.server_port}/static/index.html")
            browser.close()
        print("PASS: Sessions cold start, cast, WebSocket events, focus, and errors")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
