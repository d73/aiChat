"""Exercise main Job detail isolation against isolated WebSocket and HTTP fixtures."""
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
    frames = []

    def connect(socket):
        sockets.append(socket)
        socket.on_message(lambda frame: frames.append(json.loads(frame)))
        socket.send(json.dumps({"type": "settings", "data": {
            "username": "Reviewer", "channels": ["general", "work"],
            "ui_prefs": {"sidebar_mode": "sidebar", "channel_attention": "highlight"},
        }}))
        socket.send(json.dumps({"type": "history_complete", "has_more": {}}))

    mock_chat_routes(page, connect)
    posts, uploads, delayed = [], [], []
    jobs = [{"id": n, "uid": f"job-{n}", "title": f"Thread {n}", "channel": "general",
             "status": "done"} for n in (41, 42)]


    def messages(route):
        if route.request.method == "POST":
            posts.append((route.request.url, route.request.post_data_json))
            delayed.append(route)
        else:
            job_id = route.request.url.split("/")[-2]
            route.fulfill(json=[{"id": 6, "sender": "Reviewer", "recipient": "codex",
                                 "text": "Directed request", "time": "11:59"},
                                {"id": 7, "sender": "old-name", "sender_identity": "claude-id",
                                 "text": f"Thread {job_id} message", "time": "12:00"}])

    page.route("**/api/jobs/*/messages", messages)
    page.route("**/api/upload", lambda route: uploads.append(route))
    page.goto(url)
    side = page.locator("#channel-sidebar")
    expect(side).to_be_visible()
    page.evaluate("""async jobs => {
        await jobDetailReady;
        await jobsBoardReady;
        applyAgentConfig({claude: {identity_id: 'claude-id', label: 'Claude', color: '#60a5fa'}, codex: {label: 'Codex', color: '#ffaabb'}});
        for (let id = 1; id < 50; id++) {
            appendMessage({id, sender: 'claude', text: 'Channel text ' + id, channel: 'general'});
        }
        Hub.emit('jobs', {data: jobs});
        startReply(7);
    }""", jobs)
    channel = page.locator("#input")
    channel.fill("channel draft")
    page.evaluate("document.getElementById('timeline').scrollTop = 130")
    before = page.locator("#timeline").evaluate("el => el.scrollTop")
    assert before > 0
    first = side.locator('[data-job-id="41"]')
    second = side.locator('[data-job-id="42"]')
    first.click()
    expect(page.locator("#main-job-view #jobs-conversation-view")).to_be_visible()
    expect(page.locator("#jobs-panel #jobs-conversation-view")).to_have_count(0)
    back = page.locator(".jobs-back-btn")
    expect(back).to_have_accessible_name("Back to #general")
    composer = channel
    expect(composer).to_be_visible()
    expect(page.locator("#job-destination")).to_have_text("Replying in Job #41")
    page.locator("#recipient-trigger").click()
    expect(page.locator("#recipient-picker")).to_be_visible()
    page.locator('#recipient-picker [data-agent="codex"]').click()
    expect(composer).to_have_value("@codex ")
    page.locator("#recipient-trigger").click()
    expect(page.locator("#chat-composer #job-waiting-toggle")).to_have_count(0)
    expect(page.locator("#reply-preview")).to_be_hidden()
    composer.fill("Job A draft")
    with page.expect_request("**/api/upload"):
        page.evaluate("() => { void uploadJobImage(new File(['sample'], 'draft.txt')); }")
    second.click()
    row = page.locator('.job-msg[data-msg-id="7"]')
    expect(row).to_contain_text("Thread 42 message")
    uploads.pop().fulfill(json={"name": "draft.txt", "url": "/uploads/draft.txt", "kind": "file", "size": 6})
    expect(page.locator("#send")).to_be_disabled()
    expect(page.locator("#job-attachments")).to_be_empty()
    own = page.locator('.job-msg[data-msg-id="6"]')
    composer.fill("Keep my draft")
    own.hover()
    own.get_by_role("button", name="Reply", exact=True).click()
    expect(composer).to_have_value("@codex Keep my draft")
    expect(page.locator(".job-message-reply")).to_contain_text("Replying to Reviewer: Directed request")
    composer.fill("@codex Job B draft")
    row.hover()
    row.get_by_role("button", name="Reply", exact=True).click()
    expect(composer).to_have_value("@claude Job B draft")
    expect(page.locator(".job-message-reply")).to_contain_text("Thread 42 message")
    page.keyboard.press("Escape")
    expect(composer).to_have_value("")
    page.keyboard.press("Escape")
    composer.fill("@claude Job B draft")
    expect(page.locator(".job-message-reply")).to_be_hidden()
    expect(composer).to_be_visible()
    row.hover()
    row.get_by_role("button", name="Reply", exact=True).click()
    with page.expect_request("**/api/jobs/42/messages"):
        page.locator("#send").click()
    first.click()
    expect(row).to_contain_text("Thread 41 message")
    delayed.pop().fulfill(json={"ok": True})
    assert len(posts) == 1 and posts[0][0].endswith("/api/jobs/42/messages")
    body = posts[0][1]
    assert body["reply_to"] == 7 and body["reply_job_uid"] == "job-42"
    assert body["attachments"] == [] and body["text"] == "@claude Job B draft"
    expect(composer).to_have_value("Job A draft")
    expect(page.locator("#job-attachments")).to_contain_text("draft.txt")
    expect(page.locator(".job-message-reply")).to_be_hidden()
    back.click()
    expect(channel).to_be_visible()
    expect(channel).to_have_value("channel draft")
    expect(page.locator("#reply-preview")).to_contain_text("Channel text 7")
    expect(page.locator("#attachments")).to_be_empty()
    expect(first).to_be_focused()
    assert abs(page.locator("#timeline").evaluate("el => el.scrollTop") - before) < 2
    first.click()
    expect(composer).to_have_value("Job A draft")
    side.locator('.channel-sidebar-row[data-channel="general"]').click()
    expect(channel).to_be_visible()
    expect(channel).to_have_value("channel draft")
    jobs[0]["waiting_on"] = "Reviewer"
    page.evaluate("jobs => Hub.emit('jobs', {data: jobs})", jobs)
    page.locator("#settings-toggle").click()
    page.locator('[data-section="layout"] summary').click()
    send_key = page.locator("#setting-send-key")
    newline = page.locator("#setting-newline-key")
    expect(send_key).to_have_value("Enter")
    newline.select_option("Enter")
    expect(send_key).to_have_value("Shift+Enter")
    send_key.select_option("custom")
    page.keyboard.press("Escape")
    expect(send_key).to_be_focused()
    expect(send_key).to_have_value("Shift+Enter")
    send_key.select_option("custom")
    page.keyboard.press("Control+Alt+Enter")
    expect(send_key).to_have_value("Ctrl+Alt+Enter")
    expect(page.locator("#send")).to_have_attribute("data-hint", "Send (Ctrl+Alt+Enter)")
    page.locator('[data-section="alerts"] summary').click()
    color = page.locator("#setting-attention-color")
    color.fill("#000033")
    color.dispatch_event("change")
    expect(side.locator(".sidebar-job-operator")).to_have_css("color", "rgb(255, 255, 255)")
    page.locator("#setting-attention-color-reset").click()
    expect(color).to_have_value("#fbbf24")
    expect(side.locator(".sidebar-job-operator")).to_have_css("color", "rgb(0, 0, 0)")
    page.locator("#settings-toggle").click()
    channel.fill("abc")
    channel.evaluate("el => el.setSelectionRange(1, 2)")
    channel.press("Enter")
    expect(channel).to_have_value("a\nc")
    channel.press("Control+Enter")
    expect(channel).to_have_value("a\nc")
    channel.fill("@claude abc")
    channel.press("Control+Alt+Enter")
    expect(channel).to_have_value("@claude ")
    page.wait_for_function("!_dirtyUiPrefs.size")
    saved = [frame["data"]["ui_prefs"] for frame in frames
             if frame.get("type") == "update_settings" and "ui_prefs" in frame["data"]]
    assert any(prefs.get("composer_shortcuts") == "Ctrl+Alt+Enter|Enter"
               and prefs.get("attention_color") == "#fbbf24" for prefs in saved), saved
    page.evaluate("""applyUiPrefs({composer_shortcuts: 'Alt+Enter|Ctrl+Shift+Enter',
        attention_color: '#112233', sidebar_mode: 'sidebar'})""")
    expect(send_key).to_have_value("Alt+Enter")
    expect(newline).to_have_value("Ctrl+Shift+Enter")
    expect(color).to_have_value("#112233")
    channel.fill("line")
    channel.press("Control+Shift+Enter")
    expect(channel).to_have_value("line\n")
    channel.dispatch_event("keydown", {"key": "Enter", "altKey": True, "isComposing": True})
    expect(channel).to_have_value("line\n")
    channel.fill("@claude line")
    channel.press("Alt+Enter")
    expect(channel).to_have_value("@claude ")
    page.locator("#sidebar-show-jobs").click()
    page.locator('#jobs-list .job-card[data-id="42"]').get_by_role("button", name="Job #42: Thread 42").click()
    expect(page.locator("#job-destination")).to_have_text("Replying in Job #42")
    expect(row).to_contain_text("Thread 42 message")
    row.hover()
    row.get_by_role("button", name="Reply", exact=True).click()
    expect(composer).to_have_value("@claude ")
    page.keyboard.press("Escape")
    page.keyboard.press("Escape")
    expect(page.locator("#recipient-trigger")).to_be_visible()
    page.locator("#recipient-trigger").click()
    page.locator('#recipient-picker [data-agent="claude"]').click()
    page.locator("#recipient-trigger").click()
    expect(composer).to_have_value("@claude ")
    composer.press("End")
    composer.press_sequentially("Job")
    composer.press("Control+Shift+Enter")
    expect(composer).to_have_value("@claude Job\n")
    assert len(posts) == 1
    with page.expect_request("**/api/jobs/42/messages"):
        composer.press("Alt+Enter")
    delayed.pop().fulfill(json={"ok": True})
    expect(composer).to_have_value("")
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
    print("PASS: main Job drafts, matching IDs, delayed upload and send, channel return")
