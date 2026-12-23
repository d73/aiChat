"""Exercise delete selection against mocked chat and socket endpoints."""
import json
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from side_panels import mock_chat_routes

ROOT = Path(__file__).resolve().parents[2]
CHAT = "http://127.0.0.1:18338"


def check(page, width):
    frames, errors = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    mock_chat_routes(page, lambda socket: socket.on_message(lambda data: frames.append(json.loads(data))))
    page.route(CHAT + "/static/**", lambda route: route.fulfill(path=ROOT / urlsplit(route.request.url).path[1:]))
    page.add_init_script("window.__SESSION_TOKEN__ = 'browser-test-token'")
    page.goto(CHAT + "/static/index.html")
    page.evaluate("""() => {
        handleServerEvent({type:'history', messages: Array.from({length:20}, (_, i) => ({
            id:i+1, sender:'worker', channel:'general', type:'chat', text:'Message '+(i+1), time:'12:00'
        }))});
        handleServerEvent({type:'history_complete',has_more:{general:false}});
    }""")
    draft = page.locator("#input")
    draft.fill("Unsent draft")
    last = page.locator("#message-20 .chat-bubble")
    prev = page.locator("#message-19 .chat-bubble")
    last.hover()
    page.wait_for_timeout(350)

    def positions():
        return [item.bounding_box() for item in (last, prev, page.locator("#timeline"))]

    before = positions()
    last.get_by_role("button", name="Delete message", exact=True).click()
    cancel = page.locator(".delete-bar-cancel")
    expect(cancel).to_be_visible()
    page.wait_for_timeout(350)
    assert before == positions(), (before, positions())
    prev.locator(".delete-target").click()
    confirm = page.locator(".delete-bar-confirm")
    expect(confirm).to_have_text("Delete (2)")
    assert confirm.bounding_box()["x"] + confirm.bounding_box()["width"] <= width
    page.wait_for_timeout(350)
    assert before == positions(), (before, positions())
    page.keyboard.press("Escape")
    last.hover()
    expect(draft).to_have_value("Unsent draft")
    page.wait_for_timeout(300)
    assert before == positions(), (before, positions())
    page.evaluate("enterDeleteMode(20)")
    page.evaluate("""() => {
        const group = document.createElement('div');
        group.className = 'job-group';
        group.innerHTML = '<div class="job-group-summary">2 jobs were started</div>' +
            '<div class="job-group-list">' + [21,22].map(id =>
            '<div class="message job-breadcrumb" data-id="'+id+'"></div>').join('') + '</div>';
        document.querySelector('#messages').append(group);
    }""")
    group = page.locator(".job-group-summary .delete-target")
    group.press("Space")
    expect(confirm).to_have_text("Delete (3)")
    group.press("Space")
    expect(confirm).to_have_text("Delete (1)")
    page.evaluate("document.querySelector('.job-group').remove()")
    cancel.click()
    expect(draft).to_have_value("Unsent draft")
    page.evaluate("enterDeleteMode(20)")
    prev.locator(".delete-target").click()
    last.locator(".delete-target").click()
    confirm.click()
    expect(draft).to_be_visible()
    page.wait_for_timeout(100)
    assert [f for f in frames if f.get("type") == "delete"] == [{"type": "delete", "ids": [19]}], frames
    assert not errors, errors
    print("PASS", width)


def check_pack(page, name, css, expected):
    mock_chat_routes(page, lambda socket: None)
    page.route(CHAT + "/api/theme-packs", lambda route: route.fulfill(json=[]))
    page.route(CHAT + "/static/**", lambda route: route.fulfill(path=ROOT / urlsplit(route.request.url).path[1:]))
    saved = json.dumps({"active": name, "packs": [[name, css]]})
    page.add_init_script(f"localStorage.setItem('aichat-theme-packs-v1', {json.dumps(saved)})")
    page.goto(CHAT + "/static/index.html")
    page.evaluate("enterDeleteMode(1)")
    actual = page.locator("#delete-bar > div, #delete-bar button").evaluate_all(
        "nodes => nodes.map(node => getComputedStyle(node).backgroundColor)")
    colors = ["rgb(%d, %d, %d)" % tuple(bytes.fromhex(color)) for color in expected.split()]
    assert actual == colors, (name, actual, colors)
    print("PASS", name)


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        for width in (1280, 390):
            page = browser.new_page(viewport={"width": width, "height": 800}, reduced_motion="reduce")
            page.set_default_timeout(3000)
            check(page, width)
            page.close()
        for name, expected in [("Default", "262d32 353c43 ff9fa8"), ("Aurora", "183345 22445b ffacb6"),
                               ("Midnight-Lake", "17364b 21465b ffacb6"), ("Custom", "123456 345678 56789a")]:
            page = browser.new_page()
            css = (ROOT / "static/design" / (name + ".css")).read_text("utf-8") if name != "Custom" else """
                #delete-bar { background-color: #123456; }
                .delete-bar-cancel { background-color: #345678; }
                .delete-bar-confirm { background-color: #56789a; }
            """
            check_pack(page, name + ".css", css, expected)
            page.close()
        browser.close()
