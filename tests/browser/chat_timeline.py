"""Exercise timeline parity through the real page and a routed WebSocket."""
import argparse
import json
import re
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from side_panels import QuietHandler


def message(msg_id, text, kind="chat", **fields):
    return {
        "id": msg_id,
        "sender": "fixture",
        "type": kind,
        "text": text,
        "time": "12:00:00",
        "timestamp": 1764580800,
        "channel": "general",
        **fields,
    }


def send(socket, kind, **fields):
    socket.send(json.dumps({"type": kind, **fields}))


def verify(page, url, marked):
    errors, sockets, requests = [], [], []
    away_requests, resolved_choices = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("https://cdn.jsdelivr.net/npm/marked/**", lambda route: route.fulfill(
        body=marked, content_type="application/javascript",
    ))
    page.route("**/api/**", lambda route: route.fulfill(json=[]))
    page.route("**/sounds/**", lambda route: route.fulfill(status=204))
    page.route("**/api/settings", lambda route: route.fulfill(json={"away": {"on": False}}))
    page.route("**/api/decision-mail", lambda route: route.fulfill(json={
        "15": {"status": "emailed", "emailed_at": "2025-12-01T12:07:00Z"},
        "17": {"status": "send_uncertain", "emailed_at": None, "resolved_at": None},
        "18": {"status": "attachment_pending", "reason": "unavailable", "emailed_at": None, "resolved_at": None},
    }))

    def resolve_choice(route):
        chosen = route.request.post_data_json
        resolved_choices.append(chosen)
        route.fulfill(json={"ok": True})
        send(sockets[0], "message_update", message={
            "id": 15, "type": "decision",
            "metadata": {"choices": ["Monday", "Tuesday"], "resolved": True, "chosen": chosen["choice"]},
        })

    page.route("**/api/messages/15/resolve_decision", resolve_choice)

    initial = [
        message(10, "**bold** [Open](https://example.test/) & plain"),
        message(11, "summary <b>literal</b>", "summary"),
        message(12, "system notice", "system", sender="system"),
        message(13, "welcome", "join"),
        message(14, "session started", "session_start", sender="system", metadata={"goal": "Plan"}),
        message(15, "Choose a date", "decision", metadata={"choices": ["Monday", "Tuesday"]}),
        message(16, "Choose a time", "decision", metadata={"choices": ["Morning", "Evening"]}),
        message(17, "Choose a location", "decision", metadata={"choices": ["Inside", "Outside"]}),
        message(18, "Choose a mockup", "decision", metadata={"choices": ["First", "Second"]}),
        *(message(num, f"Filler {num}") for num in range(20, 60)),
    ]

    def connect(socket):
        sockets.append(socket)

        def handle_frame(frame):
            event = json.loads(frame)
            if event["type"] == "load_earlier":
                requests.append(event)
                send(socket, "history_earlier", channel="general", has_more=False, messages=[
                    message(8, "earlier"),
                    message(8, "duplicate"),
                    message(10, "already loaded"),
                ])
            if event["type"] == "update_settings" and "away" in event["data"]:
                away = event["data"]["away"]
                away_requests.append(away)
                data = {"away": away} if len(away_requests) < 3 else {}
                send(socket, "settings", data=data, typography_request_id=event["typography_request_id"])

        socket.on_message(handle_frame)
        if len(sockets) == 1:
            send(socket, "history", messages=initial)
            send(socket, "history_complete", has_more={"general": True})
        elif len(sockets) == 2:
            send(socket, "history", messages=[message(10, "edited offline")])
            send(socket, "message", data=message(10, "duplicate replay"))
            send(socket, "message", data=message(70, "queued live"))
            send(socket, "history_complete", has_more={})

    page.route_web_socket(re.compile(r"/ws\?"), connect)
    page.goto(url)
    expect(page).to_have_title("dChatroom")
    icon = page.locator('link[rel="icon"]')
    expect(icon).to_have_attribute("type", "image/svg+xml")
    icon_url = icon.evaluate("node => node.href")
    response = page.request.get(icon_url)
    assert response.ok and response.headers["content-type"].startswith("image/svg+xml")
    send(sockets[0], "settings", data={"title": "dChatroom", "subtitle": ""})
    expect(page).to_have_title("dChatroom")
    send(sockets[0], "settings", data={"title": "Build room", "subtitle": "Stage 4"})
    expect(page).to_have_title("Build room - Stage 4")
    first = page.locator("#message-10")
    expect(first.locator(".msg-text strong")).to_have_text("bold")
    link = first.get_by_role("link", name="Open")
    expect(link).to_have_attribute("href", "https://example.test/")
    expect(link).to_have_attribute("target", "_blank")
    expect(page.locator("#message-11 .summary-text")).to_have_text("summary <b>literal</b>")
    expect(page.locator("#message-12.system-msg")).to_have_text("system notice")
    expect(page.locator("#message-13.join-msg")).to_have_text("fixture joined")
    expect(page.locator("#message-14.session-banner-start strong")).to_have_text("session started")

    send(sockets[0], "message", data=message(60, "reply", reply_to=10))
    reply = page.locator("#message-60 .reply-quote")
    expect(reply).to_contain_text("fixture")
    reply.click()
    expect(first).to_have_class(re.compile(r"\bhighlight\b"))
    reply_action = first.get_by_role("button", name="Reply", exact=True)
    reply_action.focus()
    expect(reply_action).to_be_focused()
    reply_action.press("Enter")
    expect(page.locator("#reply-preview")).to_be_visible()
    page.locator("#input").press("Escape")
    expect(page.locator("#reply-preview")).to_be_hidden()
    print("PASS: cold load, message dispatch, formatting, links, and keyboard reply")

    page.locator("#timeline").evaluate("(node) => node.scrollTop = 0")
    page.wait_for_function("!window.autoScroll")
    earlier = page.get_by_role("button", name="Load earlier messages")
    expect(earlier).to_have_attribute("aria-busy", "false")
    earlier.focus()
    earlier.press("Enter")
    expect(page.locator("#message-8")).to_have_count(1)
    expect(page.locator("#message-8")).to_contain_text("earlier")
    expect(first).to_have_count(1)
    expect(earlier).to_be_hidden()
    assert requests == [{"type": "load_earlier", "channel": "general", "before_id": 10, "limit": 50}], requests

    scroll_anchor = page.get_by_role("button", name="Jump to latest")
    unread = page.locator("#unread-message-status[role=status]")
    for theme, key, msg_id in (("dark", "Enter", 61), ("light", "Space", 62)):
        send(sockets[0], "settings", data={"theme_mode": theme})
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        page.locator("#timeline").evaluate("(node) => node.scrollTop = 0")
        page.wait_for_function("!window.autoScroll")
        send(sockets[0], "message", data=message(msg_id, "live while scrolled up"))
        expect(scroll_anchor.locator(".unread-badge")).to_have_text("1")
        expect(unread).to_have_text("1 unread message")
        # The footer follows the jump button in tab order.
        page.locator("footer").evaluate("node => { node.tabIndex = -1; node.focus(); }")
        page.keyboard.press("Shift+Tab")
        expect(scroll_anchor).to_be_focused()
        expect(scroll_anchor).to_have_css("outline-style", "solid")
        page.keyboard.press(key)
        expect(page.locator("#scroll-anchor")).to_be_hidden()
        expect(page.locator("#timeline")).to_be_focused()
        expect(unread).to_be_empty()
        page.wait_for_function("window.autoScroll")
    print("PASS: keyboard paging, duplicate suppression, unread badge, and bottom jump")

    away = page.locator("#away-toggle")
    off = "Away mode: Off — Click to email new decisions immediately"
    on = "Away mode: On · Clears on next message or after 8h"
    expect(away).to_have_attribute("title", off)
    expect(away).to_have_attribute("aria-label", off)
    expect(away).to_have_attribute("aria-pressed", "false")
    expect(away.locator(".away-dot")).to_be_hidden()
    away.click()
    expect(away).to_have_attribute("aria-pressed", "true")
    expect(away).to_have_attribute("title", on)
    expect(away).to_have_attribute("aria-label", on)
    expect(away.locator(".away-dot")).to_be_visible()

    emailed = page.locator("#message-15 .decision-mail-badge")
    expect(emailed).to_have_attribute("title", re.compile(r"^Emailed at \d\d:07 · Waiting for reply$"))
    expect(emailed.locator("svg rect")).to_be_visible()
    resolved = page.locator("#message-16 .decision-mail-badge")
    expect(resolved).to_be_hidden()
    send(sockets[0], "decision_mail", data={
        "msg_id": 16, "status": "resolved_via_email", "resolved_at": 1764580800,
    })
    expect(resolved).to_have_attribute("title", re.compile(r"^Resolved via email reply at \d\d:\d\d$"))
    expect(resolved.locator("svg path")).to_be_visible()
    expect(resolved.locator("svg rect")).to_have_count(0)

    uncertain_label = "Email delivery couldn’t be confirmed. Reply in dChatroom."
    uncertain_snapshot = page.locator("#message-17").get_by_role("img", name=uncertain_label)
    expect(uncertain_snapshot).to_have_attribute("title", uncertain_label)
    expect(uncertain_snapshot).to_have_css("color", "rgb(146, 64, 14)")

    held_card = page.locator("#message-18")
    held = held_card.locator(".decision-mail-badge")
    reason_label = "Email pending: attachment unavailable. Reply in dChatroom."
    expect(held_card.get_by_role("img", name=reason_label, exact=True)).to_be_visible()
    expect(held).to_have_attribute("title", reason_label)
    expect(held).to_have_css("color", "rgb(146, 64, 14)")
    clock_icon = held.locator("svg")
    expect(clock_icon).to_have_attribute("aria-hidden", "true")
    expect(clock_icon).to_have_css("width", "14px")
    expect(clock_icon).to_have_css("height", "14px")
    expect(clock_icon.locator("circle")).to_have_attribute("r", "3.2")
    expect(clock_icon.locator("path")).to_have_count(2)
    expect(held_card.get_by_role("button", name="First", exact=True)).to_be_enabled()

    send(sockets[0], "settings", data={"theme_mode": "dark"})
    expect(held).to_have_css("color", "rgb(251, 191, 36)")
    for reason, description in (
        ({"reason": "invalid"}, "attachment couldn’t be verified"),
        ({"reason": "oversized"}, "attachments exceed the size limit"),
        ({"reason": "no_capable_leader"}, "no available email sender can attach the files"),
        ({"reason": "<script>unexpected</script>"}, "attachment issue"),
        ({}, "attachment issue"),
    ):
        send(sockets[0], "decision_mail", data={"msg_id": 18, "status": "attachment_pending", **reason})
        label = f"Email pending: {description}. Reply in dChatroom."
        expect(held).to_have_attribute("title", label)
        expect(held).to_have_attribute("aria-label", label)
    send(sockets[0], "decision_mail", data={
        "msg_id": 18, "status": None, "emailed_at": None, "resolved_at": None,
    })
    expect(held).to_be_hidden()
    send(sockets[0], "decision_mail", data={"msg_id": 18, "status": "emailed", "emailed_at": 1764580800})
    expect(held).to_have_attribute("data-status", "emailed")
    expect(held.locator("svg rect")).to_be_visible()
    expect(away).to_have_attribute("aria-pressed", "true")
    print("PASS: held attachment snapshot and updates, reason labels, both themes, clear, and sent transition")

    send(sockets[0], "decision_mail", data={
        "msg_id": 15, "status": "send_uncertain", "emailed_at": None, "resolved_at": None,
    })
    expect(emailed).to_have_attribute("data-status", "send_uncertain")
    expect(emailed).to_have_attribute("title", uncertain_label)
    expect(emailed).to_have_attribute("aria-label", uncertain_label)
    expect(emailed).to_have_css("color", "rgb(251, 191, 36)")
    warning_icon = emailed.locator("svg")
    expect(warning_icon).to_have_attribute("viewBox", "0 0 16 16")
    expect(warning_icon).to_have_attribute("aria-hidden", "true")
    expect(warning_icon).to_have_css("width", "14px")
    expect(warning_icon).to_have_css("height", "14px")
    expect(warning_icon.locator("path")).to_be_visible()
    expect(warning_icon.locator("circle")).to_be_visible()
    expect(away).to_have_attribute("aria-pressed", "true")

    page.locator("#message-15").get_by_role("button", name="Monday").click()
    expect(page.locator("#message-15 .decision-resolved")).to_contain_text("Monday")
    assert resolved_choices == [{"choice": "Monday"}], resolved_choices
    send(sockets[0], "decision_mail", data={"msg_id": 15, "status": None})
    expect(emailed).to_be_hidden()
    expect(away).to_have_attribute("aria-pressed", "true")
    print("PASS: uncertain-delivery snapshot and live update, both themes, choice resolution, and badge removal")

    away.click()
    expect(away).to_have_attribute("aria-pressed", "false")
    send(sockets[0], "settings", data={"away": {"on": True}})
    expect(away).to_have_attribute("aria-pressed", "true")
    send(sockets[0], "settings", data={"away": {"on": False}})
    expect(away).to_have_attribute("aria-pressed", "false")
    away.click()
    expect(page.locator("#action-error")).to_contain_text("The server did not apply the requested setting.")
    expect(away).to_have_attribute("aria-pressed", "false")
    assert away_requests == [{"on": True}, {"on": False}, {"on": True}], away_requests
    page.locator("#action-error").get_by_role("button", name=re.compile("dismiss", re.I)).click()
    print("PASS: Away setting and server sync, delivery badges, browser choice, and rejected setting")

    connection = page.locator("#connection-status[role=status]")
    expect(connection).to_be_empty()
    sockets[0].close(code=1012, reason="fixture reconnect")
    expect(connection).to_have_text("Reconnecting to dChatroom…")
    expect(first.locator(".msg-text")).to_have_text("edited offline", timeout=8000)
    expect(first).to_have_count(1)
    expect(page.locator("#message-8, #message-61")).to_have_count(0)
    expect(page.locator("#message-70 .msg-text")).to_have_text("queued live")
    expect(page.locator("#loading-indicator")).to_be_hidden()
    expect(connection).to_have_text("Reconnected to dChatroom.")
    assert len(sockets) == 2, len(sockets)
    page.set_viewport_size({"width": 320, "height": 700})
    assert away.evaluate("button => button.getBoundingClientRect().right <= window.innerWidth")
    assert not errors, errors
    print("PASS: reconnect snapshot replaces the old timeline and replays queued live events")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--browser", type=Path)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    args = parser.parse_args()
    marked = (args.root / "tests/fixtures/marked-12.0.2.min.js").read_bytes()
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(args.root)))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with TemporaryDirectory(prefix="job114-browser-", dir=args.scratch) as profile, sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                profile, headless=True, executable_path=args.browser, viewport={"width": 1100, "height": 700},
            )
            try:
                verify(context.pages[0], f"http://127.0.0.1:{server.server_port}/static/index.html", marked)
            finally:
                context.close()
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
