"""Exercise channel child navigation against isolated WebSocket and HTTP fixtures."""
import argparse
import json
import os
import re
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from side_panels import QuietHandler, mock_chat_routes


def check_selection(page, side, work, screenshots):
    parent = side.locator('.channel-sidebar-row[data-channel="work"]')
    first = work.locator('[data-job-id="2"]')
    second = work.locator('[data-job-id="3"]')
    clear = "rgba(0, 0, 0, 0)"
    first.press("Enter")
    expect(first).to_have_attribute("aria-current", "true")
    expect(parent).to_have_css("background-color", clear)
    expect(parent).to_have_css("box-shadow", re.compile("inset"))
    expect(first).not_to_have_css("background-color", clear)
    if screenshots:
        side.screenshot(path=screenshots / f"selection-{page.viewport_size['width']}.png", animations="disabled")
    second.press("Enter")
    expect(second).to_have_attribute("aria-current", "true")
    expect(first).not_to_have_attribute("aria-current", "true")
    page.locator(".jobs-back-btn").click()
    expect(work.locator(".sidebar-job-open[aria-current]")).to_have_count(0)
    expect(parent).not_to_have_css("background-color", clear)


def check(page, url, screenshots, *, selection_only=False):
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
    if selection_only:
        check_selection(page, side, work, screenshots)
        assert not errors, errors
        return
    expect(page.locator("#job-filter-count")).to_have_text("(2)")
    waiting = work.locator('[data-job-id="2"]')
    highlighted = side.locator(".sidebar-job-open.needs-you")
    expect(highlighted).to_have_count(2)
    expect(waiting).to_have_css("animation-name", "none")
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
    for value, count in [("off", 0), ("flash", 2), ("highlight", 2)]:
        mode.evaluate("(el, value) => { el.value = value; el.dispatchEvent(new Event('change')); }", value)
        expect(highlighted).to_have_count(count)
        expect(waiting).to_have_css("animation-name", "none")
        expect(page.locator("#jobs-toggle")).to_have_css("animation-name", "none")
    page.emulate_media(reduced_motion="reduce")
    expect(waiting).to_have_css("animation-name", "none")
    expect(waiting).to_have_css("box-shadow", "none")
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
    assert list_trigger.evaluate("el => getComputedStyle(el, '::after').content") == '" \u25be"'
    expect(page.locator("#job-filter-count")).to_have_text("(3)")
    option("attention").uncheck()
    expect(cards).to_have_count(105)
    page.keyboard.press("Escape")
    expect(list_trigger).to_be_focused()
    expect(trigger).to_have_accessible_name("Filter Jobs: Closed")
    closed.press("Enter")
    expect(work.locator(".job-trash-btn")).to_have_count(105)
    expected_ids = list(range(114, 9, -1))

    def check_closed_order():
        assert work.locator(".sidebar-job-open").evaluate_all(
            "rows => rows.map(row => Number(row.dataset.jobId))") == expected_ids
        assert cards.evaluate_all("rows => rows.map(row => Number(row.dataset.id))") == expected_ids

    check_closed_order()
    refreshed = [dict(job, title="Updated") if job["id"] == 50 else job for job in jobs]
    sockets[-1].send(json.dumps({"type": "jobs", "data": refreshed[::2] + refreshed[1::2]}))
    expect(work.locator('[data-job-id="50"]')).to_contain_text("Updated")
    expect(page.locator('#jobs-list .job-card[data-id="50"]')).to_contain_text("Updated")
    check_closed_order()
    work.locator(".job-trash-btn").first.press("Enter")
    expect(page.locator("#delete-job-target")).to_contain_text("#114 · Closed")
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

    channel_input = page.locator("#input")
    channel_input.fill("Channel draft")
    page.locator('.job-card[data-id="2"]').get_by_role("button", name="Job #2: Review").click()
    expect(page.locator("#main-job-view #job-detail-id")).to_have_text("#2")
    expect(list_trigger).to_be_visible()
    expect(channel_input).to_be_hidden()
    page.locator(".jobs-back-btn").click()
    expect(channel_input).to_have_value("Channel draft")

    settings_toggle = page.locator("#settings-toggle")
    settings_toggle.click()
    settings = page.locator("#settings-bar")
    appearance = settings.locator('[data-section="appearance"]')
    appearance.locator("summary").click()
    expect(appearance).to_have_attribute("open", "")
    footer = page.locator("#chat-composer")
    footer.locator("#input").fill("Unsent channel message")
    composer = page.locator("#input")
    composer.focus()
    for person, count in [("Derek", 1), ("agy", 0)]:
        sockets[-1].send(json.dumps({"type": "job", "action": "update",
                                     "data": {**jobs[0], "waiting_on": person}}))
        expect(side.locator('[data-job-id="4"].needs-you')).to_have_count(count)
        expect(settings_toggle).to_have_attribute("aria-expanded", "true")
        expect(composer).to_be_focused()
    work.locator('[data-job-id="2"]').press("Enter")
    expect(page.locator("#main-job-view #job-detail-id")).to_have_text("#2")
    expect(page.locator("#jobs-conv-input-text")).to_be_visible()
    assert page.evaluate("window.activeChannel") == "work"
    expect(page.locator("#timeline")).to_be_hidden()
    expect(footer).to_be_visible()
    expect(footer.locator("#job-destination")).to_have_text("Replying to Job #2")
    for control in ("#input", "#clear-chat-btn", "#schedule-btn"):
        expect(footer.locator(control)).to_be_hidden()
    expect(page.locator(".jobs-back-btn")).to_have_accessible_name("Back to #work")
    center = page.locator("#main-job-view")
    conversation = center.locator("#jobs-conversation-view")
    jobs_panel = page.locator("#jobs-panel")
    draft = footer.locator("#jobs-conv-input-text")
    expect(conversation).to_be_visible()
    assert settings.evaluate("el => !el.inert")
    assert jobs_panel.evaluate("el => el.inert")
    assert page.locator("#timeline").evaluate("el => el.inert")
    assert footer.evaluate("el => !el.inert && el.scrollWidth <= el.clientWidth")
    expect(appearance).to_have_attribute("open", "")
    expect(settings_toggle).to_have_attribute("aria-expanded", "true")
    expect(conversation.locator(".jobs-back-btn")).to_be_focused()

    expect(waiting).to_have_attribute("aria-current", "true")
    expect(waiting).to_have_css("animation-name", "none")
    expect(highlighted).to_have_count(2)

    if screenshots:
        page.screenshot(path=screenshots / f"center-job-settings-{page.viewport_size['width']}.png",
                        animations="disabled")

    uploads = []
    sent = []

    def upload(route):
        uploads.append(route.request.post_data)
        name = re.search(r'filename="([^"]+)"', uploads[-1])[1]
        route.fulfill(json={"name": name, "url": f"/uploads/{name}", "kind": "file", "size": 7})

    def messages(route):
        if route.request.method == "POST":
            sent.append((route.request.url.rsplit("/", 2)[-2], route.request.post_data_json))
            route.fulfill(json={})
        else:
            route.fulfill(json=[])

    page.route("**/api/upload", upload)
    page.route("**/api/jobs/*/messages", messages)

    def drop_file(target, name="proof.txt"):
        target.evaluate("""(element, name) => {
            const transfer = new DataTransfer();
            transfer.items.add(new File(['fixture'], name, {type: 'text/plain'}));
            const rect = element.getBoundingClientRect();
            const clientX = rect.x + 4;
            const clientY = rect.y + rect.height / 2;
            if (!element.contains(document.elementFromPoint(clientX, clientY))) {
                throw new Error('Drop fixture did not hit its intended target');
            }
            element.dispatchEvent(new DragEvent('drop', {bubbles: true, dataTransfer: transfer, clientX, clientY}));
        }""", name)

    draft.fill("Draft for Job 2")
    drop_file(draft)
    attachment = footer.locator("#job-attachments")
    expect(attachment.get_by_text("proof.txt")).to_be_visible()
    assert len(uploads) == 1
    settings.get_by_role("separator").press("Home")
    expect(settings).to_have_css("width", "260px")
    expect(draft).to_have_value("Draft for Job 2")
    assert center.evaluate("el => el.scrollWidth <= el.clientWidth")

    side.locator("#sidebar-show-jobs").click()
    expect(cards).to_have_count(109)
    assert settings.evaluate("el => el.inert")
    assert jobs_panel.evaluate("el => !el.inert")
    expect(draft).to_have_value("Draft for Job 2")
    expect(jobs_panel).to_have_css("margin-right", "0px")
    drop_file(list_trigger)
    assert len(uploads) == 1
    if screenshots:
        page.screenshot(path=screenshots / f"center-job-jobs-list-{page.viewport_size['width']}.png",
                        animations="disabled")

    page.locator("#inbox-toggle").click()
    assert jobs_panel.evaluate("el => el.inert")
    expect(draft).to_have_value("Draft for Job 2")
    expect(attachment.get_by_text("proof.txt")).to_be_visible()
    drop_file(draft, "after-close.txt")
    expect(attachment.get_by_text("after-close.txt")).to_be_visible()
    assert len(uploads) == 2
    expect(page.locator("#attachments")).to_be_empty()
    work.locator('[data-job-id="3"]').press("Enter")
    expect(page.locator("#job-detail-id")).to_have_text("#3")
    expect(attachment).to_be_empty()
    expect(footer.locator("#job-destination")).to_have_text("Replying to Job #3")
    draft.fill("Draft for Job 3")
    waiting.press("Enter")
    expect(draft).to_have_value("Draft for Job 2")
    expect(attachment.get_by_text("proof.txt")).to_be_visible()
    footer.locator("#job-send").click()
    expect(draft).to_have_value("")
    assert len(sent) == 1 and sent[0][0] == "2", sent
    assert sent[0][1]["text"].endswith("Draft for Job 2"), sent
    assert [item["name"] for item in sent[0][1]["attachments"]] == ["proof.txt", "after-close.txt"], sent

    settings_toggle.click()
    conversation.locator(".jobs-back-btn").click()
    expect(footer.locator("#input")).to_have_value("Unsent channel message")
    expect(footer.locator("#job-destination")).to_be_hidden()
    expect(draft).to_have_count(0)
    expect(page.locator("#timeline")).to_be_visible()
    assert settings.evaluate("el => !el.inert")
    assert center.evaluate("el => el.hidden && el.inert")
    work.locator('[data-job-id="3"]').press("Enter")
    expect(draft).to_have_value("Draft for Job 3")
    expect(conversation.locator(".jobs-back-btn")).to_be_focused()
    waiting.press("Enter")
    expect(page.locator("#main-job-view #job-detail-id")).to_have_text("#2")
    expect(conversation.locator(".jobs-back-btn")).to_be_focused()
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
    channel_input = page.locator("#input")
    channel_input.fill("Channel draft")
    page.evaluate("openJobFromBreadcrumb(2)")
    side_conversation = jobs_panel.locator("#jobs-conversation-view")
    expect(side_conversation).to_be_visible()
    expect(center).to_be_hidden()
    expect(channel_input).to_be_visible()
    expect(jobs_panel).to_have_css("margin-right", "0px")

    drop_file(jobs_panel.get_by_role("separator", name="Resize Jobs"), "separator.txt")
    drop_file(side_conversation.locator("#jobs-conv-input-text"), "right-job.txt")
    expect(side_conversation.locator("#job-attachments")).to_contain_text("right-job.txt")
    expect(page.locator("#attachments")).to_be_empty()
    expect(channel_input).to_have_value("Channel draft")
    assert len(uploads) == 3, "Only the right Job composer should upload"

    side_conversation.locator(".jobs-back-btn").click()
    expect(list_trigger).to_be_visible()
    drop_file(list_trigger, "job-list.txt")
    drop_file(channel_input, "channel.txt")
    expect(page.locator("#attachments")).to_contain_text("channel.txt")
    assert len(uploads) == 4, "Only the channel composer should upload"
    expect(page.locator("#attachments .attachment-preview")).to_have_count(1)
    expect(channel_input).to_have_value("Channel draft")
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
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--selection-only", action="store_true")
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parents[2]
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root))) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"))
                for width in (1440, 650):
                    page = browser.new_page(viewport={"width": width, "height": 740})
                    page.set_default_timeout(5000)
                    check(page, f"http://127.0.0.1:{server.server_port}/static/index.html", args.screenshots,
                          selection_only=args.selection_only)
                    page.close()
                browser.close()
        finally:
            server.shutdown()
    print("PASS: sidebar selection in both layouts" if args.selection_only else
          "PASS: sidebar navigation, attention, closed groups and keyboard in both layouts")
