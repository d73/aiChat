"""Verify read-only Job inspection using synthetic HTTP and WebSocket traffic."""
import os
import re
from functools import partial

from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
from side_panels import QuietHandler, mock_chat_routes
from chat_composer import FixtureServer


def check(page, url, sidebar):
    print("Sidebar" if sidebar else "Jobs board", page.viewport_size, flush=True)
    errors, frames, writes, pending = [], [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("window.__SESSION_TOKEN__='fixture-token'")
    mock_chat_routes(page, lambda socket: socket.on_message(lambda frame: frames.append(frame)))
    job = dict(id=41, uid="job-41", title="Review", channel="general", status="open")
    snapshot = dict(
        summary=dict(id=41, title="Review", channel="general", status="core.active"),
        assignment=dict(assignee="Morgan", assigned_by="Riley", state="accepted"),
        wait=dict(kind="job", job_id=121, title="Build installer", status="core.todo"),
        actions=["Change wait"], history=[dict(label="Accepted assignment", actor="Morgan",
                                               time=1700000000)], next_cursor="older+page",
    )

    def api(route):
        path = urlsplit(route.request.url).path
        if path.endswith("/inspect"):
            pending.append(route)
        elif path.endswith("/messages"):
            route.fulfill(json=[dict(id=i, sender="worker", text=f"Thread line {i}")
                                for i in range(1, 51)])
        elif path.endswith("/upload"):
            route.fulfill(json=dict(name="draft.txt", url="/uploads/draft.txt", kind="file", size=6))
        else:
            route.fallback()

    page.route("**/api/**", api)
    page.goto(url)
    page.evaluate("""async ([job, sidebar]) => {
        await jobDetailReady;
        await jobsBoardReady;
        Hub.emit('settings', {data: {username:'Reviewer', channels:['general'],
            ui_prefs:{sidebar_mode:sidebar ? 'sidebar' : 'tabs'}}});
        Hub.emit('jobs', {data:[job]});
    }""", [job, sidebar])
    if sidebar:
        page.locator('#channel-sidebar [data-job-id="41"]').click()
    else:

        # Both entry points route to the shared main conversation.
        page.locator("#jobs-toggle").click()
        page.locator("#jobs-list").get_by_role("button", name="Job #41: Review", exact=True).click()
    panel = page.locator("#main-job-view")
    thread = panel.locator("#jobs-conv-messages")
    expect(thread.locator(".job-msg-text")).to_have_count(50)
    draft = page.locator("#input")
    draft.fill("Unsent note")
    page.evaluate("() => uploadJobImage(new File(['sample'], 'draft.txt'))")
    files = page.locator("#job-attachments")
    expect(files).to_contain_text("draft.txt")
    top = thread.evaluate("el => { el.scrollTop = 120; return el.scrollTop }")
    assert top > 0
    frames.clear()
    page.on("request", lambda req: writes.append(req.url) if req.method != "GET" else None)

    def button(name):
        return panel.get_by_role("button", name=re.compile(name, re.I))

    def request(name, cursor=None):
        with page.expect_request("**/api/jobs/41/inspect*"):
            button(name).press("Enter")
        expect(thread).to_be_hidden()
        assert len(pending) == 1
        route = pending.pop()
        assert parse_qs(urlsplit(route.request.url).query) == ({"cursor": [cursor]} if cursor else {})
        return route

    def restored():
        expect(button("Inspect")).to_be_focused()
        expect(draft).to_have_value("Unsent note")
        expect(files).to_contain_text("draft.txt")
        assert abs(thread.evaluate("el => el.scrollTop") - top) < 2

    inspector = panel.locator("#job-inspector")
    expect(panel.locator("#job-inspect")).to_be_visible()
    first = request("Inspect")
    expect(inspector).to_contain_text(re.compile("loading", re.I))
    first.fulfill(json=snapshot)
    for value in ("Active", "To Do", "Morgan", "Riley", "Build installer", "Change wait", "Accepted assignment"):
        expect(inspector.get_by_text(value, exact=False).first).to_be_visible()
    expect(button("Change wait")).to_have_count(0)
    page.evaluate("""Hub.emit('job', {action: 'message', data: {job_id: 41,
        message: {id: 51, sender: 'worker', text: 'New while inspecting'}}})""")
    assert page.evaluate("jobUnread[41]") == 1
    assert inspector.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    request("older", "older+page").fulfill(json=dict(snapshot, next_cursor=None, history=[
        dict(label="Created job", actor="Riley", time=None)]))
    expect(inspector).to_contain_text(re.compile("Accepted assignment.*Created job", re.S))
    request("refresh").fulfill(json=dict(snapshot, wait={"kind": "unavailable"},
                                         history=[], next_cursor=None))
    expect(inspector).to_contain_text("Details unavailable")
    expect(inspector).to_contain_text("No recorded events")
    expect(inspector).not_to_contain_text("Build installer")
    page.keyboard.press("Escape")
    restored()
    expect(thread.get_by_text("New while inspecting")).to_have_count(1)
    assert page.evaluate("jobUnread[41]") == 0
    request("Inspect").fulfill(status=500, json={})
    request("retry").fulfill(json=snapshot)
    expect(inspector).to_contain_text("Build installer")
    request("older", "older+page").fulfill(status=409, json={})
    expect(inspector).to_contain_text("History changed")
    expect(inspector).not_to_contain_text("Build installer")
    request("refresh").fulfill(json=snapshot)
    expect(inspector).to_contain_text("Build installer")
    request("refresh").fulfill(status=404, json={})
    expect(inspector).to_contain_text("Details unavailable")
    expect(inspector).not_to_contain_text("Build installer")
    button("back to thread").click()
    restored()
    delayed = request("Inspect")
    page.keyboard.press("Escape")
    restored()
    delayed.fulfill(json=snapshot)
    page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    expect(inspector).to_be_hidden()
    restored()
    assert not writes and not frames and not errors, (writes, frames, errors)


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    with FixtureServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root))) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"))
                for width, sidebar in ((1200, True), (650, True), (1200, False), (650, False)):
                    page = browser.new_page(viewport={"width": width, "height": 740})
                    page.set_default_timeout(5000)
                    check(page, f"http://127.0.0.1:{server.server_port}/static/index.html", sidebar)
                    page.close()
                browser.close()
        finally:
            server.shutdown()
    print("PASS: Job inspector")
