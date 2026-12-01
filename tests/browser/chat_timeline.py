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

    send(sockets[0], "message", data=message(61, "live while scrolled up"))
    scroll_anchor = page.locator("#scroll-anchor")
    expect(scroll_anchor).to_be_visible()
    expect(scroll_anchor.locator(".unread-badge")).to_have_text("1")
    scroll_anchor.click()
    expect(scroll_anchor).to_be_hidden()
    page.wait_for_function("window.autoScroll")
    print("PASS: keyboard paging, duplicate suppression, unread badge, and bottom jump")

    sockets[0].close(code=1012, reason="fixture reconnect")
    expect(first.locator(".msg-text")).to_have_text("edited offline", timeout=8000)
    expect(first).to_have_count(1)
    expect(page.locator("#message-8, #message-61")).to_have_count(0)
    expect(page.locator("#message-70 .msg-text")).to_have_text("queued live")
    expect(page.locator("#loading-indicator")).to_be_hidden()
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
