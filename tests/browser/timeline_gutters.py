"""Measure the timeline gutters and controls through the real desktop and narrow layouts."""

import argparse
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from chat_timeline import message, send
from side_panels import QuietHandler, mock_chat_routes


class TimelineLayoutServer(ThreadingHTTPServer):
    request_queue_size = 64


def verify(page, url, width, screenshots, before):
    errors, sockets = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/sounds/**", lambda route: route.fulfill(status=204))

    def connect(socket):
        sockets.append(socket)
        socket.on_message(lambda _: None)

    if width == 1440:
        page.add_init_script("localStorage.setItem('dchatroom-channel-sidebar-mode', 'sidebar')")
    mock_chat_routes(page, connect)
    page.route("**/api/sessions/active?*", lambda route: route.fulfill(
        body="null", content_type="application/json",
    ))
    page.route("**/api/sessions/active-all", lambda route: route.fulfill(json=[]))
    page.goto(url)
    page.wait_for_function("window.ws?.readyState === WebSocket.OPEN")
    socket = sockets[0]
    send(socket, "settings", data={"channels": ["general", "system"], "username": "Derek"})
    agent = {"sender": "agy", "sender_kind": "agent"}
    operator = {"sender": "Derek", "sender_kind": "human"}
    long_text = ("This timeline message should wrap to the available width, with an even gutter "
                 "between the content and each side of the main pane. ") * 3
    send(socket, "history", messages=[
        message(1, long_text, **agent),
        message(2, long_text, **operator),
        message(3, "Short agent message.", **agent),
        message(4, "Short reply.", **operator),
    ])
    send(socket, "history_complete", has_more={})

    timeline = page.locator("#timeline")
    expect(page.locator("#message-2.self")).to_be_visible()
    expect(page.locator("#message-4.self")).to_be_visible()
    if width == 1440:
        page.get_by_role("button", name="Jobs", exact=True).click()
        expect(page.locator("#jobs-panel")).to_have_css("width", "340px")
        expect(page.locator("#channel-sidebar")).to_be_visible()
        page.wait_for_function("""() => Math.abs(document.querySelector('#timeline').getBoundingClientRect().right
            - document.querySelector('#jobs-panel').getBoundingClientRect().left) < 1""")
    page.evaluate("document.fonts.ready.then(() => true)")
    timeline.evaluate("pane => pane.scrollTo({top: 0, behavior: 'instant'})")

    for msg_id in (1, 2):
        gutters = page.locator(f"#message-{msg_id}").evaluate("""row => {
            const pane = row.closest('#timeline');
            const left = pane.getBoundingClientRect().left + pane.clientLeft;
            const right = left + pane.clientWidth;
            const bubble = row.querySelector('.chat-bubble').getBoundingClientRect();
            const avatar = row.querySelector('.avatar-wrap')?.getBoundingClientRect() ?? bubble;
            return [Math.min(avatar.left, bubble.left) - left, right - Math.max(avatar.right, bubble.right)];
        }""")
        print(f"{width}px message {msg_id}: left {gutters[0]:.1f}px, right {gutters[1]:.1f}px", flush=True)
        if not before:
            assert all(abs(gutter - 14) <= 1 for gutter in gutters), (width, msg_id, gutters)
            assert abs(gutters[0] - gutters[1]) <= 1, (width, msg_id, gutters)

    for long_id, short_id in ((1, 3), (2, 4)):
        long = page.locator(f"#message-{long_id} .chat-bubble")
        short = page.locator(f"#message-{short_id} .chat-bubble")
        expect(short).to_have_css("min-width", "200px")
        assert 200 <= short.bounding_box()["width"] < long.bounding_box()["width"] * 0.65

    if screenshots:
        state = "before" if before else "after"
        page.mouse.move(0, 0)
        page.screenshot(path=screenshots / f"timeline-{width}-{state}.png", animations="disabled")

    for msg_id in (1, 2):
        side = "left" if msg_id == 1 else "right"
        send(socket, "todo_update", data={"id": msg_id, "status": "todo"})
        row = page.locator(f"#message-{msg_id}.msg-todo-todo")
        strip = row.locator(".todo-strip")
        expect(strip).to_have_css("width", "3px")
        assert strip.bounding_box()["height"] > 0
        nearest_content = row.locator(".avatar-wrap" if msg_id == 1 else ".chat-bubble")
        if not before:
            strip_box = strip.bounding_box()
            content_box = nearest_content.bounding_box()
            if side == "left":
                assert strip_box["x"] + strip_box["width"] <= content_box["x"]
            else:
                assert strip_box["x"] >= content_box["x"] + content_box["width"]

    for msg_id in (1, 2):
        bubble = page.locator(f"#message-{msg_id} .chat-bubble")
        bubble.hover()
        actions = bubble.locator(".bubble-actions")
        expect(actions).to_have_css("opacity", "1")
        assert actions.evaluate("""toolbar => {
            const pane = toolbar.closest('#timeline');
            const bounds = pane.getBoundingClientRect();
            const {left, right, top, bottom} = toolbar.getBoundingClientRect();
            return left >= bounds.left && right <= bounds.left + pane.clientWidth
                && top >= bounds.top && bottom <= bounds.bottom
                && [...toolbar.querySelectorAll('button')].every(button => {
                    const box = button.getBoundingClientRect();
                    return button.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
                });
        }"""), (width, msg_id)

    for msg_id in range(5, 40):
        send(socket, "message", data=message(msg_id, f"Timeline filler {msg_id}", **agent))
    expect(page.locator("#message-39")).to_be_attached()
    timeline.evaluate("pane => pane.scrollTo({top: 0, behavior: 'instant'})")
    anchor = page.get_by_role("button", name="Jump to latest")
    expect(anchor).to_be_visible()
    assert anchor.evaluate("""button => {
        const bounds = button.getBoundingClientRect();
        const pane = document.querySelector('#timeline').getBoundingClientRect();
        return bounds.left >= pane.left && bounds.right <= pane.right
            && bounds.top >= pane.top && bounds.bottom <= pane.bottom
            && button.contains(document.elementFromPoint(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2));
    }"""), width
    anchor.click()
    expect(anchor).to_be_hidden()
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--browser", type=Path)
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--before", action="store_true", help="capture and measure the baseline gutters")
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parents[2]
    server = TimelineLayoutServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=args.browser)
            for width in (1440, 600):
                page = browser.new_page(viewport={"width": width, "height": 840}, reduced_motion="reduce")
                verify(page, f"http://127.0.0.1:{server.server_port}/static/index.html", width,
                       args.screenshots, args.before)
                page.close()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
    print("PASS: timeline gutters, compact bubbles, action hit targets, and jump button at both widths")


if __name__ == "__main__":
    main()
