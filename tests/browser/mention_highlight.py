"""Exercise the Mention alerts setting through both bubble renderers in Chromium."""

import argparse
import json
import os
import re
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from websockets.sync.client import connect

from agent_pill_order import free_ports, server
from side_panel_restore import mock_markdown
from side_panels import QuietHandler, mock_chat_routes


TOOLTIP = "Highlight messages that directly mention you. Synced across browsers."
STORAGE_KEY = "dchatroom-mention-alerts"


def message(id_, text, sender="Claude"):
    return {
        "id": id_, "type": "chat", "text": text, "sender": sender,
        "channel": "general", "time": "17:12:00",
    }


def check_highlights(page, url, screenshots):
    sockets = []
    preferences = {}
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    job = {"id": 42, "title": "Release review", "status": "open", "messages": []}
    job_history = [
        {k: v for k, v in message(10, "Could you review the changes, @DEREK?").items() if k != "type"},
        message(11, "@all the build is ready."),
    ]

    def connect(socket):
        sockets.append(socket)
        def update(raw):
            frame = json.loads(raw)
            mode = frame.get("data", {}).get("ui_prefs", {}).get("mention_alerts")
            if mode is not None:
                preferences["mention_alerts"] = mode
                socket.send(json.dumps({
                    "type": "settings", "data": {"ui_prefs": preferences},
                    "typography_request_id": frame["typography_request_id"],
                }))

        socket.on_message(update)
        socket.send(json.dumps({"type": "settings", "data": {"username": "Derek", "ui_prefs": preferences}}))
        socket.send(json.dumps({"type": "jobs", "data": [job]}))
        socket.send(json.dumps({"type": "history", "messages": [
            message(1, "@Derek please review the release notes."),
            message(2, "@all the review is scheduled."),
            message(3, "@Derek this is my own note.", sender="DEREK"),
            message(4, "@Derek-bot is running the checks."),
        ]}))
        socket.send(json.dumps({"type": "history_complete", "has_more": {}}))

    def send(kind, data, **fields):
        sockets[-1].send(json.dumps({"type": kind, "data": data, **fields}))

    mock_chat_routes(page, connect)
    page.route("**/api/jobs/42/messages", lambda route: route.fulfill(json=job_history))
    page.add_init_script("""(() => {
        const key = 'dchatroom-mention-alerts';
        if (localStorage.getItem(key) === null) localStorage.setItem(key, 'browser');
        window.sounds = [];
        window.notificationCalls = 0;
        window.Notification = class {
            static permission = 'denied';
            static requestPermission() { window.notificationCalls++; }
            constructor() { window.notificationCalls++; }
        };
        window.Audio = class {
            constructor(url) { this.url = url; }
            play() { window.sounds.push(this.url); return Promise.resolve(); }
        };
        document.hasFocus = () => false;
    })();""")
    page.goto(url)
    page.wait_for_function("soundEnabled")
    root = page.locator("html")
    before_title = page.title()
    settings_toggle = page.locator("#settings-toggle")
    jobs_toggle = page.locator("#jobs-toggle")
    mention = page.get_by_role("combobox", name="Mention alerts")
    chat = page.locator("#message-1 .chat-bubble")
    job_bubble = page.locator("#jobs-conv-messages .job-msg[data-msg-id='10']")

    def open_settings():
        if settings_toggle.get_attribute("aria-expanded") != "true":
            settings_toggle.click()
        alerts = page.locator('[data-section="alerts"]')
        if alerts.get_attribute("open") is None:
            alerts.locator("summary").click()

    def open_job():
        jobs_toggle.click()
        card = page.locator(f'#jobs-list .job-card[data-id="{job["id"]}"]')
        card.get_by_role("button", name=job["title"]).click()

    def storage():
        return page.evaluate("localStorage.getItem('dchatroom-mention-alerts')")

    def expect_direct_mention(bubble, direct=True):
        expect(bubble).to_be_visible()
        if direct:
            expect(bubble).to_have_class(re.compile(r"(?:^|\s)direct-mention(?:\s|$)"))
        else:
            expect(bubble).not_to_have_class(re.compile(r"(?:^|\s)direct-mention(?:\s|$)"))
        expect(bubble.locator('[role="img"][aria-label="Directly mentions you"]')).to_have_count(0)

    def expect_mode(mode):
        expect(mention).to_have_value(mode)
        expect(root).to_have_attribute("data-mention-alerts", mode)
        assert storage() == mode

    def dimensions(bubble):
        return bubble.evaluate("el => { const {width, height} = el.getBoundingClientRect(); return [width, height]; }")

    open_settings()
    expect(mention).to_have_value("highlight")
    expect(mention).to_be_enabled()
    assert mention.locator("option").all_text_contents() == ["Off", "Highlight"]
    expect(mention).to_have_attribute("title", TOOLTIP)
    expect(mention.locator("..")).to_have_attribute("title", TOOLTIP)
    expect(page.get_by_text("Highlight messages that directly mention you.", exact=False)).to_have_count(0)
    page.wait_for_function("localStorage.getItem('dchatroom-mention-alerts') === 'highlight'")
    expect_direct_mention(chat)
    for id_ in (2, 3, 4):
        expect_direct_mention(page.locator(f"#message-{id_} .chat-bubble"), direct=False)

    mention.press("Home")
    expect_mode("off")
    expect_direct_mention(chat)
    expect(chat).to_have_css("box-shadow", "none")
    settings_toggle.click()
    open_settings()
    expect_mode("off")
    page.reload()
    page.wait_for_function("soundEnabled")
    open_settings()
    expect_mode("off")
    open_job()
    expect_direct_mention(job_bubble)
    assert job_bubble.evaluate("el => getComputedStyle(el, '::before').content") == "none"
    assert page.evaluate("sounds") == []

    send("message", message(5, "Main chat live: @Derek"))
    job_history.append(message(12, "Job live: @Derek"))
    send("job", {"job_id": job["id"], "message": job_history[-1]}, action="message")
    expect(page.locator("#message-5")).to_be_visible()
    live_job = page.locator("#jobs-conv-messages .job-msg[data-msg-id='12']")
    expect(live_job).to_be_visible()
    expect_direct_mention(live_job)
    assert len(page.evaluate("sounds")) == 2

    main_live = page.locator("#message-5 .chat-bubble")
    mentions = (chat, main_live, job_bubble, live_job)
    before = [dimensions(bubble) for bubble in mentions]
    open_settings()
    mention.press("End")
    expect_mode("highlight")
    expect_direct_mention(chat)
    expect_direct_mention(page.locator("#message-5 .chat-bubble"))
    settings_toggle.click()
    open_settings()
    expect_mode("highlight")
    open_job()
    expect_direct_mention(job_bubble)
    expect_direct_mention(live_job)
    assert [dimensions(bubble) for bubble in mentions] == before

    send("message", message(6, "Main chat with Highlight enabled: @Derek"))
    expect_direct_mention(page.locator("#message-6 .chat-bubble"))
    job_history.append(message(13, "Job with Highlight enabled: @Derek"))
    send("job", {"job_id": job["id"], "message": job_history[-1]}, action="message")
    expect_direct_mention(page.locator("#jobs-conv-messages .job-msg[data-msg-id='13']"))
    assert len(page.evaluate("sounds")) == 4
    send("settings", {"ui_prefs": {"sounds": {"default": "none"}}})
    send("message", message(7, "Main chat with sound set to Silent: @Derek"))
    expect_direct_mention(page.locator("#message-7 .chat-bubble"))
    assert len(page.evaluate("sounds")) == 4
    assert page.evaluate("notificationCalls") == 0
    assert page.title() == before_title

    for theme, accent in (("dark", "rgb(245, 158, 11)"), ("light", "rgb(217, 119, 6)")):
        send("settings", {"theme_mode": theme})
        expect(root).to_have_attribute("data-theme", theme)
        shadow = f"{accent} 0px 0px 0px 1.5px inset"
        for bubble in (chat, main_live):
            expect(bubble).to_have_css("box-shadow", shadow)
        for bubble in (job_bubble, live_job):
            assert bubble.evaluate("el => getComputedStyle(el, '::before').boxShadow") == shadow
        expect(page.locator("#message-2 .chat-bubble")).to_have_css("box-shadow", "none")
        ordinary_job = page.locator("#jobs-conv-messages .job-msg[data-msg-id='11']")
        assert ordinary_job.evaluate("el => getComputedStyle(el, '::before').content") == "none"
        if screenshots:
            job_bubble.hover()
            page.screenshot(path=screenshots / f"mention-bubbles-{theme}.png", animations="disabled", scale="css")
            open_settings()
            page.screenshot(path=screenshots / f"mention-settings-{theme}.png", animations="disabled", scale="css")
            open_job()

    send("settings", {"username": "Reviewer"})
    expect_direct_mention(chat, direct=False)
    expect_direct_mention(job_bubble, direct=False)
    send("settings", {"username": "Derek"})
    expect_direct_mention(chat)
    expect_direct_mention(job_bubble)

    page.reload()
    page.wait_for_function("soundEnabled")
    open_settings()
    expect_mode("highlight")
    expect_direct_mention(chat)
    assert page.evaluate("sounds") == []
    assert page.evaluate("notificationCalls") == 0
    assert not errors, errors


def check_non_operator_writes(page, attempts, expected):
    with connect(page.evaluate("ws.url"), additional_headers={"X-Agent-Token": "fixture"}) as socket:
        for index, (preferences, seed) in enumerate(attempts):
            request_id = f"non-operator-mention-alerts-{index}"
            socket.send(json.dumps({
                "type": "update_settings",
                "data": {"ui_prefs": preferences},
                "typography_request_id": request_id,
                "seed_mention_alerts": seed,
            }))
            for _ in range(30):
                reply = json.loads(socket.recv(timeout=5))
                if reply.get("typography_request_id") == request_id:
                    assert reply["type"] == "settings"
                    actual = reply["data"]["ui_prefs"].get("mention_alerts")
                    assert actual == expected, (preferences, seed, expected, actual)
                    break
            else:
                raise AssertionError(f"No settings acknowledgement for {request_id}")


def check_room_preference(browser, directory):
    path = directory / "data" / "settings.json"
    path.parent.mkdir()
    initial_prefs = {"channel_attention": "highlight"}
    path.write_text(json.dumps({"ui_prefs": initial_prefs}), encoding="utf-8")
    first = browser.new_page()
    second = browser.new_page()
    first.add_init_script(
        f"if (location.protocol === 'http:') localStorage.setItem({json.dumps(STORAGE_KEY)}, 'highlight')"
    )
    errors = []
    for page in (first, second):
        mock_markdown(page)
        page.on("pageerror", lambda error: errors.append(str(error)))

    def expect_mode(page, mode):
        expect(page.get_by_role("combobox", name="Mention alerts", include_hidden=True)).to_have_value(mode)
        expect(page.locator("html")).to_have_attribute("data-mention-alerts", mode)
        page.wait_for_function(
            "([key, value]) => localStorage.getItem(key) === value", arg=[STORAGE_KEY, mode]
        )

    with server(directory, free_ports()) as url:
        second.goto(url)
        second.wait_for_function("_serverUiPrefs.channel_attention === 'highlight'")
        expect(second.locator("html")).to_have_attribute("data-mention-alerts", "off")
        assert second.evaluate("key => localStorage.getItem(key)", STORAGE_KEY) is None
        check_non_operator_writes(second, [
            ({"mention_alerts": "off"}, True),
            ({**initial_prefs, "mention_alerts": "off"}, False),
        ], expected=None)
        assert json.loads(path.read_text(encoding="utf-8"))["ui_prefs"] == initial_prefs

        first.goto(url)
        first.wait_for_function("_serverUiPrefs.mention_alerts === 'highlight'")
        expect_mode(first, "highlight")
        assert json.loads(path.read_text(encoding="utf-8"))["ui_prefs"] == {
            **initial_prefs, "mention_alerts": "highlight",
        }
        expect_mode(second, "highlight")
        second.reload()
        expect_mode(second, "highlight")
        check_non_operator_writes(second, [
            ({"mention_alerts": "off"}, False),
            ({**initial_prefs, "mention_alerts": "off"}, False),
        ], expected="highlight")
        assert json.loads(path.read_text(encoding="utf-8"))["ui_prefs"] == {
            **initial_prefs, "mention_alerts": "highlight",
        }

        # A second browser can change the room to Off and the first updates in place.
        second.locator("#settings-toggle").click()
        second.locator('[data-section="alerts"] summary').click()
        second.get_by_role("combobox", name="Mention alerts").select_option("off")
        expect_mode(first, "off")

        # An old client writes another preference with no Mention alerts key.
        # A late legacy migration also cannot replace the saved Off choice.
        late_seed = second.evaluate("""() => new Promise(resolve => {
            const requestId = 'late-seed-test';
            function receive(event) {
                const frame = JSON.parse(event.data);
                if (frame.typography_request_id !== requestId) return;
                ws.removeEventListener('message', receive);
                resolve(frame.data.ui_prefs.mention_alerts);
            }
            ws.addEventListener('message', receive);
            ws.send(JSON.stringify({
                type: 'update_settings', data: {ui_prefs: {channel_attention: 'flash'}},
            }));
            ws.send(JSON.stringify({
                type: 'update_settings', data: {ui_prefs: {mention_alerts: 'highlight'}},
                typography_request_id: requestId, seed_mention_alerts: true,
            }));
        })""")
        assert late_seed == "off"
        first.wait_for_function("_serverUiPrefs.channel_attention === 'flash'")
        second.wait_for_function("_serverUiPrefs.channel_attention === 'flash'")
        expect_mode(first, "off")
        expect_mode(second, "off")
        assert json.loads(path.read_text(encoding="utf-8"))["ui_prefs"] == {
            "channel_attention": "flash", "mention_alerts": "off",
        }
        first.goto("about:blank")
        second.goto("about:blank")

    # Restart the same disposable room on a different port. One profile starts
    # with a conflicting cached choice while the other has no cache for this origin.
    with server(directory, free_ports()) as url:
        for page in (first, second):
            page.goto(url)
            expect_mode(page, "off")
            page.wait_for_function("_serverUiPrefs.mention_alerts === 'off'")
    first.close()
    second.close()
    assert not errors, errors


def check_first_save_failure(browser, directory):
    path = directory / "data" / "settings.json"
    path.parent.mkdir()
    initial_prefs = {"channel_attention": "highlight"}
    path.write_text(json.dumps({"ui_prefs": initial_prefs}), encoding="utf-8")
    first = browser.new_page()
    second = browser.new_page()
    for page in (first, second):
        mock_markdown(page)

    with server(directory, free_ports()) as url:
        for page in (first, second):
            page.goto(url)
            page.wait_for_function("_serverUiPrefs.channel_attention === 'highlight'")
        first.locator("#settings-toggle").click()
        first.locator('[data-section="alerts"] summary').click()
        select = first.get_by_role("combobox", name="Mention alerts")
        backup = path.with_suffix(".backup")
        path.rename(backup)
        path.mkdir()
        try:
            select.select_option("highlight")
            first.wait_for_function("pendingMentionAlerts === undefined")
            expect(select).to_have_value("off")
            expect(first.locator("html")).to_have_attribute("data-mention-alerts", "off")
            expect(second.locator("html")).to_have_attribute("data-mention-alerts", "off")
            assert first.evaluate("key => localStorage.getItem(key)", STORAGE_KEY) is None
        finally:
            path.rmdir()
            backup.rename(path)

        select.select_option("highlight")
        expect(second.locator("html")).to_have_attribute("data-mention-alerts", "highlight")
        expect(select).to_have_value("highlight")
        assert json.loads(path.read_text(encoding="utf-8"))["ui_prefs"] == {
            **initial_prefs, "mention_alerts": "highlight",
        }
        first.goto("about:blank")
        second.goto("about:blank")
    first.close()
    second.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parents[2]
    static_server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    Thread(target=static_server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=os.environ.get("DCHATROOM_TEST_BROWSER"),
            )
            page = browser.new_page(
                viewport={"width": 1280, "height": 840}, reduced_motion="reduce",
            )
            check_highlights(page, f"http://127.0.0.1:{static_server.server_port}/static/index.html", args.screenshots)
            page.close()
            with TemporaryDirectory(prefix="job206-", dir=root) as folder:
                check_room_preference(browser, Path(folder))
            with TemporaryDirectory(prefix="job206-", dir=root) as folder:
                check_first_save_failure(browser, Path(folder))
            browser.close()
        print("PASS: Mention highlights, sound, legacy migration, cross-profile sync, old-client writes, operator permissions, first-save rollback, retry, and restart on a new port")
    finally:
        static_server.shutdown()
        static_server.server_close()


if __name__ == "__main__":
    main()
