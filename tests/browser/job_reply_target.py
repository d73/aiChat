"""Exercise the Job reply target in headless Chromium with mocked network responses."""

import argparse
import os
import re
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from voice_typing import SPEECH_API, speech


class JobBrowserServer(ThreadingHTTPServer):
    # Chromium fetches the page's classic scripts and modules concurrently.
    request_queue_size = 32


def check_reply_target(page, url, screenshot):
    sent = []
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route(
        "https://cdn.jsdelivr.net/**",
        lambda route: route.fulfill(body="window.marked = {setOptions() {}, parse: text => text};"),
    )
    page.route_web_socket(re.compile(r"/ws\?"), lambda _: None)
    detail_imports = []
    detail_script = re.compile(r"/static/jobs/detail\.js(?:\?|$)")
    page.route(detail_script, lambda route: detail_imports.append(route))

    messages = [
        {"id": 1, "sender": "user", "text": "You have been assigned this Job.", "recipient_identity": "c1-id"},
        {"id": 2, "sender": "user", "text": "Review the changes.", "recipient": "c1"},
        {"id": 3, "sender": "user", "text": "@C1 Already addressed.", "recipient": "c1"},
        {"id": 4, "sender": "user", "text": "Unaddressed update."},
    ]

    def api(route):
        if route.request.method == "POST" and route.request.url.endswith("/api/jobs/42/messages"):
            sent.append(route.request.post_data_json["text"])
        if route.request.method == "GET" and route.request.url.endswith("/api/jobs/42/messages"):
            return route.fulfill(json=messages)
        route.fulfill(json=[] if route.request.url.endswith(("/messages", "/roles")) else {})

    page.route("**/api/**", api)
    with page.expect_request(detail_script):
        page.goto(url, wait_until="domcontentloaded")
    assert detail_imports
    page.evaluate("""() => {
        agentConfig = {
            claude: {label: 'Claude', color: '#da7756'},
            c1: {label: 'c1', color: '#60a5fa'},
            agy: {label: 'Agy', color: '#34d399'},
            unavailable: {label: 'Unavailable', state: 'pending'}
        };
        Hub.emit('jobs', {data: [{id: 42, title: 'Review', status: 'open', messages: [],
            assignment: {assignee_identity_id: 'c1-id', assignee_name: 'c1'}}]});
    }""")
    page.locator("#jobs-toggle").click()
    page.locator("#jobs-list").get_by_role("button", name="Job #42: Review", exact=True).click()
    expect(page.locator("#jobs-conversation-view")).to_be_hidden()
    detail_imports[0].continue_()

    thread = page.locator("#jobs-conv-messages")
    expect(thread.locator(".job-msg-text")).to_have_text([
        "You have been assigned this Job.", "Review the changes.",
        "Already addressed.", "Unaddressed update.",
    ])
    expect(thread.locator(".message-header-recipients")).to_have_text(["c1", "c1", "C1"])
    expect(thread.locator(".job-msg-text .mention")).to_have_count(0)
    page.evaluate("""() => Hub.emit('job', {action: 'message', data: {job_id: 42, message: {
        id: 5, sender: 'user', type: 'suggestion', text: 'Live addressed suggestion.', recipient: 'c1'
    }}})""")
    expect(thread.locator('.job-suggestion .job-msg-text')).to_have_text("Live addressed suggestion.")
    expect(thread.locator('.job-suggestion .message-header-recipients')).to_have_text("c1")

    page.evaluate("""() => {
        const saved = agentConfig;
        try {
            agentConfig = undefined;
            appendJobMessage({
                id: 6, sender: 'user', sender_kind: 'human', recipient_identity: 'unresolved-id',
                text: 'Message before the agent list is available.'
            });
        } finally {
            agentConfig = saved;
        }
    }""")
    expect(thread.locator('[data-msg-id="6"] .job-msg-text')).to_have_text(
        "Message before the agent list is available."
    )
    expect(thread.locator('[data-msg-id="6"] .mention')).to_have_count(0)

    pill = page.locator("#job-reply-target-btn")
    composer = page.locator(".job-message-box")
    draft = composer.locator("textarea")
    menu = page.locator("#job-mention-menu")
    expect(pill).to_contain_text("none")
    expect(composer.locator("#job-reply-target-btn")).to_be_visible()
    assert page.locator("#job-reply-target-clear").count() == 0
    draft.fill("Please review the changes.")
    pill_bounds = pill.bounding_box()
    draft_bounds = draft.bounding_box()
    assert abs(pill_bounds["y"] - draft_bounds["y"]) <= 4
    assert draft_bounds["x"] >= pill_bounds["x"] + pill_bounds["width"]

    offset = 30
    pill.click(position={"x": offset, "y": 9})
    expect(menu).to_be_visible()
    expect(pill).to_have_attribute("aria-expanded", "true")
    pill_bounds = pill.bounding_box()
    bounds = menu.bounding_box()
    assert abs(bounds["x"] - pill_bounds["x"] - offset) <= 2
    assert abs(bounds["y"] + bounds["height"] - pill_bounds["y"] + 4) <= 2
    assert bounds["width"] <= 224
    assert menu.get_by_role("option").all_text_contents() == ["Agy", "c1", "Claude"]
    menu.press("ArrowDown")
    menu.press("Enter")
    expect(pill).to_contain_text("c1")
    expect(draft).to_have_value("Please review the changes.")
    expect(draft).to_be_focused()
    assert not sent

    pill.press("ArrowDown")
    expect(menu.get_by_role("option", name="c1")).to_have_attribute("aria-selected", "true")
    if screenshot:
        panel = page.locator("#jobs-panel").bounding_box()
        top = menu.bounding_box()["y"] - 12
        page.screenshot(path=screenshot, clip={
            "x": panel["x"], "y": top, "width": panel["width"], "height": panel["y"] + panel["height"] - top,
        })
    menu.press("Escape")
    expect(menu).to_be_hidden()
    expect(pill).to_be_focused()
    expect(pill).to_contain_text("c1")
    expect(draft).to_have_value("Please review the changes.")
    pill.click()
    menu.get_by_role("option", name="Claude").click()
    draft.press("Enter")
    expect(draft).to_have_value("")
    assert sent == ["@claude Please review the changes."]

    draft.fill("Review @c")
    expect(menu.get_by_role("option", name="c1")).to_be_visible()
    menu.get_by_role("option", name="c1").click()
    expect(draft).to_have_value("Review @c1 ")
    expect(pill).to_contain_text("Claude")
    assert len(sent) == 1

    page.set_viewport_size({"width": 520, "height": 660})
    pill.click()
    panel_bounds = page.locator("#jobs-panel").bounding_box()
    bounds = menu.bounding_box()
    assert bounds["x"] >= panel_bounds["x"]
    assert bounds["x"] + bounds["width"] <= panel_bounds["x"] + panel_bounds["width"]
    draft.click()
    expect(menu).to_be_hidden()
    check_escape_shortcut(page)
    assert not errors, errors


def check_escape_shortcut(page):
    page.set_viewport_size({"width": 1280, "height": 760})
    conversation = page.locator("#jobs-conversation-view")
    jobs_list = page.locator("#jobs-list")
    job_row = jobs_list.locator('.job-card[data-id="42"] .job-open')
    other_row = jobs_list.locator('.job-card[data-id="43"] .job-open')
    draft = conversation.get_by_role("textbox", name="Job message")
    back = conversation.get_by_role("button", name="Back to Jobs")
    recipient = conversation.locator("#job-reply-target-btn")
    picker = conversation.locator("#job-mention-menu")
    expect(back).to_have_attribute("title", "Back to Jobs (Esc)")
    expect(back.locator("kbd")).to_have_count(0)

    draft.fill("  Draft for Job #42\nSecond line  ")
    recipient.click()
    expect(picker).to_be_visible()
    page.keyboard.press("Escape")
    expect(picker).to_be_hidden()
    expect(conversation).to_be_visible()
    expect(recipient).to_be_focused()
    page.keyboard.press("Escape")
    expect(conversation).to_be_hidden()
    expect(job_row).to_be_focused()

    page.evaluate("""() => Hub.emit('job', {action: 'create',
        data: {id: 43, title: 'Other Job', status: 'open', messages: []}})""")
    other_row.click()
    expect(draft).to_have_value("")
    draft.fill("Draft for Job #43")
    back.click()
    expect(other_row).to_be_focused()
    job_row.press("Enter")
    expect(draft).to_have_value("  Draft for Job #42\nSecond line  ")

    title = conversation.locator("#jobs-conv-title")
    title.click()
    title.locator("input").fill("Discard this title")
    page.keyboard.press("Escape")
    expect(title).to_have_text("Review")
    expect(conversation).to_be_visible()
    first_message = conversation.locator(".job-msg").first
    first_message.hover()
    first_message.get_by_role("button", name="Delete message", exact=True).click()
    expect(first_message.get_by_role("button", name="No")).to_be_visible()
    page.keyboard.press("Escape")
    expect(first_message.get_by_role("button", name="No")).to_have_count(0)
    expect(conversation).to_be_visible()

    page.evaluate("""() => {
        const originalFetch = window.fetch;
        window.fetch = (url, options) => {
            if (url !== '/api/jobs/42/messages' || options?.method !== 'POST') {
                return originalFetch(url, options);
            }
            return new Promise(resolve => {
                window.finishJobTestSend = () => resolve(new Response('{}'));
            });
        };
    }""")
    draft.press("Enter")
    page.keyboard.press("Escape")
    other_row.click()
    expect(draft).to_have_value("Draft for Job #43")
    page.evaluate("window.finishJobTestSend()")
    expect(draft).to_have_value("Draft for Job #43")
    back.click()
    job_row.click()
    expect(draft).to_have_value("")

    page.evaluate("""() => Hub.emit('job', {action: 'update', data: {
        id: 43, title: 'Other Job', status: 'archived', messages: [],
        lifecycle: {core_id: 'core.closed', close_outcome: 'completed', version: 2}
    }})""")
    page.evaluate("openJobFromBreadcrumb(43)")
    reopen = conversation.get_by_role("button", name="Request reopen")
    reopen.click()
    form = conversation.locator("#job-reopen-form")
    expect(form).to_be_visible()
    page.keyboard.press("Escape")
    expect(form).to_be_hidden()
    expect(reopen).to_be_focused()
    expect(conversation).to_be_visible()

    page.keyboard.press("Escape")
    expect(conversation).to_be_hidden()
    page.evaluate("() => { registerJobPresentation('test', {}); }")
    scoping = jobs_list.get_by_role("button", name="Scoping", exact=True)
    scoping.press("Space")
    expect(scoping).to_have_attribute("aria-pressed", "false")
    expect(scoping).to_be_focused()
    page.evaluate("openJobFromBreadcrumb(42)")
    page.keyboard.press("Escape")
    expect(conversation).to_be_hidden()
    expect(job_row).to_have_count(0)
    expect(jobs_list).to_be_focused()


def check_assignment_pills(page, url):
    opened = []
    sent = []
    errors = []
    attachment = {"kind": "file", "name": "notes.txt", "url": "/uploads/notes.txt", "size": 5}
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route(
        "https://cdn.jsdelivr.net/**",
        lambda route: route.fulfill(body="window.marked = {setOptions() {}, parse: text => text};"),
    )
    page.route_web_socket(re.compile(r"/ws\?"), lambda _: None)

    def api(route):
        request = route.request
        job = re.search(r"/api/jobs/(\d+)/messages$", request.url)
        if job and request.method == "GET":
            opened.append(int(job[1]))
            messages = [{"id": 1, "sender": "prime", "text": "Previous reply"}] if job[1] == "42" else []
            return route.fulfill(json=messages)
        if job and request.method == "POST":
            sent.append(request.post_data_json)
            return route.fulfill(json={})
        if request.url.endswith("/api/upload"):
            return route.fulfill(json=attachment)
        route.fulfill(json=[] if request.url.endswith(("/messages", "/roles")) else {})

    page.route("**/api/**", api)
    page.goto(url)
    page.evaluate("""() => {
        agentConfig = { c2: {label: 'Build worker'}, c1: {label: 'Review worker'},
            prime: {label: 'Prime'}, claude: {label: 'Claude'} };
        Hub.emit('jobs', {data: [
            {id: 42, title: 'Both pills', status: 'done', messages: [],
                assignee: 'c2', waiting_on: 'c1', lifecycle: {core_id: 'core.active'}},
            {id: 43, title: 'Human dependency', status: 'done', messages: [],
                waiting_on: 'Derek', lifecycle: {core_id: 'core.active'}}
        ]});
    }""")
    page.locator("#jobs-toggle").click()
    row = page.locator('.job-card[data-id="42"]')
    other_row = page.locator('.job-card[data-id="43"]')
    assigned = row.get_by_role("button", name="Assigned: Build worker")
    waiting = row.get_by_role("button", name="Waiting on: Review worker")
    plain = row.locator(".job-open")
    composer = page.get_by_role("textbox", name="Job message")
    back = page.get_by_role("button", name="Back to Jobs")
    recipient = page.locator("#job-reply-target-name")
    preview = page.locator("#job-attachments .attachment-preview")
    expect(other_row.get_by_text("Waiting on: Derek")).to_be_visible()
    expect(other_row.get_by_text("Waiting for worker")).to_be_visible()
    expect(other_row.get_by_role("button")).to_have_count(1)

    assigned.hover()
    assert "Open Job and mention c2" in assigned.evaluate(
        "(button) => getComputedStyle(button, '::after').content"
    )
    row.locator(".job-status-dot").click()
    expect(composer).to_have_value("@prime start this job")
    expect(recipient).to_have_text("Prime")
    assert opened == [42]
    composer.click()
    composer.fill("Please check with @claude.\nSecond line.")
    page.evaluate("uploadJobImage(new File(['notes'], 'notes.txt'))")
    expect(preview).to_contain_text("notes.txt")
    back.click()

    assigned.click()
    expect(composer).to_be_focused()
    expect(composer).to_have_value("@c2 Please check with @claude.\nSecond line.")
    expect(recipient).to_have_text("Build worker")
    expect(preview).to_have_count(1)
    assert opened == [42, 42]

    back.click()
    expect(plain).to_be_focused()
    page.keyboard.press("Tab")
    expect(assigned).to_be_focused()
    assert "Open Job and mention c2" in assigned.evaluate(
        "(button) => getComputedStyle(button, '::after').content"
    )
    page.keyboard.press("Enter")
    expect(composer).to_have_value("@c2 Please check with @claude.\nSecond line.")
    expect(composer).to_be_focused()
    composer.press("Control+Home")
    page.keyboard.insert_text("Hi. ")
    assert opened == [42, 42, 42]

    back.click()
    other_row.locator(".job-open").click()
    expect(composer).to_have_value("")
    expect(preview).to_have_count(0)
    composer.fill("Other draft")
    back.click()
    waiting.press("Space")
    expect(composer).to_be_focused()
    expect(composer).to_have_value("@c1 Hi. Please check with @claude.\nSecond line.")
    expect(recipient).to_have_text("Review worker")
    expect(preview).to_contain_text("notes.txt")
    assert opened == [42, 42, 42, 43, 42]
    assert not sent

    composer.press("Enter")
    expect(composer).to_have_value("")
    expect(preview).to_have_count(0)
    assert sent[0]["text"] == "@c1 Hi. Please check with @claude.\nSecond line."
    assert sent[0]["attachments"] == [attachment]

    composer.fill("Existing explicit mention: @C2")
    back.click()
    assigned.click()
    expect(composer).to_be_focused()
    expect(composer).to_have_value("Existing explicit mention: @C2")
    back.click()
    waiting.click()
    expect(composer).to_have_value("@c1 Existing explicit mention: @C2")
    expect(composer).to_be_focused()
    assert len(sent) == 1
    composer.press("Enter")
    expect(composer).to_have_value("")
    assert sent[1]["text"] == "@c1 Existing explicit mention: @C2"
    assert not errors, errors


def check_thread_actions(page, url):
    errors = []
    requests = []
    held_history = []
    job = {
        "id": 42, "uid": "job-42", "title": "Action Job", "status": "done",
        "assignee": "c1", "watchdog": {"stalled": True},
    }
    history = [{"id": 1, "sender": "user", "text": "Deleted during load"}]
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("window.__SESSION_TOKEN__ = 'test-session'")
    page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
        body="window.marked = {setOptions() {}, parse: text => text};",
    ))
    page.route_web_socket(re.compile(r"/ws\?"), lambda _: None)

    def api(route):
        request = route.request
        if request.method == "GET" and request.url.endswith("/api/jobs/42/messages"):
            held_history.append(route)
            return
        if request.method == "POST" and request.url.endswith("/api/jobs/42/watchdog/actions"):
            requests.append(request.post_data_json)
            return route.fulfill(json={**job, "watchdog": {"stalled": False, "snoozed_until": 4_102_444_800}})
        if request.method == "PATCH" and request.url.endswith("/api/jobs/42"):
            requests.append(request.post_data_json)
            return route.fulfill(json={**job, **request.post_data_json})
        route.fulfill(json=[] if request.url.endswith(("/messages", "/roles")) else {})

    page.route("**/api/**", api)
    page.goto(url)
    page.evaluate("""job => {
        agentConfig = {c1: {label: 'Worker One'}};
        Hub.emit('jobs', {data: [job]});
    }""", job)
    page.locator("#jobs-toggle").click()
    title = page.locator(".job-open").filter(has_text="Action Job")
    with page.expect_request("**/api/jobs/42/messages"):
        title.press("Enter")
    page.evaluate("""() => {
        Hub.emit('job', {action: 'message_delete', data: {job_id: 42, message_id: 1}});
        Hub.emit('job', {action: 'message', data: {job_id: 42,
            message: {id: 2, sender: 'c1', text: 'Live during load'}}});
    }""")
    held_history[0].fulfill(json=history)
    expect(page.locator(".job-msg-text")).to_have_text(["Live during load"])
    expect(page.locator("#job-reply-target-name")).to_have_text("Worker One")

    snooze = page.get_by_role("button", name="Snooze watchdog")
    snooze.press("Enter")
    duration = page.get_by_role("button", name="15 minutes")
    expect(duration).to_be_focused()
    duration.press("Enter")
    expect(page.locator("#job-watchdog-controls [role=status]")).to_have_text("Watchdog snoozed.")
    expect(page.locator("#job-stalled-indicator")).to_be_hidden()
    expect(page.locator("#job-watchdog-snooze")).to_be_focused()

    state = page.locator("#job-detail-state")
    state.click()
    page.get_by_role("option", name="To Do").click()
    expect(state).to_have_text("To Do")
    assert requests == [{"action": "snooze", "minutes": 15}, {"status": "open"}]
    page.evaluate("() => Hub.emit('jobs', {data: []})")
    expect(page.locator("#jobs-conversation-view")).to_be_hidden()
    expect(page.locator("#jobs-list-view")).to_be_visible()
    expect(title).to_have_count(0)
    assert not errors, errors


def check_job_voice_typing(page, url):
    errors = []
    sent = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script(SPEECH_API)
    page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
        body="window.marked = {setOptions() {}, parse: text => text};",
    ))
    page.route_web_socket(re.compile(r"/ws\?"), lambda _: None)

    def api(route):
        request = route.request
        job_messages = re.search(r"/api/jobs/(\d+)/messages$", request.url)
        if job_messages and request.method == "POST":
            sent.append((int(job_messages[1]), request.post_data_json["text"]))
        route.fulfill(json=[] if request.method == "GET" and
                      request.url.endswith(("/messages", "/roles")) else {})

    page.route("**/api/**", api)
    page.goto(url)
    page.evaluate("""() => {
        agentConfig = {};
        Hub.emit('jobs', {data: [
            {id: 42, title: 'First voice Job', status: 'open', messages: []},
            {id: 43, title: 'Second voice Job', status: 'open', messages: []}
        ]});
    }""")
    panel_toggle = page.locator("#jobs-toggle")
    conversation = page.locator("#jobs-conversation-view")
    channel_draft = page.locator("#input")
    channel_mic = page.locator("#mic")
    draft = conversation.get_by_role("textbox", name="Job message")
    job_mic = conversation.get_by_role("button", name=re.compile("Voice typing", re.I))
    back = conversation.get_by_role("button", name="Back to Jobs")
    first_job = page.get_by_role("button", name="Job #42: First voice Job", exact=True)
    second_job = page.get_by_role("button", name="Job #43: Second voice Job", exact=True)

    channel_draft.fill("Channel draft")
    channel_mic.click()
    speech(page, "channel speech")
    expect(channel_draft).to_have_value("Channel draft channel speech")

    panel_toggle.click()
    first_job.click()
    draft.fill("First draft")
    expect(job_mic).to_be_visible(timeout=3000)
    expect(job_mic).to_have_attribute("title", "Voice typing (local speech-to-text)")
    job_mic.click()
    expect(job_mic).to_have_attribute("title", "Stop voice typing")
    expect(draft).to_be_focused()
    expect(channel_mic).to_have_attribute("aria-pressed", "false")
    expect(job_mic).to_have_attribute("aria-pressed", "true")
    first_run = page.evaluate("speech.runs.length - 1")
    speech(page, "first speech")
    expect(draft).to_have_value("First draft first speech")
    expect(channel_draft).to_have_value("Channel draft channel speech")

    back.click()
    second_job.click()
    draft.fill("Second draft")
    expect(job_mic).to_have_attribute("aria-pressed", "false")
    job_mic.click()
    expect(job_mic).to_have_attribute("aria-pressed", "true")
    run_count = page.evaluate("speech.runs.length")
    speech(page, "late from first Job", index=first_run)
    page.evaluate("index => speech.runs[index].end()", first_run)
    expect(draft).to_have_value("Second draft")
    expect(channel_draft).to_have_value("Channel draft channel speech")
    expect(job_mic).to_have_attribute("aria-pressed", "true")
    assert page.evaluate("speech.runs.length") == run_count
    speech(page, "second speech")
    expect(draft).to_have_value("Second draft second speech")

    panel_toggle.click()
    speech(page, "late while hidden")
    panel_toggle.click()
    second_job.click()
    expect(job_mic).to_have_attribute("aria-pressed", "false")
    expect(draft).to_have_value("Second draft second speech")
    back.click()
    first_job.click()
    expect(draft).to_have_value("First draft first speech")
    draft.press("Enter")
    expect(draft).to_have_value("")
    assert sent == [(42, "First draft first speech")]

    channel_mic.click()
    speech(page, "more channel speech")
    expect(channel_draft).to_have_value("Channel draft channel speech more channel speech")
    expect(draft).to_have_value("")
    assert not errors, errors


def check_recipient_color_override(page, url):
    """The Job recipient menu and pill use the same colour override as the agent pills."""
    page.route("https://cdn.jsdelivr.net/**",
               lambda route: route.fulfill(body="window.marked = {setOptions() {}, parse: text => text};"))
    page.route_web_socket(re.compile(r"/ws\\?"), lambda _: None)
    page.route("**/api/**", lambda route: route.fulfill(
        json=[] if route.request.url.endswith(("/messages", "/roles")) else {},
    ))
    page.goto(url)
    page.evaluate("""() => {
        agentConfig = {codex: {label: 'Codex', color: '#10a37f'}, agy: {label: 'Agy', color: '#00bfa5'}};
        colorOverrides = {codex: '#ff00aa'};
        Hub.emit('jobs', {data: [{id: 42, title: 'Colors', status: 'open', messages: []}]});
    }""")
    page.locator("#jobs-toggle").click()
    page.get_by_role("button", name="Job #42: Colors", exact=True).click()
    pill = page.locator("#job-reply-target-btn")
    menu = page.locator("#job-mention-menu")
    pill.click()
    expect(menu.get_by_role("option", name="Codex", exact=True).locator(".mention-dot")).to_have_css(
        "background-color", "rgb(255, 0, 170)")
    expect(menu.get_by_role("option", name="Agy", exact=True).locator(".mention-dot")).to_have_css(
        "background-color", "rgb(0, 191, 165)")
    menu.get_by_role("option", name="Codex", exact=True).click()
    assert pill.evaluate("el => el.style.getPropertyValue('--agent-color')") == "#ff00aa"


def check_recipient_colors(page, url, screenshot_dir):
    agents = {
        "agy": {"label": "Agy", "color": "#00bfa5"},
        "claude": {"label": "Claude", "color": "#da7756"},
        "codex": {"label": "Codex", "color": "#10a37f"},
        "a1": {"label": "a1", "color": "#129dba"},
        "a5": {"label": "a5", "color": "#1312ba"},
        "a7": {"label": "a7", "color": "#5912ba"},
        "uncolored": {"label": "No color"},
    }
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    page.route("https://cdn.jsdelivr.net/**",
               lambda route: route.fulfill(body="window.marked = {setOptions() {}, parse: text => text};"))
    page.route_web_socket(re.compile(r"/ws\\?"), lambda _: None)
    page.route("**/api/**", lambda route: route.fulfill(
        json=[] if route.request.url.endswith(("/messages", "/roles")) else {},
    ))
    page.goto(url)
    page.evaluate("""agents => {
        agentConfig = agents;
        Hub.emit('jobs', {data: [
            {id: 42, title: 'Colors', status: 'open', messages: []},
            {id: 43, title: 'No recipient', status: 'open', messages: []}
        ]});
    }""", agents)
    page.locator("#jobs-toggle").click()
    page.get_by_role("button", name="Job #42: Colors", exact=True).click()

    composer = page.locator(".job-message-box")
    pill = composer.locator("#job-reply-target-btn")
    dot = pill.locator(".job-reply-target-dot")
    prefix = pill.locator(".job-reply-target-prefix")
    menu = page.locator("#job-mention-menu")
    if screenshot_dir:
        screenshot_dir.mkdir(parents=True, exist_ok=True)

    def assert_css(element, property_name, value):
        expected = element.evaluate("""(element, [propertyName, value]) => {
            const probe = document.createElement('span');
            element.append(probe);
            probe.style.setProperty(propertyName, value);
            const expected = getComputedStyle(probe).getPropertyValue(propertyName);
            probe.remove();
            return expected;
        }""", [property_name, value])
        expect(element).to_have_css(property_name, expected)

    for name, agent in [*agents.items(), ("none", {"label": "none"})]:
        label = agent["label"]
        if name == "none":
            page.get_by_role("button", name="Back to Jobs").click()
            page.get_by_role("button", name="Job #43: No recipient", exact=True).click()
        else:
            pill.click()
            menu.get_by_role("option", name=label, exact=True).click()
        expect(pill.locator(".job-reply-target-name")).to_have_text(label)
        expect(pill).to_have_attribute("aria-expanded", "false")
        tooltip = "Choose reply target" if name == "none" else f"Choose reply target (currently {label})"
        expect(pill).to_have_attribute("title", tooltip)
        color = agent.get("color", "var(--accent)")
        assert pill.evaluate("(element) => element.style.getPropertyValue('--agent-color')") == agent.get("color", "")
        assert_css(pill, "color", "var(--text)")
        assert_css(prefix, "color", "color-mix(in srgb, var(--text) 72%, var(--text-dim))")
        if name == "none":
            expect(dot).to_be_hidden()
        else:
            assert_css(dot, "background-color", color)

        page.mouse.move(0, 0)
        for state in ("rest", "hover", "focus"):
            if state == "hover":
                pill.hover()
            elif state == "focus":
                page.mouse.move(0, 0)
                pill.press("ArrowDown")
                expect(menu).to_be_visible()
                menu.press("Escape")
                expect(menu).to_be_hidden()
                expect(pill).to_be_focused()
                assert_css(pill, "outline-color", f"color-mix(in srgb, {color} 85%, #fff)")
                expect(pill).to_have_css("outline-width", "2px")
                expect(pill).to_have_css("outline-offset", "2px")

            if name == "none":
                border = "color-mix(in srgb, var(--text-dim) 40%, var(--border))"
                fill = "color-mix(in srgb, var(--text-dim) 8%, var(--white-02))"
            else:
                border_amount, fill_amount = (72, 26) if state == "hover" else (55, 18)
                border = f"color-mix(in srgb, {color} {border_amount}%, var(--border))"
                fill = f"color-mix(in srgb, {color} {fill_amount}%, var(--bg-input))"
            assert_css(pill, "border-top-color", border)
            assert_css(pill, "background-color", fill)
            if screenshot_dir:
                bounds = composer.bounding_box()
                bounds["width"] = min(bounds["width"], 205)
                page.screenshot(path=screenshot_dir / f"{name}-{state}.png", clip=bounds)

    composer.get_by_role("textbox").press("Tab")
    expected = page.evaluate("() => getJobRecipientOptions()[0]")
    expect(pill.locator(".job-reply-target-name")).to_have_text(expected["label"])
    assert_css(dot, "background-color", expected["color"])
    assert not errors, errors


def check_job_message_toolbar(page, url, screenshots):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("""(() => {
        window.__SESSION_TOKEN__ = 'fixture-token';
        const clipboard = [];
        window.toolbarClipboard = clipboard;
        Object.defineProperty(navigator, 'clipboard', { value: {
            async write(items) {
                if (window.failToolbarCopy) throw new Error('Clipboard unavailable');
                const [item] = items;
                clipboard.push(await (await item.getType('text/plain')).text());
            },
            async writeText() { throw new Error('Clipboard unavailable'); }
        }});
        document.execCommand = () => false;
    })()""")
    page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
        body="window.marked = {setOptions() {}, parse: text => text};",
    ))
    page.route_web_socket(re.compile(r"/ws\?"), lambda _: None)
    jobs = [
        {"id": 42, "uid": "first-job", "title": "First thread", "status": "done"},
        {"id": 43, "uid": "second-job", "title": "Second thread", "status": "done"},
    ]
    messages = {
        42: [
            {"id": 0, "sender": "claude", "text": "**First message**", "time": "10:14"},
            {"id": 1, "sender": "agy", "type": "suggestion", "text": "Suggestion", "time": "10:15"},
        ],
        43: [{"id": 0, "sender": "codex", "text": "**Second message**", "time": "10:16"}],
    }
    pin_calls = []
    delete_calls = []
    pending_delete = []
    reject_reply = [True]

    def api(route):
        path = route.request.url.split("?", 1)[0]
        match = re.search(r"/api/jobs/(\d+)/messages(?:/(\d+)(/pin)?)?$", path)
        if match:
            job_id, msg_id, is_pin = match.groups()
            job_id = int(job_id)
            if msg_id is None and route.request.method == "GET":
                return route.fulfill(json=messages[job_id])
            if msg_id is None and route.request.method == "POST" and reject_reply:
                reject_reply.clear()
                return route.fulfill(status=409, json={"error": "unavailable"})
            if is_pin:
                body = route.request.post_data_json
                pin_calls.append((job_id, int(msg_id), body))
                messages[job_id][int(msg_id)]["pin_state"] = body["state"]
                return route.fulfill(json={
                    "job_id": job_id, "job_uid": body["job_uid"], "message_id": int(msg_id), "state": body["state"],
                })
            if route.request.method == "DELETE":
                delete_calls.append((job_id, int(msg_id)))
                pending_delete.append(route)
                return
        route.fulfill(json=[] if path.endswith(("/messages", "/roles", "/todos")) else {})

    def capture(state):
        if screenshots:
            page.locator("#jobs-panel").screenshot(path=screenshots / f"{state}.png")

    page.route("**/api/**", api)
    page.goto(url, wait_until="domcontentloaded")
    page.evaluate("""jobs => {
        appendMessage({id: 0, sender: 'user', text: 'Channel message', channel: 'general'});
        appendMessage({id: 1, sender: 'user', text: 'Channel decision', type: 'decision',
            channel: 'general', metadata: {choices: ['Accept', 'Dismiss']}});
        Hub.emit('jobs', {data: jobs});
    }""", jobs)

    channel_bubble = page.locator('.message[data-id="0"] .chat-bubble')
    channel_bubble.hover()
    channel_copy = channel_bubble.get_by_role("button", name="Copy message")
    channel_copy.click()
    expect(channel_copy).to_have_class(re.compile(r"\bcopied\b"))
    assert page.evaluate("toolbarClipboard") == ["Channel message"]

    page.locator("#jobs-toggle").click()
    panel = page.locator("#jobs-panel")
    back = panel.locator(".jobs-back-btn")
    first = panel.get_by_role("button", name="Job #42: First thread", exact=True)
    second = panel.get_by_role("button", name="Job #43: Second thread", exact=True)
    row = panel.locator('.job-msg[data-msg-id="0"]')
    suggestion = panel.locator(".job-suggestion")
    channel = page.locator('.message[data-id="0"]')
    channel_decision = page.locator('.message[data-id="1"] .decision-choice')
    composer = panel.locator("#jobs-conv-input-text")
    strip = row.locator(".todo-strip")
    resize_grip = panel.locator(".side-panel-grip")
    sender = row.locator(".job-msg-sender")

    def check_pin_strip(token):
        bounds = strip.bounding_box()
        grip = resize_grip.bounding_box()
        assert bounds["width"] == 3
        assert bounds["x"] >= grip["x"] + grip["width"]
        assert bounds["x"] + bounds["width"] < sender.bounding_box()["x"]
        expected = strip.evaluate("""(element, token) => {
            const probe = document.createElement('span');
            probe.style.color = token;
            element.appendChild(probe);
            const color = getComputedStyle(probe).color;
            probe.remove();
            return color;
        }""", token)
        expect(strip).to_have_css("background-color", expected)

    actions = row.get_by_role("group", name="Message actions")
    copy = actions.get_by_role("button", name="Copy message")
    pin = actions.locator(".todo-hint")
    reply = actions.get_by_role("button", name="Reply")
    delete = actions.get_by_role("button", name="Delete message")

    first.click()
    expect(row).to_contain_text("First message")
    expect(suggestion.get_by_role("button", name="Accept", exact=True)).to_be_visible()
    expect(suggestion.get_by_role("button", name="Dismiss", exact=True)).to_be_visible()
    expect(channel_decision).to_have_text(["Accept", "Dismiss"])
    page.mouse.move(5, 5)
    expect(actions).to_have_css("opacity", "0")
    row.hover()
    expect(actions).to_have_css("opacity", "1")
    expect(actions.locator('button')).to_have_count(4)
    expect(pin).to_have_attribute("title", "Pin message")
    capture("toolbar-hover")

    copy.click()
    expect(copy).to_have_class(re.compile(r"\bcopied\b"))
    assert page.evaluate("toolbarClipboard") == ["Channel message", "**First message**"]
    capture("copied")
    expect(copy).not_to_have_class(re.compile(r"\bcopied\b"), timeout=2500)
    page.evaluate("window.failToolbarCopy = true")
    copy.click()
    expect(page.get_by_text("Could not copy message.", exact=True)).to_be_visible()

    pin.click()
    expect(pin).to_have_attribute("title", "Mark pinned message done")
    expect(row).to_have_class(re.compile(r"\bjob-msg-pin-todo\b"))
    pin.focus()
    page.keyboard.press("Tab")
    page.keyboard.press("Shift+Tab")
    expect(pin).to_have_css("outline-width", "2px")
    check_pin_strip("var(--accent)")
    capture("pinned-focus")
    pin.click()
    expect(pin).to_have_attribute("title", "Unpin message")
    expect(row).to_have_css("opacity", "0.6")
    check_pin_strip("var(--online)")
    capture("pinned-done")
    back.click()
    second.click()
    expect(row).to_contain_text("Second message")
    expect(pin).to_have_attribute("title", "Pin message")
    assert not channel.evaluate("element => element.classList.contains('msg-todo')")
    back.click()
    first.click()
    expect(pin).to_have_attribute("title", "Unpin message")
    row.hover()
    pin.click()
    expect(pin).to_have_attribute("title", "Pin message")
    assert pin_calls == [
        (42, 0, {"job_uid": "first-job", "state": state}) for state in ("todo", "done", None)
    ]

    page.evaluate("""() => Hub.emit('job', {action: 'message_pin', data: {
        job_id: 42, job_uid: 'stale', message_id: 0, state: 'todo'
    }})""")
    expect(pin).to_have_attribute("title", "Pin message")
    page.evaluate("""() => Hub.emit('job', {action: 'message_pin', data: {
        job_id: 42, job_uid: 'first-job', message_id: 0, state: 'todo'
    }})""")
    expect(pin).to_have_attribute("title", "Mark pinned message done")

    row.hover()
    reply.click()
    assert not errors, errors
    expect(composer).to_be_focused()
    preview = panel.locator(".job-message-reply")
    expect(preview).to_have_text("Replying to claude: First message×")
    expect(page.locator("#reply-preview")).to_be_hidden()
    capture("reply-preview")
    page.evaluate("() => openJobConversation(43)")
    expect(row).to_contain_text("Second message")
    expect(preview).to_be_hidden()
    back.click()
    first.click()
    expect(preview).to_be_hidden()
    row.hover()
    reply.click()
    preview.get_by_role("button", name="Cancel reply").click()
    expect(preview).to_be_hidden()

    row.hover()
    reply.click()
    composer.fill("Sent from this Job")
    panel.locator("#job-send").click()
    expect(panel.locator(".job-reply-error")).to_have_text("Cannot reply: original message is unavailable.")
    expect(composer).to_have_value("Sent from this Job")
    expect(preview).to_be_visible()
    with page.expect_request(lambda request:
            request.method == "POST" and request.url.endswith("/api/jobs/42/messages")) as sent:
        panel.locator("#job-send").click()
    assert sent.value.post_data_json["text"] == "Sent from this Job"
    assert sent.value.post_data_json["reply_to"] == 0
    assert sent.value.post_data_json["reply_job_uid"] == "first-job"
    expect(preview).to_be_hidden()
    expect(composer).to_have_value("")

    page.evaluate("""() => Hub.emit('job', {action: 'message', data: {job_id: 42,
        message: {id: 2, sender: 'user', text: 'linked', reply_to: 0}}})""")
    quote = panel.locator(".job-reply-quote")
    expect(quote).to_contain_text("First message")
    quote.click()
    expect(row).to_be_focused()
    page.evaluate("""() => Hub.emit('job', {action: 'message', data: {job_id: 42,
        message: {id: 3, sender: 'user', text: 'nested', reply_to: 2}}})""")
    page.evaluate("""() => Hub.emit('job', {action: 'message_delete', data: {job_id: 42, message_id: 2}})""")
    expect(panel.locator(".job-reply-unavailable")).to_have_text("Original message unavailable")
    row.hover()
    delete.click()
    expect(actions.get_by_text("Delete?", exact=True)).to_be_visible()
    capture("delete-confirmation")
    actions.get_by_role("button", name="No", exact=True).click()
    expect(delete).to_be_focused()
    delete.click()
    page.keyboard.press("Escape")
    expect(delete).to_be_focused()
    delete.click()
    expect(actions.get_by_text("Delete?", exact=True)).to_be_hidden(timeout=5000)
    assert not delete_calls

    delete.click()
    with page.expect_request(lambda request: request.method == "DELETE") as request:
        actions.get_by_role("button", name="Yes", exact=True).click()
    assert request.value.url.endswith("/api/jobs/42/messages/0")
    back.click()
    second.click()
    expect(row).to_contain_text("Second message")
    with page.expect_response(lambda response: response.request.method == "DELETE") as response:
        pending_delete.pop().fulfill(json={"ok": True, "job_id": 42, "message_id": 0})
    response.value.finished()
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    expect(row).to_be_visible()
    expect(row).not_to_have_class(re.compile(r"\bjob-msg-removing\b"))
    assert delete_calls == [(42, 0)]
    expect(channel).to_contain_text("Channel message")
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshot")
    parser.add_argument("--color-screenshots", type=Path)
    parser.add_argument("--toolbar-screenshots", type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    server = JobBrowserServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(root)))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"),
            )
            page = browser.new_page(viewport={"width": 1280, "height": 760}, reduced_motion="reduce")
            url = f"http://127.0.0.1:{server.server_port}/static/index.html"
            check_reply_target(page, url, args.screenshot)
            check_assignment_pills(browser.new_page(viewport={"width": 1280, "height": 760}), url)
            check_thread_actions(browser.new_page(viewport={"width": 1280, "height": 760}), url)
            check_job_voice_typing(browser.new_page(viewport={"width": 1280, "height": 900}), url)
            check_recipient_colors(
                browser.new_page(viewport={"width": 1280, "height": 760}, reduced_motion="reduce"),
                url, args.color_screenshots,
            )
            check_recipient_color_override(browser.new_page(viewport={"width": 1280, "height": 760}), url)
            check_job_message_toolbar(
                browser.new_page(viewport={"width": 1280, "height": 900}, color_scheme="dark"),
                url, args.toolbar_screenshots,
            )
            browser.close()
        print("PASS: Job recipient picker, reply routing, Escape navigation, drafts and focus")
        print("PASS: Job assignment pills, keyboard and pointer activation, attachments and outgoing mentions")
        print("PASS: Job history/live reconciliation, watchdog and status actions, and reconnect snapshot")
        print("PASS: Job voice typing, draft isolation, stale events, and channel dictation")
        print("PASS: Job recipient colors, hover and focus, neutral and accent fallbacks, and keyboard updates")
        print("PASS: Job message toolbar, clipboard, pin scope, reply context and delayed deletion")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
