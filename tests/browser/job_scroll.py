"""Exercise Job scroll restoration in headless Chromium."""

import os
import re
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright


class FixtureServer(ThreadingHTTPServer):
    # The page loads more than the default five queued connections on Windows.
    request_queue_size = 64


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


def check(page, url):
    errors = []
    deletes = []
    page.add_init_script("window.__SESSION_TOKEN__ = 'fixture-token'")

    page.on("pageerror", lambda error: errors.append(str(error)))

    def main_message(message_id, text="Main timeline message"):
        return {"id": message_id, "type": "chat", "sender": "fixture", "text": text, "channel": "general"}

    page.route_web_socket(re.compile(r"/ws\?"), lambda _: None)
    page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
        body="window.marked = {setOptions() {}, parse: text => text};",
    ))

    def message(message_id, image=None):
        result = {"id": message_id, "sender": "user", "text": f"Message {message_id}"}
        if image:
            result["attachments"] = [{"kind": "image", "url": f"/uploads/{image}.svg"}]
        return result

    late_images = {2: "while-reading", 3: "during-user-scroll"}
    threads = {
        41: [message(i, late_images.get(i)) for i in range(1, 61)],
        42: [message(101)],
        43: [message(i) for i in range(201, 261)],
        44: [message(i) for i in range(301, 361)],
        45: [message(i) for i in range(401, 461)],
    }
    held_images = {}
    released_images = set()
    held_loads = []
    hold_loads = set()
    image_body = '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160"/>'

    def api(route):
        path = route.request.url.split("/api/", 1)[1]
        if match := re.fullmatch(r"jobs/(\d+)/messages", path):
            job_id = int(match[1])
            if job_id in hold_loads:
                held_loads.append(route)
                return
            return route.fulfill(json=threads[job_id])
        if route.request.method == "DELETE" and path.startswith("jobs/"):
            deletes.append((path, route.request.headers.get("x-session-token")))
            return route.fulfill(status=503 if len(deletes) == 1 else 200, json={})
        route.fulfill(json=[] if path.endswith("messages") or path == "roles" else {})

    page.route("**/api/**", api)

    def image(route):
        name = Path(route.request.url).stem
        if name in released_images:
            route.fulfill(content_type="image/svg+xml", body=image_body)
        else:
            held_images[name] = route

    page.route("**/uploads/*.svg", image)
    page.goto(url, wait_until="domcontentloaded")
    page.evaluate("""async messages => {
        await jobDetailReady;
        handleServerEvent({ type: 'settings', data: {} });
        handleServerEvent({ type: 'history', messages });
        handleServerEvent({ type: 'history_complete', has_more: {} });
    }""", [main_message(i) for i in range(1000, 1080)])
    page.wait_for_function("!historyLoading")
    page.locator("#jobs-toggle").click()
    page.evaluate("""() => {
        agentConfig = {c1: {label: 'Worker One'}, c2: {label: 'Worker Two'}};
        Hub.emit('jobs', {data: [
            {id: 41, title: 'Long', status: 'open', messages: [{id: 1}], assignee: 'c2'},
            {id: 42, title: 'Short', status: 'open'},
            {id: 43, title: 'Other long', status: 'open'},
            {id: 44, title: 'Archived', status: 'archived'},
            {id: 45, title: 'Jump to latest', status: 'open', body: 'Job brief for the scroll fixture.'},
        ]});
    }""")
    expect(page.locator('.job-card[data-id="45"]')).to_be_visible()
    viewport = page.locator("#jobs-conv-messages")
    composer = page.locator("#input")

    def open_job(job_id, first_id):
        opened = page.evaluate("(id) => openJobConversation(id)", job_id)
        assert opened, (job_id, opened, errors, page.locator("#jobs-panel").get_attribute("class"),
                        page.locator("#jobs-conv-message-content").text_content())
        expect(viewport.locator(".job-msg").first).to_have_attribute("data-msg-id", str(first_id))

    def set_anchor(message_id, offset):
        viewport.evaluate("""async (el, [id, offset]) => {
            const anchor = el.querySelector(`[data-msg-id="${id}"]`);
            el.scrollTop += anchor.getBoundingClientRect().top - el.getBoundingClientRect().top - offset;
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        }""", arg=[message_id, offset])

    def expect_anchor(message_id, offset):
        page.wait_for_function("""([id, offset]) => {
            const el = document.getElementById('jobs-conv-messages');
            const anchor = el.querySelector(`[data-msg-id="${id}"]`);
            return anchor && Math.abs(anchor.getBoundingClientRect().top
                - el.getBoundingClientRect().top - offset) <= 1;
        }""", arg=[message_id, offset])

    def emit(action, data):
        page.evaluate("([action, data]) => Hub.emit('job', {action, data})", [action, data])

    def release_image(name):
        released_images.add(name)
        held_images.pop(name).fulfill(content_type="image/svg+xml", body=image_body)
        expect(viewport.locator(f'img[src="/uploads/{name}.svg"]')).to_have_js_property("complete", True)

    def expect_bottom():
        page.wait_for_function("""() => {
            const el = document.getElementById('jobs-conv-messages');
            return el.scrollHeight - el.clientHeight - el.scrollTop <= 1;
        }""")

    jump = page.locator("#job-scroll-anchor")
    badge = jump.locator(".unread-badge")
    status = page.locator("#job-unread-message-status[role=status]")
    panel = page.locator("#jobs-panel")
    shots = os.environ.get("AICHAT_TEST_SCREENSHOTS")

    def capture(name):
        if shots:
            panel.screenshot(path=str(Path(shots) / name), animations="disabled")

    def set_remaining(distance):
        return viewport.evaluate("""async (el, distance) => {
            const remaining = distance === 'page' ? el.clientHeight : distance;
            el.scrollTop = el.scrollHeight - el.clientHeight - remaining;
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            return el.scrollHeight - el.clientHeight - el.scrollTop;
        }""", distance)

    def timeline_state():
        return page.evaluate("""() => ({
            top: mainJob?.scroll ?? document.getElementById('timeline').scrollTop,
            badge: document.querySelector('#scroll-anchor .unread-badge').textContent,
            status: document.getElementById('unread-message-status').textContent,
        })""")

    # A dark custom accent must not turn the arrow into a blank disk.
    page.add_style_tag(content=":root { --accent-action: #101018; --text-on-accent: #101018; }")
    def check_arrow(button):
        assert button.evaluate("""el => getComputedStyle(el.querySelector('path')).stroke
            !== getComputedStyle(el).backgroundColor""")

    # The side-panel opener temporarily disables smooth scrolling while preserving the timeline position.
    page.wait_for_function("document.getElementById('timeline').style.scrollBehavior === ''")
    main_jump = page.locator("#scroll-anchor")
    for extra in (1, 0, -1):
        page.locator("#timeline").evaluate("""(el, extra) => el.scrollTo({
            top: el.scrollHeight - 2 * el.clientHeight - extra, behavior: 'instant'
        })""", extra)
        if extra > 0:
            expect(main_jump).to_be_visible()
            check_arrow(main_jump)
        else:
            expect(main_jump).to_be_hidden()
    page.locator("#timeline").evaluate("""timeline => {
        window.keepTimelinePosition();
        timeline.scrollTo({ top: 240, behavior: 'instant' });
    }""")
    page.wait_for_function("!window.autoScroll && document.getElementById('timeline').scrollTop === 240")
    expect(page.locator("#scroll-anchor")).to_be_visible()
    page.evaluate("message => window.appendMessage(message)", main_message(1080, "Main unread message"))
    expect(page.locator("#unread-message-status")).to_have_text("1 unread message")
    main_state = timeline_state()
    open_job(45, 401)
    assert main_state["badge"] == "1", main_state

    expect(jump).to_have_accessible_name("Jump to latest")
    expect(jump).to_have_attribute("data-hint", "Jump to latest")
    expect(jump).to_be_visible()
    expect(badge).to_be_hidden()
    expect(status).to_be_empty()
    expect(page.locator(".job-brief-card")).to_be_visible()
    height = viewport.evaluate("(el) => el.clientHeight")
    assert set_remaining(height + 1) == height + 1
    check_arrow(jump)
    expect(jump).to_be_visible()
    page.keyboard.press("Tab")
    jump.focus()
    expect(jump).to_have_css("outline-style", "solid")
    geometry = jump.evaluate("""button => {
        const anchor = button.getBoundingClientRect();
        const composer = document.querySelector('#chat-composer').getBoundingClientRect();
        return [anchor.width, anchor.height, composer.top - anchor.bottom,
            (anchor.left + anchor.right - composer.left - composer.right) / 2];
    }""")
    assert all(abs(actual - expected) <= 1 for actual, expected in zip(geometry, [40, 40, 12, 0])), geometry
    capture("job236-scrolled-up.png")
    assert set_remaining("page") == height
    expect(jump).to_be_hidden()
    expect(viewport).to_be_focused()

    set_anchor(420, -8)
    status.evaluate("""node => {
        window.jobAnnouncements = [];
        new MutationObserver(() => window.jobAnnouncements.push(node.textContent))
            .observe(node, { childList: true });
    }""")
    first_live = message(461)
    emit("message", {"job_id": 45, "message": first_live})
    expect(badge).to_have_text("1")
    expect(status).to_have_text("1 unread message")
    expect_anchor(420, -8)
    emit("message", {"job_id": 45, "message": first_live})
    expect(viewport.locator("[data-msg-id='461']")).to_have_count(1)
    assert page.evaluate("window.jobAnnouncements") == ["1 unread message"]
    second_live = message(462)
    emit("message", {"job_id": 45, "message": second_live})
    expect(badge).to_have_text("2")
    expect(status).to_have_text("2 unread messages")
    expect_anchor(420, -8)
    capture("job236-unread.png")

    threads[45].extend([first_live, second_live, message(463)])
    open_job(42, 101)
    expect(jump).to_be_hidden()
    expect(status).to_be_empty()
    open_job(45, 401)
    expect(viewport.locator("[data-msg-id='463']")).to_have_count(1)
    expect_anchor(420, -8)
    expect(jump).to_be_visible()
    expect(badge).to_be_hidden()
    expect(status).to_be_empty()
    # A delayed live delivery of a message already in history does not append or count it.
    emit("message", {"job_id": 45, "message": message(463)})
    expect(viewport.locator("[data-msg-id='463']")).to_have_count(1)
    expect(status).to_be_empty()
    assert timeline_state() == main_state, (main_state, timeline_state())

    emit("message", {"job_id": 45, "message": message(464)})
    expect(status).to_have_text("1 unread message")
    assert set_remaining(33) == 33
    expect(jump).to_be_hidden()
    expect(status).to_have_text("1 unread message")
    assert set_remaining(32) == 32
    expect(status).to_be_empty()
    emit("message", {"job_id": 45, "message": message(465)})
    expect_bottom()
    expect(status).to_be_empty()

    for action in ("Enter", "Space", "click"):
        set_anchor(420, -8)
        expect(jump).to_be_visible()
        jump.focus()
        if action == "click":
            jump.click()
        else:
            page.keyboard.press(action)
        expect_bottom()
        expect(viewport).to_be_focused()
        expect(jump).to_be_hidden()
        expect(status).to_be_empty()
        assert timeline_state() == main_state, (main_state, timeline_state())
    capture("job236-pinned.png")
    page.locator(".jobs-back-btn").click()
    assert timeline_state() == main_state

    open_job(41, 1)
    assert viewport.evaluate("(el) => el.scrollTop") == 0
    viewport.evaluate("(el) => { el.scrollTop = el.scrollHeight - el.clientHeight - 24; }")
    open_job(42, 101)
    assert viewport.evaluate("(el) => el.scrollTop") == 0
    open_job(41, 1)
    expect_bottom()

    set_anchor(20, -8)
    expect_anchor(20, -8)
    height_before_image = viewport.evaluate("(el) => el.scrollHeight")
    release_image("while-reading")
    assert viewport.evaluate("(el) => el.scrollHeight") > height_before_image
    expect_anchor(20, -8)

    before_wheel = viewport.evaluate("(el) => el.scrollTop")
    viewport.hover()
    page.mouse.wheel(0, 180)
    page.wait_for_function("""previous => document.getElementById('jobs-conv-messages').scrollTop > previous""",
                           arg=before_wheel)
    message_id, offset = viewport.evaluate("""async el => {
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        const top = el.getBoundingClientRect().top;
        const row = Array.from(el.querySelectorAll('.job-msg')).find(message => {
            const rect = message.getBoundingClientRect();
            return rect.bottom > top && rect.top < top + el.clientHeight;
        });
        return [row.dataset.msgId, row.getBoundingClientRect().top - top];
    }""")
    assert int(message_id) > 20, message_id
    release_image("during-user-scroll")
    expect_anchor(message_id, offset)
    set_anchor(20, -8)

    live = message(61)
    threads[41].append(live)
    emit("message", {"job_id": 41, "message": live})
    expect(viewport.locator("[data-msg-id='61']")).to_be_visible()
    expect_anchor(20, -8)

    page.locator(".jobs-back-btn").click()
    page.locator('.job-card[data-id="41"] .job-mention-chip[data-mention-target="c2"]').click()
    expect(composer).to_have_value("@c2 ")
    expect(composer).to_be_focused()
    expect_anchor(20, -8)
    page.locator(".jobs-back-btn").click()
    page.locator("#inbox-toggle").click()
    page.locator("#jobs-toggle").click()
    open_job(41, 1)
    expect_anchor(20, -8)

    open_job(42, 101)
    hold_loads.update([41, 43])
    for job_id in [41, 43, 41]:
        with page.expect_request(f"**/api/jobs/{job_id}/messages"):
            page.evaluate("(id) => { openJobConversation(id); }", job_id)
    live = message(62)
    emit("message", {"job_id": 41, "message": live})
    oldest, other, latest = held_loads
    latest.fulfill(json=threads[41])
    expect(viewport.locator("[data-msg-id='62']")).to_have_count(1)
    other.fulfill(json=threads[43])
    oldest.fulfill(json=[message(999)])
    held_loads.clear()
    hold_loads.clear()
    expect(viewport.locator("[data-msg-id='201']")).to_have_count(0)
    expect(viewport.locator("[data-msg-id='999']")).to_have_count(0)
    expect_anchor(20, -8)
    threads[41].append(live)

    open_job(43, 201)
    set_anchor(220, -8)
    stored_top = viewport.evaluate("(el) => el.scrollTop")
    open_job(42, 101)
    threads[43] = [item for item in threads[43] if item["id"] != 220]
    open_job(43, 201)
    assert viewport.evaluate("(el) => el.scrollTop") == stored_top
    open_job(42, 101)
    threads[43] = threads[43][:17]
    open_job(43, 201)
    assert viewport.evaluate("(el) => el.scrollTop") < stored_top
    expect_bottom()

    open_job(41, 1)
    viewport.evaluate("(el) => { el.scrollTop = el.scrollHeight; }")
    live = message(63, "while-pinned")
    emit("message", {"job_id": 41, "message": live})
    expect_bottom()
    height_before_image = viewport.evaluate("(el) => el.scrollHeight")
    release_image("while-pinned")
    assert viewport.evaluate("(el) => el.scrollHeight") > height_before_image
    expect_bottom()

    threads[41].append(live)
    emit("update", {"id": 41, "title": "Long", "status": "archived"})
    open_job(44, 301)
    set_anchor(320, -8)
    page.locator(".jobs-back-btn").click()
    open_job(44, 301)
    expect_anchor(320, -8)
    open_job(41, 1)
    expect_bottom()
    emit("update", {"id": 41, "title": "Long", "status": "done"})
    open_job(42, 101)
    open_job(41, 1)
    expect_bottom()
    emit("delete", {"id": 41})
    expect(viewport).to_be_hidden()
    # Exercise both entry points on a long, narrow board. Only fixture requests can be sent.
    page.evaluate("""() => {
        Hub.emit('jobs', {data: [
            {id: 42, title: 'Open', status: 'open'},
            {id: 44, title: 'Archived', status: 'archived'},
            ...Array.from({length: 105}, (_, i) => ({
                id: i + 100, title: 'Long closed title '.repeat(6), status: 'archived',
                channel: 'very-long-channel-name', uid: 'fixture-' + i,
            })),
        ]});
    }""")
    page.set_viewport_size({"width": 480, "height": 760})
    if page.locator(".jobs-group-header.archived.collapsed").count():
        page.locator(".jobs-group-header.archived").click()
    expect(page.locator("#jobs-list .archive-trash-zone")).to_have_count(0)
    expect(page.locator('.job-card[data-id="42"] .job-trash-btn')).to_have_count(0)
    buttons = page.locator("#jobs-list .job-trash-btn")
    expect(buttons).to_have_count(106)
    modal = page.locator("#delete-job-modal")
    for index in (0, 52, 105):
        button = buttons.nth(index)
        button.scroll_into_view_if_needed()
        expect(button).to_be_visible()
        assert button.bounding_box()["width"] == 24
        if index == 0:
            button.tap()
            modal.locator(".delete-job-cancel").click()
        elif index == 52:
            button.press("Enter")
            page.keyboard.press("Escape")
        else:
            button.click()
            modal.click(position={"x": 4, "y": 4})
        expect(modal).to_be_hidden()
        expect(viewport).to_be_hidden()
    assert not deletes
    middle = buttons.nth(52)
    middle.click()
    chosen = middle.get_attribute("aria-label").split("#")[1]
    position = page.locator("#jobs-list").evaluate("list => list.scrollTop")
    page.evaluate("renderJobsList()")
    modal.locator(".delete-job-confirm").click()
    expect(modal.get_by_role("alert")).to_contain_text("Could not delete")
    expect(buttons).to_have_count(106)
    modal.locator(".delete-job-confirm").evaluate("button => { button.click(); button.click(); }")
    expect(buttons).to_have_count(105)
    assert deletes == [(f"jobs/{chosen}?permanent=true", "fixture-token")] * 2
    assert page.locator("#jobs-list").evaluate("list => list.scrollTop") == position
    page.set_viewport_size({"width": 1280, "height": 760})
    open_job(44, 301)
    page.locator("#job-detail-state").click()
    page.locator("#job-detail-state-options").get_by_role("option", name="Delete").click()
    expect(modal.locator(".delete-job-target")).to_contain_text("#44")
    modal.locator(".delete-job-confirm").click()
    expect(viewport).to_be_hidden()
    assert deletes[2:] == [("jobs/44?permanent=true", "fixture-token")]
    for job_id, first_message_id in [(41, 1), (44, 301)]:
        emit("create", {"id": job_id, "title": "Fresh Job", "status": "open"})
        open_job(job_id, first_message_id)
        assert viewport.evaluate("(el) => el.scrollTop") == 0
    assert not errors, errors


def main():
    root = Path(__file__).resolve().parents[2]
    server = FixtureServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"),
            )
            page = browser.new_page(has_touch=True, viewport={"width": 1280, "height": 760}, reduced_motion="reduce")
            page.set_default_timeout(8000)
            check(page, f"http://127.0.0.1:{server.server_port}/static/index.html")
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
    print("PASS: Job jump control, unread and focus isolation, scroll restoration, late images, races and deletion")


if __name__ == "__main__":
    main()
