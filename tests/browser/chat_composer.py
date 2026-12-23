"""Exercise composer behavior through the real page and routed network calls."""
import argparse
import json
import re
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from chat_timeline import message, send
from side_panels import QuietHandler


class FixtureServer(ThreadingHTTPServer):
    request_queue_size = 64


def verify(page, url, marked):
    errors, sockets, frames, uploads = [], [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("https://cdn.jsdelivr.net/npm/marked/**", lambda route: route.fulfill(
        body=marked, content_type="application/javascript",
    ))
    page.route("**/api/**", lambda route: route.fulfill(json=[]))
    page.route("**/api/upload", lambda route: uploads.append(route))
    page.route("**/sounds/**", lambda route: route.fulfill(status=204))
    page.add_init_script("window.__SESSION_TOKEN__ = 'fixture-token'")

    def connect(socket):
        sockets.append(socket)
        socket.on_message(lambda frame: frames.append(json.loads(frame)))
        send(socket, "agents", data={
            "c2": {"base": "codex", "label": "Worker Two", "color": "#aabbcc", "identity_id": "agent-two"},
            "c10": {"base": "codex", "label": "Worker Ten", "color": "#ddeeaa", "identity_id": "agent-ten"},
        })
        send(socket, "history", messages=[
            message(10, "agent message", sender="c2", sender_kind="agent", sender_identity="agent-two"),
            message(11, "bound reply", metadata={"job_reopen": True}),
        ])
        send(socket, "history_complete", has_more={})

    page.route_web_socket(re.compile(r"/ws\?"), connect)
    page.goto(url)
    input_box = page.locator("#input")
    expect(page.locator("#message-10 .msg-text")).to_have_text("agent message")
    assert page.evaluate("typeof window.Sessions.init === 'function'")
    assert page.evaluate("typeof window.getMentionCandidates === 'function'")

    input_box.fill("@Worker T")
    mention_menu = page.locator("#mention-menu")
    expect(mention_menu.locator(".mention-name")).to_have_text(["Worker Ten", "Worker Two"])
    options = page.get_by_role("listbox", name="Agent suggestions").get_by_role("option")
    expect(options.nth(0)).to_have_attribute("aria-selected", "true")
    expect(input_box).to_have_attribute("aria-activedescendant", options.nth(0).get_attribute("id"))
    input_box.press("ArrowDown")
    expect(options.nth(0)).to_have_attribute("aria-selected", "false")
    expect(options.nth(1)).to_have_attribute("aria-selected", "true")
    expect(input_box).to_have_attribute("aria-activedescendant", options.nth(1).get_attribute("id"))
    input_box.press("Tab")
    expect(input_box).to_have_value("@c2 ")
    expect(input_box).to_be_focused()
    expect(mention_menu).to_be_hidden()
    assert input_box.get_attribute("aria-activedescendant") is None
    assert not [frame for frame in frames if frame["type"] == "message"]
    input_box.fill("/summ")
    input_box.press("Tab")
    expect(input_box).to_have_value("/summary")
    assert not [frame for frame in frames if frame["type"] == "message"]
    input_box.fill("/summary @")
    expect(mention_menu).to_be_visible()
    input_box.press("Escape")
    expect(input_box).to_have_value("")
    input_box.fill("@c2 first line\nsecond line")
    input_box.press("Escape")
    expect(input_box).to_have_value("")
    expect(input_box).to_be_focused()
    expect(page.locator("#send")).to_be_disabled()
    expect(mention_menu).to_be_hidden()
    assert input_box.get_attribute("aria-activedescendant") is None
    print("PASS: cold load with Sessions, mention autocomplete, keyboard focus, and slash selection")

    input_box.fill("@c10 @c2 @c2 draft")
    page.locator("#message-10").get_by_role("button", name="Reply", exact=True).press("Enter")
    expect(page.locator("#reply-preview")).to_contain_text("agent message")
    expect(input_box).to_be_focused()
    expect(input_box).to_have_value("@c2 draft")
    expect(page.locator("#mention-all-toggle")).to_have_attribute("aria-pressed", "mixed")
    for invalid in ("hello", "me@c2.com", "ask `@c2`", "@unknown hello"):
        input_box.fill(invalid)
        expect(page.locator("#send")).to_be_disabled()
        input_box.press("Enter")
        expect(input_box).to_have_value(invalid)
    input_box.fill("@all line one")
    input_box.press("Shift+Enter")
    input_box.type("line two")
    expect(input_box).to_have_value("@all line one\nline two")
    input_box.press("Enter")
    expect(input_box).to_have_value("")
    expect(page.locator("#reply-preview")).to_be_hidden()
    expect(input_box).to_be_focused()

    def sent():
        return [frame for frame in frames if frame["type"] == "message"]

    assert sent() == [{
        "type": "message", "text": "@all line one\nline two", "sender": "user",
        "channel": "general", "attachments": [], "reply_to": 10,
    }], sent()
    page.locator("#message-11").get_by_role("button", name="Reply", exact=True).press("Enter")
    input_box.fill("@all bound answer")
    input_box.press("Enter")
    expect(input_box).to_have_value("")
    assert sent()[-1]["text"] == "@all bound answer" and sent()[-1]["reply_to"] == 11, sent()

    sockets[0].close(code=1012, reason="fixture reconnect")
    page.wait_for_function("window.ws.readyState !== WebSocket.OPEN")
    input_box.fill("@all unsent draft")
    input_box.press("Enter")
    expect(page.locator("#attachment-status")).to_have_text("Reconnecting. Your message has not been sent.")
    expect(input_box).to_have_value("@all unsent draft")
    page.wait_for_function("window.ws.readyState === WebSocket.OPEN")
    expect(input_box).to_have_value("@all unsent draft")
    assert len(sent()) == 2
    print("PASS: resolved reply identity, bound replies, multiline input, and disconnected draft preservation")

    input_box.evaluate("""input => {
        const files = new DataTransfer();
        files.items.add(new File(['fixture'], 'notes.txt', { type: 'text/plain' }));
        input.dispatchEvent(new ClipboardEvent('paste', {
            bubbles: true, cancelable: true, clipboardData: files,
        }));
    }""")
    send_button = page.locator("#send")
    expect(send_button).to_be_disabled()
    expect(page.locator("#attachment-status")).to_contain_text("notes.txt")
    assert len(uploads) == 1, len(uploads)
    request = uploads[0].request
    assert request.method == "POST"
    assert request.headers["x-session-token"] == "fixture-token"
    assert b'name="display_name"' in request.post_data_buffer and b"notes.txt" in request.post_data_buffer
    attachment = {"url": "/uploads/fixture.txt", "name": "notes.txt", "kind": "file", "size": 7}
    uploads[0].fulfill(json=attachment)
    expect(page.get_by_role("button", name="Remove notes.txt")).to_be_visible()
    expect(send_button).to_be_enabled()
    send_button.click()
    expect(page.locator("#attachments .attachment-preview")).to_have_count(0)
    expect(input_box).to_have_value("")
    assert sent()[-1] == {
        "type": "message", "text": "@all unsent draft", "sender": "user",
        "channel": "general", "attachments": [attachment],
    }, sent()
    stored = page.evaluate("JSON.parse(localStorage.getItem('aichat-channel-mentions'))")
    assert stored is None
    input_box.fill("@c2 @c10 @all check @c2 and `@c10`")
    input_box.press("Enter")
    expect(input_box).to_have_value("@c2 @c10 ")
    expect(page.locator("#mention-all-toggle")).to_have_attribute("aria-pressed", "mixed")
    before_followup = len(sent())
    input_box.press("Enter")
    input_box.press_sequentially("follow up")
    send_button.click()
    expect(input_box).to_have_value("@c2 @c10 ")
    assert [frame["text"] for frame in sent()[before_followup:]] == ["@c2 @c10 follow up"]
    input_box.fill("@c10 last one")
    input_box.press("Enter")
    expect(input_box).to_have_value("@c10 ")
    page.evaluate("window._onChannelSwitchMentions()")
    expect(input_box).to_have_value("")
    slash_menu = page.locator("#slash-menu")
    input_box.fill("/")
    expect(slash_menu.locator(".slash-cmd")).to_have_text(["/ping", "/status", "/summary", "/continue", "/clear"])
    for removed in ("/hat", "/art", "/roast", "/poetry", "/poetry h"):
        input_box.fill(removed)
        expect(slash_menu).to_be_hidden()

    for command in ("/ping", "/status", "/summary", "/summarise"):
        for suffix in ("", " \t "):
            before = len(sent())
            input_box.fill(command + suffix)
            input_box.press("Enter")
            expect(input_box).to_have_value("")
            assert [frame["text"] for frame in sent()[before:]] == [command], sent()
        input_box.fill(command + " @c10")
        input_box.press("Tab")
        expect(input_box).to_have_value(command + " @c10 ")
        input_box.press("Enter")
        assert sent()[-1]["text"] == command + " @c10", sent()

    before_menu = len(sent())
    input_box.fill("/sta")
    slash_menu.get_by_text("/status", exact=True).click()
    expect(input_box).to_have_value("/status")
    assert len(sent()) == before_menu
    input_box.fill("/pin")
    input_box.press("Enter")
    expect(input_box).to_have_value("")
    assert [frame["text"] for frame in sent()[before_menu:]] == ["/ping"], sent()

    for text in ("/ping @c2", "/summary please @all"):
        input_box.fill(text)
        input_box.press("End")
        input_box.press("Space")
        input_box.press("Enter")
        assert sent()[-1]["text"] == text, sent()
    for command in ("/continue", "/clear"):
        input_box.fill(command)
        input_box.press("Enter")
        assert sent()[-1]["text"] == command, sent()
    input_box.fill("/artchallenge Night sky")
    input_box.press("Enter")
    expect(input_box).to_have_value("/artchallenge Night sky")
    expect(page.locator("#send")).to_be_disabled()

    input_box.fill("/status @all")
    input_box.press("Tab")
    expect(input_box).to_have_value("/status @all ")
    input_box.press("Enter")
    expect(input_box).to_have_value("")
    assert sent()[-1]["text"] == "/status @all", sent()

    send(sockets[-1], "message", data=message(12, "/status @all", sender_kind="human"))
    send(sockets[-1], "message", data=message(
        13, "c2 · Idle for <1 min\nc10 · Working · details pending", "system",
        sender="system", reply_to=12, metadata={"agent_status": True},
    ))
    card = page.locator("#message-13 .status-snapshot")
    expect(card.get_by_text("aiChat")).to_be_visible()
    expect(card.get_by_role("button", name="/status @all")).to_be_visible()
    expect(card.locator(".msg-text")).to_have_css("white-space", "pre-line")
    assert card.locator(".msg-text").text_content().splitlines() == [
        "c2 · Idle for <1 min", "c10 · Working · details pending",
    ]
    with page.expect_response(re.compile(r"/composer/index\.js\?v=22$")) as entry, \
            page.expect_response(re.compile(r"/composer/menus\.js\?v=9$")) as menus:
        page.reload()
    assert entry.value.ok and menus.value.ok
    expect(page.locator("#message-10 .msg-text")).to_have_text("agent message")
    before_reload_send = len(sent())
    input_box.fill("/summary")
    input_box.press("Enter")
    expect(input_box).to_have_value("")
    assert [frame["text"] for frame in sent()[before_reload_send:]] == ["/summary"], sent()
    assert not errors, errors
    print("PASS: retired slash suggestions are gone, operational commands and mention toggles still work")
    print("PASS: pasted file upload, authenticated multipart request, attachment payload, and draft-only mentions")
    print("PASS: bare and explicit commands, keyboard and pointer menu selection, status snapshot, and reload")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--browser", type=Path)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    args = parser.parse_args()
    marked = (args.root / "tests/fixtures/marked-12.0.2.min.js").read_bytes()
    server = FixtureServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(args.root)))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with TemporaryDirectory(prefix="job121-browser-", dir=args.scratch) as profile, sync_playwright() as playwright:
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
