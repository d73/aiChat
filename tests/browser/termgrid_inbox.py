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
        <!doctype html><html data-theme="night"><meta charset="utf-8"><link rel="stylesheet" href="/static/style.css"><body>{body}</template>
        <script type="module">
        import {{createWebWorkspaces}} from '/static/web-workspaces.js';
        const space = {{name:'aiChat', type:'web', id:1, url:'{CHAT}/static/index.html'}};
        window.select = createWebWorkspaces(document.querySelector('.grid'));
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
    expect(frame.locator("#main-job-view")).to_be_visible()
    expect(panel.locator("article")).to_have_count(2)
    panel.get_by_text("YES", exact=True).click()
    expect(panel.locator("article")).to_have_count(1)
    page.set_viewport_size({"width": 390, "height": 720})
    if screenshots:
        page.screenshot(path=screenshots / "inbox-narrow.png")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
    panel.get_by_text("Accept", exact=True).click()
    expect(panel.get_by_text("No unanswered mentions.")).to_be_visible()
    assert posts == [("/api/messages/9/resolve_decision", {"choice": "YES"}),
                     ("/api/jobs/42/messages/0/resolve", {"resolution": "accepted"})], posts
    page.evaluate("window.select({type:'terminal'}, [window.chat])")
    expect(button).to_be_hidden()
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
