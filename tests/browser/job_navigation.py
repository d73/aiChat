"""Exercise channel child navigation against isolated WebSocket and HTTP fixtures."""
import json
import os
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from side_panels import QuietHandler, mock_chat_routes


def check(page, url):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("if (!sessionStorage.getItem('guest')) window.__SESSION_TOKEN__='fixture-token'")
    sockets = []

    def connect(socket):
        sockets.append(socket)
        socket.send(json.dumps({"type": "settings", "data": {
            "username": "Derek", "channels": ["general", "work"],
            "ui_prefs": {"sidebar_mode": "sidebar", "channel_attention": "highlight"},
        }}))
        socket.send(json.dumps({"type": "history_complete", "has_more": {}}))

    mock_chat_routes(page, connect)
    page.route("**/api/messages/17", lambda route: route.fulfill(json={
        "channel": "work", "id": 17, "uid": "decision", "type": "decision",
        "metadata": {"choices": ["Yes", "No"], "resolved": False},
    }))
    page.goto(url)
    side = page.locator("#channel-sidebar")
    expect(side).to_be_visible()
    page.evaluate("async () => { await jobDetailReady; await jobsBoardReady; }")
    jobs = [
        {"id": 4, "channel": "general", "status": "open", "title": "Ordinary To Do", "assignee": "codex", "waiting_on": "agy"},
        {"id": 1, "channel": "general", "status": "done", "title": "Another wait", "assignee": "long-agent-name", "waiting_on": "worker"},
        {"id": 2, "channel": "work", "status": "open", "title": "Review", "assignee": "claude", "waiting_on": "Derek"},
        {"id": 3, "channel": "work", "status": "done", "title": "Decision",
         "decision_cards": [{"message_id": 17, "message_uid": "decision"}]},
    ] + [{"id": i, "channel": "work", "status": "archived", "title": "Closed", "waiting_on": "Derek"}
         for i in range(10, 115)]
    sockets[-1].send(json.dumps({"type": "jobs", "data": jobs}))
    work = side.get_by_role("group", name="Jobs in #work")
    expect(work.locator(".sidebar-job-open")).to_have_count(2)
    expect(page.locator("#job-filter-count")).to_have_text("(2)")
    waiting = work.locator('[data-job-id="2"]')
    highlighted = side.locator(".sidebar-job-open.needs-you")
    expect(highlighted).to_have_count(2)
    expect(waiting).to_have_css("animation-name", "channel-needs-you-pulse")
    assert "Waiting on Derek" in waiting.get_attribute("aria-label")
    other = side.locator('[data-job-id="1"]')
    expect(waiting.locator('.sidebar-job-operator')).to_have_text('Derek')
    assert 'Assigned: long-agent-name · Waiting on: worker' in other.get_attribute('data-hint')
    for index in (1, 2, 3):
        column = '.sidebar-job-people > span:nth-child(' + str(index) + ')'
        assert waiting.locator(column).bounding_box()['x'] == other.locator(column).bounding_box()['x']
    def status(**agents):
        sockets[-1].send(json.dumps({"type": "status", "data": agents}))

    claude = waiting.locator('[data-job-agent="claude"]')
    worker = other.locator('[data-job-agent="worker"]')
    codex = side.locator('[data-job-agent="codex"]')
    derek = waiting.locator('.sidebar-job-operator')
    for font in ("roboto", "helvetica", "montserrat", "avenir", "mono", "default"):
        page.evaluate('''async font => {
            document.body.dataset.chatFont = font;
            document.body.offsetWidth;
            await document.fonts.ready;
        }''', font)
        for item in (claude, codex, derek):
            assert item.evaluate("el => el.scrollWidth <= el.clientWidth"), (font, item.inner_text())
    gaps = waiting.locator('.sidebar-job-people').evaluate('''el => {
        const [name, arrow, target] = [...el.children].map(child => child.getBoundingClientRect());
        return [arrow.left - name.right, target.left - arrow.right];
    }''')
    assert gaps == [6, 6], gaps
    online = {"available": True, "color": "#00aa88", "busy": True}
    offline = {"available": False, "color": "#00aa88"}
    other.focus()
    status(claude=offline, worker=online, paused=False)
    expect(claude).to_have_css("color", "rgb(163, 163, 163)")
    expect(worker).to_have_css("color", "rgb(0, 170, 136)")
    status(claude=online, worker=offline)
    expect(claude).to_have_css("color", "rgb(0, 170, 136)")
    expect(worker).to_have_css("color", "rgb(163, 163, 163)")
    expect(other).to_be_focused()
    status(worker=online)
    expect(worker).to_have_css("color", "rgb(0, 170, 136)")
    status(worker={**online, "quota_pause": {"reason": "quota"}})
    expect(claude).to_have_css("color", "rgb(163, 163, 163)")
    expect(worker).to_have_css("color", "rgb(163, 163, 163)")
    expect(waiting.locator('.sidebar-job-operator')).to_have_text('Derek')
    mode = page.locator("#setting-channel-attention")
    for value, count, animation in [
        ("off", 0, "none"), ("flash", 2, "channel-needs-you-blink"),
        ("highlight", 2, "channel-needs-you-pulse"),
    ]:
        mode.evaluate("(el, value) => { el.value = value; el.dispatchEvent(new Event('change')); }", value)
        expect(highlighted).to_have_count(count)
        expect(waiting).to_have_css("animation-name", animation)
    page.emulate_media(reduced_motion="reduce")
    expect(waiting).to_have_css("animation-name", "none")
    assert waiting.evaluate("el => getComputedStyle(el).boxShadow !== 'none'")
    page.emulate_media(reduced_motion="no-preference")
    closed = work.get_by_role("button", name="Closed (105)")
    closed.press("Enter")
    expect(work.locator(".job-trash-btn")).to_have_count(105)
    expect(highlighted).to_have_count(2)  # All 105 closed Jobs stay unmarked.
    expect(work.locator('[data-job-id="10"] .sidebar-job-people')).to_have_count(0)
    expect(closed).to_be_focused()
    closed.click()
    expect(work.locator(".job-trash-btn")).to_have_count(0)
    trigger = side.locator(".job-filter-trigger")
    add = side.locator("#channel-sidebar-add")
    expect(trigger.locator(".sidebar-filter-count")).to_have_count(0)
    assert trigger.get_attribute("data-filtered") is None
    expect(trigger).to_have_accessible_name("Filter Jobs: All")
    for icon in (add, trigger):
        expect(icon).to_have_css("width", "22px")
        expect(icon).to_have_css("height", "22px")
        expect(icon.locator("svg")).to_have_css("width", "13px")
        expect(icon.locator("svg")).to_have_attribute("stroke-width", "1.9")
    side.evaluate("el => el.style.width = '140px'")
    assert trigger.bounding_box()["x"] + 22 <= side.bounding_box()["x"] + 140
    side.evaluate("el => el.style.removeProperty('width')")
    add.press("Enter")
    side.get_by_role("textbox", name="Channel name").press("Escape")
    trigger.press("Enter")
    panel = page.locator("#jobs-view-filter")

    def option(value):
        return panel.locator(f'input[value="{value}"]')

    option("attention").check()
    page.keyboard.press("Escape")
    expect(trigger).to_be_focused()
    expect(trigger).to_have_accessible_name("Filter Jobs: Needs You")
    expect(trigger).to_have_attribute("data-filtered", "")
    assert trigger.evaluate("el => getComputedStyle(el).backgroundColor !== 'rgba(0, 0, 0, 0)'")
    expect(trigger).to_have_text("")
    side.locator("#sidebar-show-jobs").click()
    cards = page.locator("#jobs-list .job-card")
    expect(cards).to_have_count(2)
    expect(page.locator('#jobs-list .job-card[data-id="1"]')).to_have_count(0)
    sockets[-1].send(json.dumps({"type": "job", "action": "message", "data": {
        "job_id": 1, "message": {"id": 23, "sender": "worker", "text": "@Derek please check"},
    }}))
    expect(page.locator("#job-filter-count")).to_have_text("(3)")
    expect(highlighted).to_have_count(3)
    expect(side.locator('[data-job-id="1"] .sidebar-job-badge')).to_have_text("!1")
    expect(cards).to_have_count(3)
    list_trigger = page.locator("#jobs-list-view .job-filter-trigger")
    list_trigger.press("Space")
    expect(option("attention")).to_be_checked()
    option("open").check()
    # One Job matches both criteria, and #4 matches only To Do.
    expect(cards).to_have_count(4)
    expect(side.locator(".sidebar-job-open")).to_have_count(4)
    expect(trigger).to_have_accessible_name("Filter Jobs: To Do, Needs You")
    expect(trigger).to_have_attribute("data-hint", "Filter Jobs: To Do, Needs You")
    expect(trigger.locator(".sidebar-filter-count")).to_have_count(0)
    expect(list_trigger).to_have_attribute("aria-label", "Filter Jobs: To Do, Needs You (3)")
    option("attention").uncheck()
    expect(cards).to_have_count(2)
    option("done").check()
    expect(cards).to_have_count(4)
    option("open").uncheck()
    expect(cards).to_have_count(2)
    option("done").uncheck()
    expect(option("all")).to_be_checked()
    expect(cards).to_have_count(109)
    option("archived").check()
    option("attention").check()
    expect(cards).to_have_count(108)
    expect(side.locator(".sidebar-job-open")).to_have_count(3)
    expect(side.locator('[data-job-id="4"]')).to_have_count(0)
    expect(closed).to_be_visible()
    expect(list_trigger).to_have_text("Filter: 2 filters")
    expect(page.locator("#job-filter-count")).to_have_text("(3)")
    option("attention").uncheck()
    expect(cards).to_have_count(105)
    page.keyboard.press("Escape")
    expect(list_trigger).to_be_focused()
    expect(trigger).to_have_accessible_name("Filter Jobs: Closed")
    closed.press("Enter")
    expect(work.locator(".job-trash-btn")).to_have_count(105)
    work.locator(".job-trash-btn").first.press("Enter")
    expect(page.locator("#delete-job-target")).to_contain_text("#10 · Closed")
    page.locator(".delete-job-cancel").click()
    expect(cards).to_have_count(105)
    closed.press("Enter")
    list_trigger.click()
    list_trigger.click()
    expect(panel).to_be_hidden()
    list_trigger.click()
    option("all").check()
    page.keyboard.press("Escape")
    expect(cards).to_have_count(109)
    page.evaluate("closeSidePanel('jobs')")
    work.locator('[data-job-id="2"]').press("Enter")
    expect(page.locator("#job-detail-id")).to_have_text("#2")
    expect(page.locator("#jobs-conv-input-text")).to_be_visible()
    assert page.evaluate("window.activeChannel") == "work"
    expect(page.locator("#timeline")).to_be_hidden()
    expect(page.locator("#chat-composer")).to_be_hidden()
    expect(page.locator(".jobs-back-btn")).to_have_accessible_name("Back to #work")
    panel_box = page.locator("#jobs-panel").bounding_box()
    assert panel_box["width"] >= page.viewport_size["width"] - side.bounding_box()["width"] - 4, panel_box
    expect(waiting).to_have_attribute("aria-current", "true")
    expect(waiting).to_have_css("animation-name", "none")
    expect(highlighted).to_have_count(2)
    page.keyboard.press("Escape")
    expect(page.locator("#timeline")).to_be_visible()
    expect(page.locator("#chat-composer")).to_be_visible()
    expect(work.locator('[data-job-id="2"]')).to_be_focused()
    page.evaluate("""Hub.emit('message_update', {message: {
        id: 17, uid: 'decision', channel: 'work', type: 'decision',
        metadata: {choices: ['Yes', 'No'], resolved: true}
    }})""")
    expect(highlighted).to_have_count(1)
    expect(work.locator('[data-job-id="3"]')).to_have_css("animation-name", "none")
    side.locator("#sidebar-show-jobs").click()
    expect(cards).to_have_count(109)
    list_trigger.click()
    option("open").check()
    sockets[-1].send(json.dumps({"type": "jobs", "data": [j for j in jobs if j["status"] == "archived"]}))
    expect(cards).to_have_count(0)
    expect(page.locator("#jobs-list .jobs-empty, #sidebar-jobs-empty")).to_have_count(0)
    expect(side.locator(".sidebar-job-open")).to_have_count(0)
    expect(list_trigger).to_have_text("Filter: To Do")
    page.evaluate("sessionStorage.setItem('guest', '1')")
    page.reload()
    expect(trigger).to_have_accessible_name("Filter Jobs: All")
    expect(trigger.locator(".sidebar-filter-count")).to_have_count(0)
    assert trigger.get_attribute("data-filtered") is None
    expect(side).to_be_visible()
    page.evaluate("async () => { await jobDetailReady; await jobsBoardReady; }")
    sockets[-1].send(json.dumps({"type": "jobs", "data": jobs}))
    trigger.click()
    option("archived").check()
    page.keyboard.press("Escape")
    closed.press("Enter")
    expect(work.locator(".sidebar-job-open")).to_have_count(105)
    expect(side.locator(".job-trash-btn")).to_have_count(0)
    assert not errors, errors


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root))) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"))
                for width in (1100, 650):
                    page = browser.new_page(viewport={"width": width, "height": 740})
                    page.set_default_timeout(5000)
                    check(page, f"http://127.0.0.1:{server.server_port}/static/index.html")
                    page.close()
                browser.close()
        finally:
            server.shutdown()
    print("PASS: sidebar navigation, attention, closed groups and keyboard in both layouts")
