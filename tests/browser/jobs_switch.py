"""Headless Jobs switch acceptance. No live server, accounts or uploads."""
import argparse
import json
import os
from functools import partial
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from chat_composer import FixtureServer
from chat_timeline import message, send
from side_panels import QuietHandler, mock_chat_routes


def check(page, url, initial_off, screenshots):
    sockets, errors, writes, frames = [], [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("window.__SESSION_TOKEN__='fixture-token'")
    settings = dict(username="Reviewer", channels=["general", "work"],
                    ui_prefs={"sidebar_mode": "sidebar"})
    jobs = [dict(id=70, uid="fixture-70", title="Restore checklist",
                 channel="general", status="done")]

    def configure(enabled):
        data = settings.copy()
        if enabled is not None:
            data["jobs_enabled"] = enabled
        send(sockets[-1], "settings", data=data)

    def connect(socket):
        sockets.append(socket)
        socket.on_message(lambda frame: frames.append(json.loads(frame)))
    def seed():
        assert not errors, errors
        page.wait_for_function("() => !!window.chatComposer?.mentions && !!window.Sessions")
        socket = sockets[-1]
        configure(False if initial_off else None)
        send(socket, "history", messages=[
            message(1, "Where is the restore checklist?"),
            message(2, "Checklist", "job_proposal",
                    metadata=dict(title="Restore checklist", status="accepted", job_id=70)),
            message(3, "Review today?", "decision", metadata={"choices": ["Yes", "Tomorrow"]}),
        ])
        send(socket, "history_complete", has_more={})

    def record(request):
        if request.method not in ("GET", "HEAD"):
            writes.append(request.url)

    def capture(name):
        if screenshots:
            page.screenshot(path=screenshots / f"{page.viewport_size['width']}-{name}.png")

    def off():
        for selector in ("#jobs-toggle", "#jobs-badge", "#jobs-panel", ".job-filter-trigger",
                         "#channel-sidebar [data-job-id]"):
            expect(page.locator(selector + ":visible")).to_have_count(0)

    mock_chat_routes(page, connect)
    page.route("**/api/inbox", lambda route: route.fulfill(json=[]))
    page.on("request", record)
    page.route("**/api/upload", lambda route: route.fulfill(json={
        "name": "restore.txt", "url": "/uploads/restore.txt", "kind": "file", "size": 6}))
    page.route("**/api/jobs/70/messages", lambda route: route.fulfill(json=[
        dict(id=7, sender="fixture", text="Existing Job history", time="12:00")]))
    page.goto(url)
    page.evaluate("async () => { await jobsBoardReady; await jobDetailReady; }")
    seed()
    page.evaluate("applyAgentConfig({fixture: {label: 'Fixture', color: '#60a5fa'}})")
    send(sockets[-1], "jobs", data=jobs)
    composer = page.locator("#input")
    link = page.locator("#message-2").get_by_text("Job #70", exact=False).last
    expect(link).to_be_visible()
    composer.fill("@fixture Channel draft")
    reply = "@fixture Verified the restore"
    if initial_off:
        off()
        assert "Unavailable" in link.evaluate(
            "el => el.textContent + getComputedStyle(el, '::after').content")
        capture("off")
        with page.expect_request("**/api/messages/3/resolve_decision") as decision:
            page.get_by_role("button", name="Yes", exact=True).click()
        assert decision.value.post_data_json == {"choice": "Yes"}
        link.click()
    else:
        expect(page.locator('#channel-sidebar [data-job-id="70"]')).to_be_visible()
        page.locator('#channel-sidebar [data-job-id="70"]').click()
        expect(page.locator("#job-destination")).to_contain_text("#70")
        composer.fill(reply)
        page.evaluate("() => uploadJobImage(new File(['sample'], 'restore.txt'))")
        expect(page.locator("#job-attachments")).to_contain_text("restore.txt")
        configure(False)

    notice = page.get_by_text("Jobs is off in this room", exact=True)
    expect(notice).to_be_visible()
    off()
    if initial_off:
        expect(page.locator("#jobs-off-draft")).to_be_hidden()
        expect(page.locator("#jobs-copy")).to_be_hidden()
    else:
        expect(page.get_by_text(reply, exact=True)).to_be_visible()
        expect(page.locator("#jobs-off-files")).to_contain_text("restore.txt")
        # A queued send handler must not post the now-paused reply.
        page.evaluate("() => window.sendJobMessage()")
        copy = page.get_by_role("button", name="Copy text")
        page.evaluate("""Object.defineProperty(navigator, 'clipboard', {
            value: {writeText: async text => { window.fixtureCopy = text; }}
        }); void 0""")
        copy.click()
        assert page.evaluate("window.fixtureCopy") == reply
    capture("stale" if initial_off else "held")
    expect(page.locator("#chat-composer")).to_be_hidden()
    expect(page.locator("#jobs-off-id")).to_have_text("Job #70")
    back = page.get_by_role("button", name="Return to #general")
    expect(back).to_be_in_viewport()
    readable = back.evaluate("el => getComputedStyle(el).color !== getComputedStyle(el).backgroundColor")
    back.click()
    expect(notice).to_be_hidden()
    expect(composer).to_have_value("@fixture Channel draft")
    expect(page.locator("#attachments")).to_be_empty()
    if initial_off:
        composer.fill("@fixture Ordinary chat")
        composer.press("Enter")
        expect(composer).not_to_have_value("@fixture Ordinary chat")
    configure(True)
    send(sockets[-1], "jobs", data=jobs)
    row = page.locator('#channel-sidebar [data-job-id="70"]')
    row.click()
    expect(page.locator("#job-destination")).to_contain_text("#70")
    expect(page.get_by_text("Existing Job history", exact=True)).to_be_visible()
    expect(composer).to_have_value("" if initial_off else reply)
    if not initial_off:
        expect(page.locator("#job-attachments")).to_contain_text("restore.txt")
        capture("restored")
        # Also resume in place without first returning to the channel.
        configure(False)
        expect(notice).to_be_visible()
        configure(True)
        send(sockets[-1], "jobs", data=jobs)
        expect(notice).to_be_hidden()
        expect(composer).to_have_value(reply)
        expect(page.locator("#job-attachments")).to_contain_text("restore.txt")
    if initial_off:
        # A bookmarked URL must work even when the server sends no Jobs list.
        page.goto(url + "?job=70")
        seed()
        expect(notice).to_be_visible()
        expect(page.locator("#jobs-off-id")).to_have_text("Job #70")
        expect(page.locator("#jobs-off-draft")).to_be_hidden()
        off()
        capture("bookmark")
        back.click()
        expect(composer).to_be_visible()
        expect(composer).to_have_value("")
    assert not [url for url in writes if "/api/jobs/" in url or "/api/chat" in url], writes
    assert not any(reply in str(frame) or "Channel draft" in str(frame) for frame in frames)
    messages = [frame for frame in frames if frame.get("type") == "message"]
    assert [item["text"] for item in messages] == (["@fixture Ordinary chat"] if initial_off else [])
    if messages:
        assert messages[0]["channel"] == "general" and not messages[0]["attachments"]
    assert not errors, errors
    return readable


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    args = parser.parse_args()
    handler = partial(QuietHandler, directory=str(args.root.resolve()))
    with FixtureServer(("127.0.0.1", 0), handler) as server, sync_playwright() as pw:
        Thread(target=server.serve_forever, daemon=True).start()
        browser = pw.chromium.launch(headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"))
        unreadable = []
        try:
            for width in (1200, 650):
                for initial_off in (False, True):
                    page = browser.new_page(viewport={"width": width, "height": 800})
                    page.set_default_timeout(5000)
                    url = f"http://127.0.0.1:{server.server_port}/static/index.html"
                    readable = check(page, url, initial_off, args.screenshots)
                    page.close()
                    if not readable:
                        unreadable.append((width, initial_off))
            assert not unreadable, f"Return label matches its background: {unreadable}"
            print("PASS: Jobs off and recovery at both widths")
        finally:
            browser.close()
            server.shutdown()
