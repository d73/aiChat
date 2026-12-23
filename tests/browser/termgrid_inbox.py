"""Run both apps' static modules on separate test origins with no live writes."""

import argparse
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from side_panels import mock_chat_routes

CHAT = "http://127.0.0.1:18338"
HOST = "http://127.0.0.1:18791"
ROOT = Path(__file__).resolve().parents[2]


def check(page, termgrid, screenshots):
    errors, posts = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    def connected(socket):
        def receive(data):
            if json.loads(data).get("type") == "load_earlier":
                socket.send(json.dumps({"type": "history_earlier", "channel": "general", "has_more": False,
                                        "messages": [dict(id=9, sender="worker", channel="general", type="decision",
                                                          text="@Derek Approve the new sidebar layout? Keep teams and groups in reporting order.",
                                                          time="18:50", metadata={"choices": ["YES", "NO"]})]}))
        socket.on_message(receive)

    mock_chat_routes(page, connected)
    page.add_init_script("window.__SESSION_TOKEN__ = 'browser-test-token'")
    page.route(CHAT + "/static/**", lambda r: r.fulfill(path=ROOT / urlsplit(r.request.url).path[1:]))
    page.route(HOST + "/static/**", lambda r: r.fulfill(path=termgrid / urlsplit(r.request.url).path[1:]))
    markup = (termgrid / "static/index.html").read_text(encoding="utf-8")
    body = markup.split("<body>")[1].split("</template>")[0]
    page.route(HOST + "/", lambda r: r.fulfill(content_type="text/html", body=f"""
        <!doctype html><html data-theme="night"><meta charset="utf-8"><link rel="stylesheet" href="/static/style.css"><link rel="stylesheet" href="/static/team-setup.css"><body>{body}</template>
        <script type="module">
        import {{createWebWorkspaces}} from '/static/web-workspaces.js';
        const space = {{name:'aiChat', type:'web', id:1, url:'{CHAT}/static/index.html'}};
        window.select = createWebWorkspaces(document.querySelector('.grid'), () => {{}});
        window.chat = space;
        window.select(space,[space]);
        </script>"""))
    rows = [
        dict(job=None, id=9, channel="general", sender="worker", timestamp=1797562200,
             summary="@Derek Approve the new sidebar layout? Keep teams and groups in reporting order.",
             choices=["YES", "NO"]),
        dict(job=42, id=0, channel="general", sender="worker", timestamp=1797562500,
             summary="@Derek Keep drafts separate for each Job?",
             choices=["Dismiss", "Accept"]),
    ]

    def api(route):
        if route.request.method == "POST":
            posts.append((urlsplit(route.request.url).path, route.request.post_data_json))
            rows.pop(0)
            route.fulfill(json={"ok": True})
        else:
            route.fulfill(json=rows if route.request.url.endswith("/inbox") else [])

    page.route(CHAT + "/api/inbox", api)
    page.route(CHAT + "/api/**/resolve*", api)
    page.goto(HOST)
    expect(page.locator(".workspace-inbox")).to_have_count(0)
    button = page.frame_locator("iframe").get_by_role("button", name="Inbox, 2 unanswered")
    expect(button).to_be_visible()
    frame = page.frames[1]
    frame.evaluate("""() => {
      Hub.emit('jobs', {data:[{id:42,title:'Review',status:'open',channel:'general',messages:[]}]});
      handleServerEvent({type:'history',messages:[{id:10,channel:'general',sender:'worker',
        text:'The layout is ready for review.',type:'chat',time:'18:51'}]});
      handleServerEvent({type:'history_complete',has_more:{general:true}});
    }""")
    button.click()
    panel = frame.locator("#inbox-panel")
    expect(panel.locator(".decision-choice")).to_have_text(["NO", "YES", "Dismiss", "Accept"])
    panel.locator(".inbox-body").first.click()
    expect(frame.locator("#message-9")).to_have_class(re.compile("highlight"))
    expect(panel.locator("article")).to_have_count(2)
    if screenshots:
        screenshots.mkdir(exist_ok=True, parents=True)
        page.screenshot(path=screenshots / "inbox.png")
    panel.locator(".inbox-body").last.click()
    expect(frame.locator("#main-job-view")).to_have_js_property("hidden", False)
    expect(panel.locator("article")).to_have_count(2)
    expect(panel.locator(".inbox-body").last).to_be_focused()
    panel.locator(".inbox-body").first.click()
    expect(panel.locator(".inbox-body").first).to_be_focused()
    panel.get_by_text("YES", exact=True).click()
    expect(panel.locator("article")).to_have_count(1)
    panel.locator(".inbox-body").click()
    page.keyboard.press("Backspace")
    expect(panel.get_by_text("No pending choices.")).to_be_visible()
    assert posts == [("/api/messages/9/resolve_decision", {"choice": "YES"}),
                     ("/api/inbox", [[42, 0, 1797562500]])], posts
    rows.append(dict(job=42, id=1, channel="general", sender="worker", timestamp=1797562550,
                     summary="Another suggestion", choices=["Dismiss", "Accept"]))
    frame.evaluate("Hub.emit('settings', {data:{}})")
    panel.get_by_text("Accept", exact=True).click()
    expect(panel.locator("article")).to_have_count(0)
    assert posts.pop() == ("/api/jobs/42/messages/1/resolve", {"resolution": "accepted"})
    page.set_viewport_size({"width": 960, "height": 720})
    if screenshots:
        page.screenshot(path=screenshots / "inbox-narrow.png")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
    # Backspace hides only the selected entry. No decision request is sent.
    rows.extend([
        dict(job=None, id=10, channel="general", sender="worker", timestamp=1797562600,
             summary="First decision", choices=["YES", "NO"]),
        dict(job=None, id=11, channel="general", sender="worker", timestamp=1797562700,
             summary="Second decision", choices=["YES", "NO"]),
        dict(job=None, id=12, channel="general", sender="worker", timestamp=1797562800,
             summary="Plain mention", choices=[]),
    ])
    frame.evaluate("Hub.emit('settings', {data:{}})")
    expect(panel.locator("article")).to_have_count(2)
    # The padded edge belongs to the card, even outside its text button.
    first = panel.locator("article").first
    first.click(position={"x": 8, "y": 8})
    expect(first).to_have_attribute("aria-current", "true")
    panel.locator(".decision-choices").last.click(position={"x": 3, "y": 5})
    expect(panel.locator("article").last).to_have_attribute("aria-current", "true")
    first.click(position={"x": 8, "y": 8})
    rows[0]["summary"] = "Updated while selected"
    frame.evaluate("Hub.emit('settings', {data:{}})")
    expect(first).to_contain_text("Updated while selected")
    expect(first.locator(".inbox-body")).to_be_focused()
    expect(panel).to_have_js_property("inert", False)
    page.keyboard.press("Backspace")
    expect(frame.locator("#inbox-badge")).to_have_text("1")
    assert posts[2:] == [('/api/inbox', [[None, 10, 1797562600]])]
    page.set_viewport_size({"width": 1280, "height": 800})
    page.reload()
    toggle = page.frame_locator("iframe").locator("#inbox-toggle")
    expect(toggle).to_have_attribute("aria-label", "Inbox, 1 unanswered")
    toggle.click()
    frame = page.frames[1]
    panel = frame.locator("#inbox-panel")
    expect(panel.locator(".inbox-body")).to_contain_text("Second decision")
    panel.locator(".inbox-body").click()
    expect(panel).to_have_js_property("inert", False)
    expect(toggle).to_have_attribute("aria-label", "Inbox, 1 unanswered")
    toggle.click()
    panel.locator(".inbox-body").click()
    composer = frame.locator("#input")
    composer.fill("draft")
    composer.press("Backspace")
    expect(composer).to_have_value("draf")
    expect(panel.locator("article")).to_have_count(1)
    # A failed answer leaves the clicked card selected for dismissal.
    page.route(CHAT + "/api/messages/11/resolve_decision", lambda r: r.fulfill(status=503, json={}), times=1)
    frame.evaluate("window.showActionError = () => {}")
    choice = panel.get_by_text("YES", exact=True)
    choice.click()
    expect(choice).to_be_enabled()
    expect(panel.locator("article")).to_have_attribute("aria-current", "true")
    page.keyboard.press("Backspace")
    expect(panel.get_by_text("No pending choices.")).to_be_visible()
    page.keyboard.press("Backspace")
    expect(panel).to_have_js_property("inert", False)
    assert posts[3:] == [('/api/inbox', [[None, 11, 1797562700]])]
    expect(panel).to_have_js_property("inert", False)
    # A choice submitted from the timeline clears the badge even without
    # receiving the corresponding WebSocket message_update.
    rows.insert(0, dict(job=None, id=13, channel="general", sender="worker", timestamp=1797562900,
                        summary="Timeline choice", choices=["YES", "NO"]))
    toggle.click()
    frame.evaluate("Hub.emit('settings', {data:{}})")
    expect(panel.locator(".inbox-body")).to_contain_text("Timeline choice")
    frame.evaluate("resolveDecision(13, 'YES')")
    expect(panel.locator("article")).to_have_count(0)
    assert posts[-1] == ("/api/messages/13/resolve_decision", {"choice": "YES"})
    page.evaluate("window.select({type:'terminal'}, [window.chat])")
    expect(toggle).to_be_hidden()
    assert not errors, errors


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("termgrid", type=Path)
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(reduced_motion="reduce")
        page.set_default_timeout(4000)
        check(page, args.termgrid, args.screenshots)
        browser.close()
        print("PASS: TermGrid Inbox navigation, choices and workspace visibility")
