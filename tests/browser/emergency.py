"""Check the real header with isolated HTTP and WebSocket fixtures."""
import json
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from side_panels import QuietHandler, mock_chat_routes


def check(page, url):
    tokens = {"room-3456": None}
    commands = []
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def emergency(route):
        if route.request.method == "POST":
            assert route.request.headers["x-session-token"] == "operator"
            body = route.request.post_data_json
            commands.append(body["action"])
            if body["action"] == "stop":
                tokens["room-3456"] = "episode"
            else:
                assert body["tokens"] == tokens
                tokens["room-3456"] = None
        route.fulfill(json={"tokens": tokens})

    page.add_init_script("window.__SESSION_TOKEN__ = 'operator'")
    mock_chat_routes(page, lambda ws: ws.send(json.dumps({"type": "settings", "data": {
        "username": "Derek", "channels": ["general"]}})))
    page.route("**/api/emergency", emergency)
    page.goto(url + "/static/index.html", wait_until="networkidle")
    pill = page.locator("#emergency-stop")
    banner = page.locator("#emergency-bar")
    expect(pill).to_be_visible()
    pill.hover()
    assert "Emergency stop all agents (Esc ×5)" in pill.evaluate("el => getComputedStyle(el, '::after').content")
    for width in (1280, 650):
        page.set_viewport_size({"width": width, "height": 760})
        page.wait_for_timeout(150)
        assert abs(pill.bounding_box()["x"] + pill.bounding_box()["width"] / 2 - width / 2) < 2
        assert pill.evaluate("el => {const r=el.getBoundingClientRect(); return document.elementFromPoint(r.x+30,r.y+15)===el}")
    pill.click()
    expect(banner).to_contain_text("TEAM STOPPED")
    page.reload(wait_until="networkidle")
    expect(banner).to_be_visible()
    page.get_by_role("button", name="Resume Team").click()
    expect(banner).to_be_hidden()
    page.locator("#show-emergency-stop").evaluate("el => el.click()")
    expect(pill).to_be_hidden()
    for _ in range(6):
        page.keyboard.down("Escape")
    page.keyboard.up("Escape")
    page.wait_for_timeout(2100)
    assert commands == ["stop", "resume"]
    for _ in range(5):
        page.keyboard.press("Escape")
    expect(banner).to_be_visible()
    assert commands == ["stop", "resume", "stop"]
    # TermGrid owns the visible controls while focus is in its aiChat frame.
    tokens["room-3456"] = None
    page.route("**/container", lambda route: route.fulfill(
        content_type="text/html", body='<iframe src="/static/index.html"></iframe>'))
    page.goto(url + "/container", wait_until="networkidle")
    frame = page.frame_locator("iframe")
    expect(frame.locator("#emergency-stop")).to_have_count(1)
    expect(frame.locator("#emergency-stop")).to_be_hidden()
    frame.locator("body").click(position={"x": 2, "y": 2})
    with page.expect_request(lambda r: r.url.endswith("/api/emergency") and r.method == "POST"):
        for _ in range(5):
            page.keyboard.press("Escape")
    expect(frame.locator("#emergency-bar")).to_be_hidden()
    assert not errors, errors


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root))) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                check(browser.new_page(), f"http://127.0.0.1:{server.server_port}")
                browser.close()
        finally:
            server.shutdown()
    print("PASS: emergency controls, repeat rejection, keyboard, resume and reload")
