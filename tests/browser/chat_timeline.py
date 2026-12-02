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
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("https://cdn.jsdelivr.net/npm/marked/**", lambda route: route.fulfill(
        body=marked, content_type="application/javascript",
    ))
    page.route("**/api/**", lambda route: route.fulfill(json=[]))
    page.route("**/sounds/**", lambda route: route.fulfill(status=204))

    initial = [
        message(10, "**bold** [Open](https://example.test/) & plain"),
        message(11, "summary <b>literal</b>", "summary"),
        message(12, "system notice", "system", sender="system"),
        message(13, "welcome", "join"),
        message(14, "session started", "session_start", sender="system", metadata={"goal": "Plan"}),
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
    send(sockets[0], "settings", data={"title": "agentchattr", "subtitle": ""})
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
