"""Exercise every production Markdown caller with an isolated headless browser."""
import argparse
import json
import re
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from chat_timeline import message
from side_panels import QuietHandler


RAW = '<script>fixture</script> <b onclick="fixture">literal</b>'
LINKS = "[blocked](javascript:fixture) [open](https://example.test/docs?x=1&y=2) [local](/docs) [jump](#anchor)"
CHAT = (
    "**Build ready** @c1 #general [Guide](https://example.test/docs)\n"
    "Open C:\\Work\\notes.txt or use \x60#literal @c1\x60.\n\n"
    "\x60\x60\x60text\nC:\\Work\\notes.txt & <label>\n\x60\x60\x60"
)
FORMATTED = "**Proof** _ready_ [Guide](https://example.test/docs)"
BRIEF = "**Job brief**\n\n" + FORMATTED
THREAD_MESSAGES = [
    {"text": "- First item\n- Second item", "recipient_identity": "assigned-id"},
    {"text": "First paragraph\n\nSecond paragraph", "recipient_identity": "worker-id"},
    {"text": "@C1 Already addressed", "recipient": "c1"},
    {"text": "@c10 Different handle", "recipient": "c1"},
    {"text": "Unknown identity", "recipient_identity": "unknown"},
    {"text": "Invalid handle", "recipient": "<bad>"},
    {"text": "", "assignee": "c1"},
    {"text": FORMATTED, "type": "suggestion"},
]


class FixtureServer(ThreadingHTTPServer):
    request_queue_size = 64


def check_callers(page, url, screenshot_dir, label, baseline_marked=None):
    errors, sockets, external, local, opened = [], [], [], [], []
    origin = url.split("/static/")[0]
    job = {
        "id": 7, "uid": "render-fixture", "title": "Review Markdown", "body": BRIEF,
        "channel": "general", "status": "done",
        "assignment": {"assignee_identity_id": "assigned-id", "assignee_name": "c1"},
    }
    thread = [
        {"id": n, "sender": "fixture", "type": "chat", "time": "12:00", **fields}
        for n, fields in enumerate(THREAD_MESSAGES, 1)
    ]
    agents = {"c1": {"label": "Worker", "color": "#acb1ef", "identity_id": "worker-id"}}

    def send(socket, kind, **data):
        socket.send(json.dumps({"type": kind, **data}))

    def connect(socket):
        sockets.append(socket)
        send(socket, "agents", data=agents)
        send(socket, "jobs", data=[job])
        send(socket, "history", messages=[
            message(10, CHAT),
            message(11, "Proposal", "job_proposal", metadata={"title": job["title"], "body": FORMATTED}),
            message(12, FORMATTED, "system", sender="system", channel="system"),
        ])
        send(socket, "history_complete", has_more={})

    def route_request(route):
        if baseline_marked and route.request.url == "https://cdn.jsdelivr.net/npm/marked/marked.min.js":
            route.fulfill(path=baseline_marked, content_type="application/javascript")
        else:
            external.append(route.request.url)
            route.abort()

    def open_path(route):
        opened.append(route.request.post_data_json["path"])
        route.fulfill(json={"ok": True})

    def screenshot(name, node):
        if screenshot_dir:
            node.screenshot(path=screenshot_dir / f"{label}-{name}.png", animations="disabled")

    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda request: local.append(request.url) if request.url.startswith(origin + "/") else None)
    page.route(re.compile(r"^https?://(?!" + re.escape(origin.split("://")[1] + "/") + r")"), route_request)
    page.route("**/api/**", lambda route: route.fulfill(json=[]))
    page.route("**/api/open-path", open_path)
    page.route("**/api/jobs/7/messages", lambda route: route.fulfill(json=thread))
    page.route_web_socket(re.compile(r"/ws\?"), connect)
    page.goto(url)
    chat = page.locator("#message-10")
    try:
        expect(chat.locator("strong")).to_have_text("Build ready")
    except AssertionError as error:
        raise AssertionError(f"Timeline did not render. Page errors: {errors}; external requests: {external}") from error
    expect(chat.locator(".mention")).to_have_text("@c1")
    expect(chat.locator(".msg-hashtag")).to_have_text("#general")
    expect(chat.get_by_role("link", name="Guide")).to_have_attribute("rel", "noopener noreferrer")
    expect(chat.locator("code").first).to_have_text("#literal @c1")
    expect(chat.locator("pre code")).to_have_text(r"C:\Work\notes.txt & <label>")
    expect(chat.locator(".code-copy-btn")).to_have_count(1)
    screenshot("timeline", chat.locator(".chat-bubble"))
    chat.locator(".file-link").click()
    assert opened == [r"C:\Work\notes.txt"], opened

    proposal = page.locator("#message-11 .proposal-card")
    expect(proposal.locator(".proposal-body strong")).to_have_text("Proof")
    system = page.locator("#message-12 .msg-text")
    expect(system.locator("strong")).to_have_text("Proof")
    screenshot("proposal", proposal)
    if screenshot_dir:
        page.evaluate("switchChannel('system')")
        screenshot("system", page.locator("#message-12"))
        page.evaluate("switchChannel('general')")
    page.evaluate("openJobFromBreadcrumb(7)")
    detail = page.locator("#jobs-conversation-view")
    expect(detail.locator(".job-brief-text strong").first).to_have_text("Job brief")
    rows = detail.locator(".job-msg")
    expect(rows).to_have_count(len(thread))
    expect(rows.nth(0).locator("ul li")).to_have_text(["First item", "Second item"])
    if baseline_marked:
        expect(rows.nth(0).locator(".mention")).to_have_text("@c1")
        expect(rows.nth(1).locator("p")).to_have_text(["@c1 First paragraph", "Second paragraph"])
        expect(rows.nth(2).locator(".mention")).to_have_text("@C1")
        expect(rows.nth(3).locator(".mention")).to_have_text(["@c1", "@c10"])
        expect(rows.nth(6).locator(".job-msg-text")).to_have_text("@c1")
    else:
        expect(rows.nth(0).locator(".message-header-recipients")).to_have_text("c1")
        expect(rows.nth(1).locator("p")).to_have_text(["First paragraph", "Second paragraph"])
        expect(rows.nth(2).locator(".message-header-recipients")).to_have_text("C1")
        expect(rows.nth(3).locator(".message-header-recipients")).to_have_text("c10, c1")
        expect(rows.nth(6).locator(".message-header-recipients")).to_have_text("c1")
        expect(rows.nth(6).locator(".job-msg-text")).to_have_count(0)
    expect(rows.nth(4).locator(".mention, .message-header-recipients")).to_have_count(0)
    expect(rows.nth(5).locator(".mention, .message-header-recipients")).to_have_count(0)
    expect(rows.nth(7).locator(".job-msg-text strong")).to_have_text("Proof")
    screenshot("job", detail)

    send(sockets[0], "agents", data={"c1": {**agents["c1"], "color": "#d7b7f2"}})
    expect(chat.locator(".mention")).to_have_css("color", "rgb(215, 183, 242)")
    expect(chat.locator(".msg-hashtag")).to_have_text("#general")
    expect(chat.locator(".code-copy-btn")).to_have_count(1)
    entities = '&copy; &nbsp;&mdash; &#169; `&copy;` [label](/docs "&copy;")'
    send(sockets[0], "message", data=message(14, entities))
    entity_row = page.locator("#message-14 .msg-text")
    expect(entity_row.locator("code")).to_have_text("&copy;")
    assert (entity_row.text_content() or "").startswith("\u00a9 \u00a0\u2014 \u00a9 ")
    expect(entity_row.get_by_role("link", name="label")).to_have_attribute("data-hint", "\u00a9")
    screenshot("entities", page.locator("#message-14 .chat-bubble"))

    for msg_id, separator, scope in [(15, "\n\n", "li > p"), (16, "\n", "li")]:
        tasks = separator.join(["- [x] Done", "- [ ] Pending"])
        send(sockets[0], "message", data=message(msg_id, tasks))
        items = page.locator(f"#message-{msg_id} .msg-text {scope}")
        expect(items).to_have_text(["Done", "Pending"])
        expect(items.nth(0).locator(":scope > input")).to_be_checked()
        expect(items.nth(1).locator(":scope > input")).not_to_be_checked()
        for checkbox in items.locator(":scope > input").all():
            expect(checkbox).to_be_disabled()
    screenshot("loose-tasks", page.locator("#message-15 .chat-bubble"))

    if not baseline_marked:
        send(sockets[0], "message", data=message(13, RAW + "\n\n" + LINKS))
        raw = page.locator("#message-13 .msg-text")
        expect(raw).to_contain_text(RAW)
        expect(raw.locator("script, b, [onclick]")).to_have_count(0)
        expect(raw.locator("a", has_text="blocked")).not_to_have_attribute("href", re.compile("."))
        expect(raw.get_by_role("link", name="open")).to_have_attribute("href", "https://example.test/docs?x=1&y=2")
        expect(raw.get_by_role("link", name="local")).to_have_attribute("href", "/docs")
        expect(raw.get_by_role("link", name="jump")).not_to_have_attribute("target", re.compile("."))
        assert any("/static/vendor/marked-12.0.2.min.js" in request for request in local), local
        assert page.evaluate("window.renderMarkdown('**bold**') instanceof DocumentFragment")
    assert not external, external
    assert not errors, errors


def check_rendering(page):
    render = r"""({text, platform, channels}) => {
        serverPlatform = platform;
        channelList = channels;
        const el = document.createElement('div');
        el.append(renderMarkdown(text, { hashtags: true }));
        return {
            text: el.textContent,
            files: [...el.querySelectorAll('.file-link')].map(link => link.textContent),
            tags: [...el.querySelectorAll('.msg-hashtag')].map(tag => tag.textContent),
            mentions: [...el.querySelectorAll('.mention')].map(node => node.textContent),
            links: [...el.querySelectorAll('a[href]:not(.file-link)')].map(link => ({
                href: link.getAttribute('href'), text: link.textContent, target: link.target,
            })),
            code: [...el.querySelectorAll('code')].map(code => code.textContent),
            images: [...el.querySelectorAll('img')].map(img => img.alt),
            breaks: el.querySelectorAll('br').length,
        };
    }"""
    channels = ["general", ".config", "_release_", "__proto__", "123", "release."]

    def output(text, platform="win32"):
        return page.evaluate(render, dict(text=text, platform=platform, channels=channels))

    markup = "See #.CONFIG. #_release_ #__proto__ #release.. #123 #.config-extra"
    assert output(markup)["tags"] == ["#.CONFIG", "#_release_", "#__proto__", "#release."]
    for path in [
        r"c:\temp\ai-usage-data\{AI-provider}.json",
        r"\\server\new\tests", r"\\server\my docs\new\tests", r"\\server\R&D\new\tests",
        r"C:\Users\DL\R&D\new\tests", r"C:\Users\DL\my projects (old)\new\tests",
        "C:\\Users\\Zo\u00eb\\new\\tests",
    ]:
        actual = output("see " + path + " now")
        assert actual["text"] == "see " + path + " now", actual
        assert not actual["files"], actual
    quoted = output(r'open C:\work\one.txt, then "C:\work\two.txt"')
    assert quoted["files"] == [
        r"C:\work\one.txt", r"C:\work\two.txt",
    ], quoted
    assert output(r"C:\R&D\x then see \n next")["breaks"] == 1
    assert output("then /home/u/My Docs/file.txt and /tmp/other", "linux")["files"] == [
        "/home/u/My Docs/file.txt", "/tmp/other",
    ]
    assert not output("/tmp/R&D/x now", "linux")["files"]

    code = r"@c1 #general https://example.test C:\work\file.txt /tmp/file.txt"
    for wrapped in ["\x60" + code + "\x60", "\x60\x60\x60\n" + code + "\n\x60\x60\x60", "~~~\n" + code + "\n~~~", "    " + code]:
        actual = output(wrapped)
        assert actual["code"][0].rstrip("\n") == code, actual
        assert not any(actual[key] for key in ("files", "links", "mentions", "tags")), actual

    alt = "inspect C:/work/file.txt #general @c1 https://example.test"
    actual = output(f"![{alt}](/local.png)")
    assert actual["images"] == [alt] and not actual["tags"] and not actual["mentions"], actual
    for href in ["javascript:fixture", "data:text/plain,fixture", "vbscript:fixture"]:
        assert not output(f"[label]({href})")["links"]
    for href in ["https://example.test/a", "HTTP://example.test", "//example.test", "/docs", "#top",
                 "mailto:person@example.test", "tel:+15551234567"]:
        actual = output(f"[link]({href}) person@example.test")
        assert actual["links"][0]["href"] == href and not actual["mentions"], actual
    code_and_text = output(r"\x60literal\x60 then @c1 #general https://example.test C:\work\a".replace(r"\x60", chr(96)))
    assert code_and_text["tags"] == ["#general"] and code_and_text["mentions"] == ["@c1"], code_and_text
    assert code_and_text["files"] == [r"C:\work\a"], code_and_text
    assert code_and_text["links"][0]["target"] == "_blank", code_and_text
    assert output("\0P0\0 \0C0\0")["text"] == "P0 C0"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--browser", type=Path, required=True)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--baseline", action="store_true")
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    server = FixtureServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(args.root)))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=args.browser)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                marked = args.root / "tests/fixtures/marked-12.0.2.min.js" if args.baseline else None
                url = f"http://127.0.0.1:{server.server_port}/static/index.html"
                check_callers(page, url, args.screenshots, "before" if args.baseline else "after", marked)
                if not args.baseline:
                    check_rendering(page)
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
    print("PASS: production Markdown callers, history, and mention refresh"
          if args.baseline else "PASS: production Markdown callers, history, offline assets, and safe DOM output")


if __name__ == "__main__":
    main()
