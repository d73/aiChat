"""Verify the full outgoing bubble is visible after its live echo."""

import os
import re
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright


class FixtureServer(ThreadingHTTPServer):
    # The page loads more than the default five queued connections on Windows.
    request_queue_size = 64


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


def check(page, url):
    errors = []
    page.add_init_script("window.__SESSION_TOKEN__ = 'fixture-token'")

    page.on("pageerror", lambda error: errors.append(str(error)))

    page.route_web_socket(re.compile(r"/ws\?"), lambda _: None)
    page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
        body="window.marked = {setOptions() {}, parse: text => text};",
    ))
    page.goto(url, wait_until="domcontentloaded")
    page.evaluate("""() => {
        handleServerEvent({ type: 'settings', data: {} });
        handleServerEvent({ type: 'history', messages: Array.from({length: 80}, (_, id) =>
            ({id, type: 'chat', sender: 'fixture', text: 'Earlier message', channel: 'general'})) });
        handleServerEvent({ type: 'history_complete', has_more: {} });
    }""")
    page.wait_for_function("!historyLoading")
    page.wait_for_function("document.querySelectorAll('#messages .message').length >= 79")
    timeline = page.locator("#timeline")
    # Let the initial history scroll and layout restoration finish.
    page.wait_for_timeout(1000)
    timeline.hover()
    page.mouse.wheel(0, -1200)
    page.wait_for_function("!autoScroll && timeline.scrollHeight - timeline.scrollTop > timeline.clientHeight + 500")
    page.evaluate("""() => handleServerEvent({ type: 'message', data: {
        id: 1080, type: 'chat', channel: 'general', sender: 'fixture', text: 'Incoming'
    }})""")
    expect(page.locator("#message-1080")).not_to_be_in_viewport()

    # A scroll event during Send can clear autoScroll before the server echo.
    page.evaluate("""message => {
        const timeline = document.getElementById('timeline');
        timeline.scrollTo({ top: 240, behavior: 'instant' });
        autoScroll = false;
        message.sender = username;
        handleServerEvent({ type: 'message', data: message });
    }""", {"id": 1090, "type": "chat", "channel": "general", "text": "Wrapped outgoing message. " * 28})
    expect(page.locator("#message-1090")).to_be_in_viewport(ratio=1)
    assert page.locator("#timeline").evaluate("""el =>
        autoScroll && el.scrollHeight - el.clientHeight - el.scrollTop < 2""")
    assert not errors, errors


def main():
    root = Path(__file__).resolve().parents[2]
    server = FixtureServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"),
            )
            page = browser.new_page(has_touch=True, viewport={"width": 1280, "height": 760}, reduced_motion="reduce")
            page.set_default_timeout(8000)
            check(page, f"http://127.0.0.1:{server.server_port}/static/index.html")
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
    print("PASS: outgoing message fully visible")


if __name__ == "__main__":
    main()
