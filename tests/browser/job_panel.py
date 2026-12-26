"""Check both Jobs panel modes with synthetic data and no live room."""
import os
import time
from functools import partial
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from side_panels import QuietHandler, mock_chat_routes
from chat_composer import FixtureServer


def check(page, url, initial):
    errors, frames, writes = [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("window.__SESSION_TOKEN__='fixture-token'")
    mock_chat_routes(page, lambda socket: socket.on_message(lambda frame: frames.append(frame)))
    now = int(time.time())
    jobs = [
        dict(id=i, uid=f"job-{i}", title=f"Release {i}", channel="general",
             status="archived" if i == 44 else "done", assignee="Morgan",
             workflow=dict(id="independent_review", version=1, reviewer="Riley",
                           state="approved" if i == 43 else "awaiting_review",
                           overdue=i != 42, requested_at=now - age * 60))
        for i, age in [(42, 6), (41, 42), (43, 55), (44, 70)]
    ]

    def api(route):
        path = urlsplit(route.request.url).path
        if path.endswith("/messages"):
            route.fulfill(json=[dict(id=i, sender="worker", text=f"Thread line {i}")
                                for i in range(1, 51)])
        elif path.endswith("/upload"):
            route.fulfill(json=dict(name="draft.txt", url="/uploads/draft.txt", kind="file", size=6))
        else:
            route.fallback()

    page.route("**/api/**", api)
    page.goto(url)
    page.evaluate("""async ([jobs, initial]) => {
        await jobDetailReady;
        await jobsBoardReady;
        Hub.emit('settings', {data: {username:'Reviewer', channels:['general'],
            ui_prefs:{sidebar_mode:'tabs'}}});
        Hub.emit('jobs', {data:jobs});
        jobUnread[41] = 2;
        window.renderJobsList();
        window.JobsPanel.setMode(initial);
    }""", [jobs, initial])
    page.click("#jobs-toggle")
    toggle = page.locator("#jobs-panel-switch")
    if initial == "classic":
        expect(page.locator("#jobs-panel-search")).to_be_hidden()
        toggle.click()
    page.click("#jobs-closed")
    cards = page.locator("#jobs-list .job-card")
    expect(cards).to_have_count(1)
    expect(cards.first).to_have_attribute("data-id", "44")
    page.click("#jobs-reviews")
    expect(cards).to_have_count(2)
    expect(cards.first).to_have_attribute("data-id", "41")
    expect(cards.first).to_contain_text("42 min")
    page.click("#jobs-overdue")
    expect(cards).to_have_count(1)
    expect(cards.first).to_have_attribute("data-id", "41")
    page.click("#jobs-overdue")
    search = page.locator("#jobs-panel-search")
    search.fill("#41")
    expect(cards).to_have_count(1)
    cards.first.locator(".job-open").focus()
    for _ in range(2):
        toggle.click()
        expect(cards).to_have_count(1)
        expect(cards.first.locator(".job-open")).to_be_focused()
        expect(cards.first.locator(".job-unread-dot")).to_have_text("2")
    expect(search).to_have_value("#41")
    expect(cards).to_have_count(1)
    cards.first.locator(".job-open").click()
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
    switch = page.locator("#jobs-detail-switch")
    draft.focus()
    for _ in range(2):
        switch.click()
        expect(draft).to_be_focused()
        expect(draft).to_have_value("Unsent note")
        expect(files).to_contain_text("draft.txt")
        assert thread.evaluate("el => el.scrollTop") == top
    expect(page.locator("#jobs-panel-detail")).to_contain_text("Riley")
    page.click("#jobs-panel-edit")
    page.locator("#jobs-panel-editor").get_by_text("Title").click()
    title = page.locator(".job-title-input")
    title.fill("Unsaved")
    switch.click()
    expect(title).to_be_focused()
    expect(title).to_have_value("Unsaved")
    title.press("Escape")
    expect(page.locator("#jobs-conv-title")).to_have_text("Release 41")
    assert page.evaluate("jobsData.find(j => j.id === 41).workflow.state") == "awaiting_review"
    assert not errors and not writes and not frames, (errors, writes, frames)

if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    with FixtureServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root))) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"))
                for width, initial in ((1200, "classic"), (650, "classic"), (1200, "new"), (650, "new")):
                    page = browser.new_page(viewport={"width": width, "height": 740})
                    page.set_default_timeout(5000)
                    check(page, f"http://127.0.0.1:{server.server_port}/static/index.html", initial)
                    page.close()
                browser.close()
        finally:
            server.shutdown()
    print("PASS: Job panel")
