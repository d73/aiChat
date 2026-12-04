"""Verify the System activity view with fixture history and WebSocket events."""

import argparse
from datetime import datetime, timezone
import json
import re
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import time

from playwright.sync_api import expect, sync_playwright

from chat_timeline import message, send
from side_panels import QuietHandler


def activity(msg_id, category, action, text, **links):
    return message(
        msg_id, text, "system", sender="system", channel="system",
        system_event={"category": category, "action": action, "actor": "server", **links},
    )


def verify_sidebar_lock(page, sidebar):
    panel = page.locator("#channel-sidebar")
    system = sidebar.get_by_role("button", name="#system, read-only")
    general = sidebar.locator('[data-channel="general"]')
    unread = system.locator(".channel-sidebar-row-unread")
    expect(system).to_have_attribute("title", "#system is read-only")
    expect(system.locator(".system-lock svg")).to_have_attribute("aria-hidden", "true")

    def lock_position():
        return system.evaluate("""row => {
            const label = row.querySelector('.channel-sidebar-row-label');
            const general = row.previousElementSibling.querySelector('.channel-sidebar-row-label');
            const badge = row.querySelector('.channel-sidebar-row-unread');
            const lock = row.querySelector('.system-lock');
            const style = getComputedStyle(row);
            const labelBox = label.getBoundingClientRect();
            const lockBox = lock.getBoundingClientRect();
            const badgeBox = badge?.getBoundingClientRect();
            const labelText = document.createRange();
            labelText.selectNodeContents(label);
            return {
                left: lockBox.left,
                aligned: labelBox.left === general.getBoundingClientRect().left,
                atRight: Math.abs(row.getBoundingClientRect().right - lockBox.right
                    - parseFloat(style.paddingRight) - parseFloat(style.borderRightWidth)) < 1,
                fits: labelText.getBoundingClientRect().width <= labelBox.width && lockBox.width > 0
                    && (badgeBox ? labelBox.right <= badgeBox.left && badgeBox.right <= lockBox.left
                        : labelBox.right <= lockBox.left),
            };
        }""")

    page.set_viewport_size({"width": 1100, "height": 700})
    page.evaluate("document.fonts.ready.then(() => true)")
    for width in (220, 140):
        panel.evaluate("(el, width) => { el.style.width = `${width}px`; }", width)
        assert panel.evaluate("el => el.offsetWidth") == width
        expect(system).not_to_have_attribute("aria-current", "true")
        expect(unread).to_have_count(0)
        idle = lock_position()
        assert idle["aligned"] and idle["atRight"] and idle["fits"], idle

        # Inject the shared count state to exercise the layout with the widest badge.
        page.evaluate("window.channelUnread.system = 100; window.renderChannelTabs()")
        expect(unread).to_have_text("99+")
        with_unread = lock_position()
        assert with_unread == idle, (width, with_unread, idle)

        system.click()
        expect(system).to_have_attribute("aria-current", "true")
        expect(unread).to_have_count(0)
        active = lock_position()
        assert active == idle, (width, active, idle)
        general.click()


def verify(page, url, marked):
    sockets, frames, errors = [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("localStorage.setItem('dchatroom-channel-attention', 'highlight')")
    page.route("https://cdn.jsdelivr.net/npm/marked/**", lambda route: route.fulfill(
        body=marked, content_type="application/javascript",
    ))
    page.route("**/api/**", lambda route: route.fulfill(json=[]))
    page.route("**/sounds/**", lambda route: route.fulfill(status=204))

    legacy = message(11, '@user **older chat**', channel="system", metadata={"system_event": {"category": "agents"}})
    initial = [
        message(8, "General history"),
        message(0, "A real decision", "decision", channel="ops", timestamp=int(time()), metadata={"choices": ["Yes", "No"]}),
        activity(10, "server", "ready", "Server ready <literal>"),
        legacy,
        activity(12, "jobs", "watchdog_nudge", "Watchdog nudged a Job", job_id=42),
        activity(13, "decision_mail", "sent", "Decision emailed", decision_id=0, channel="ops"),
    ]
    earlier = activity(7, "jobs", "watchdog_nudge", "Earlier Job activity", job_id=10)
    settings = {
        "channels": ["zeta", "system", "ops", "general"],
        "archived_channels": ["system", "general"],
        "channel_activity": {"system": 10},
    }

    def connect(socket):
        sockets.append(socket)

        def handle(frame):
            event = json.loads(frame)
            frames.append(event)
            if event["type"] == "load_earlier":
                send(socket, "history_earlier", channel="system", has_more=False, messages=[earlier])

        socket.on_message(handle)
        send(socket, "settings", data=settings)
        send(socket, "history", messages=initial)
        send(socket, "history_complete", has_more={"system": True})

    page.route_web_socket(re.compile(r"/ws\?"), connect)
    page.goto(url)
    topbar = page.locator("#channel-tabs")
    sidebar = page.locator("#channel-sidebar-list")
    system = topbar.get_by_role("button", name="#system, read-only")
    expect(system).to_be_visible()
    expect(page.locator("#message-8")).to_be_visible()
    for surface in (topbar, sidebar):
        order = surface.locator("button[data-channel]").evaluate_all("nodes => nodes.map(el => el.dataset.channel)")
        assert order == ["general", "system", "ops", "zeta"], order
        expect(surface.locator('[data-channel="system"] + .system-channel-divider')).to_have_count(1)
        expect(surface.locator('[data-channel="system"] .system-lock svg')).to_have_count(1)
        expect(surface.locator('[data-channel="system"].needs-you, [data-channel="system"] button')).to_have_count(0)
    expect(system.locator(".system-lock + .channel-tab-label")).to_be_visible()

    system.focus()
    page.keyboard.press("Enter")
    expect(system).to_be_focused()
    expect(system).to_have_attribute("aria-current", "true")
    readonly = page.locator("#system-readonly-note")
    expect(readonly).to_contain_text("#system is read-only")
    expect(readonly).to_be_visible()
    expect(page.get_by_role("textbox", name="Message", exact=True)).to_have_count(0)
    expect(page.locator("#message-8")).to_be_hidden()
    expect(page.locator("#message-10 .system-event-category")).to_have_text("Server")
    expect(page.locator("#message-10 .system-event-outcome")).to_have_text("Server ready <literal>")
    expect(page.locator("#message-11 .system-event-category")).to_have_count(0)
    expect(page.locator("#message-11 strong")).to_have_text("older chat")
    expect(page.locator("#messages [data-channel=system] .msg-actions")).to_have_count(0)
    page.evaluate("document.getElementById('input').value = 'must stay unsent'; window.sendMessage()")
    assert not any(frame["type"] == "message" for frame in frames)

    filters = page.get_by_role("group", name="Activity categories")
    expect(filters.get_by_role("button")).to_have_count(8)
    expect(filters.get_by_role("button", name="All", exact=True)).to_have_attribute("aria-pressed", "true")
    jobs = filters.get_by_role("button", name="Jobs", exact=True)
    jobs.focus()
    page.keyboard.press("Space")
    expect(jobs).to_be_focused()
    expect(jobs).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#message-12")).to_be_visible()
    expect(page.locator("#message-11, #message-10, #message-13").filter(visible=True)).to_have_count(0)
    page.get_by_role("button", name="Load earlier messages").click()
    expect(page.locator("#message-7")).to_contain_text("Earlier Job activity")
    assert any(frame["type"] == "load_earlier" and frame["before_id"] == 10 for frame in frames)

    changed = {**initial[4], "text": "Watchdog updated the Job"}
    initial[4] = changed
    send(sockets[0], "message_update", message=changed)
    expect(page.locator("#message-12")).to_contain_text("Watchdog updated the Job")
    job_link = page.get_by_role("link", name="Job #42")
    expect(job_link).to_have_attribute("href", "/?job=42")
    page.evaluate("window.openJobFromBreadcrumb = id => { window.openedSystemJob = id; }")
    job_link.press("Enter")
    assert page.evaluate("window.openedSystemJob") == 42

    page.evaluate("window.setChannelSidebarMode('sidebar')")
    page.set_viewport_size({"width": 390, "height": 680})
    expect(sidebar.get_by_role("button", name="#system, read-only")).to_be_visible()
    expect(topbar).to_be_hidden()
    expect(filters).to_be_visible()
    expect(readonly).to_be_visible()
    assert filters.evaluate("el => el.scrollWidth <= el.clientWidth")
    sockets[0].close(code=1012, reason="fixture reconnect")
    expect(page.get_by_role("status").filter(has_text="Reconnected to dChatroom.")).to_be_visible(timeout=8000)
    expect(jobs).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#message-12")).to_contain_text("Watchdog updated the Job")
    expect(page.locator("#message-11")).to_be_hidden()
    page.reload()
    expect(readonly).to_be_visible()
    expect(filters.get_by_role("button", name="All", exact=True)).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#message-11")).to_contain_text("older chat")

    page.get_by_role("button", name="Decision #0").press("Enter")
    expect(page.locator("#message-0")).to_have_class(re.compile(r"\bhighlight\b"))
    editor = page.get_by_role("textbox", name="Message", exact=True)
    expect(editor).to_be_visible()
    editor.fill("Ordinary channel still sends")
    editor.press("Enter")
    page.wait_for_function("document.getElementById('input').value === ''")
    assert any(frame["type"] == "message" and frame["channel"] == "ops" for frame in frames)
    assert not any(frame["type"] == "message" and frame["channel"] == "system" for frame in frames)
    verify_sidebar_lock(page, sidebar)
    assert not errors, errors
    print("PASS: top tabs, sidebar lock at 220px and 140px, read-only activity, filters, paging, and ordinary posting")


def verify_registration_groups(page, url, marked):
    sockets, requests, errors = [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("localStorage.setItem('dchatroom-channel', 'system')")
    page.route("https://cdn.jsdelivr.net/npm/marked/**", lambda route: route.fulfill(
        body=marked, content_type="application/javascript",
    ))
    page.route("**/api/**", lambda route: route.fulfill(json=[]))
    page.route("**/sounds/**", lambda route: route.fulfill(status=204))

    midnight = int(datetime(2025, 12, 2, tzinfo=timezone.utc).timestamp())

    def at(row, offset):
        stamp = midnight + offset
        return {**row, "timestamp": stamp, "time": datetime.fromtimestamp(stamp, timezone.utc).strftime("%H:%M:%S")}

    def registration(msg_id, offset, **fields):
        return at(activity(msg_id, "agents", "registered", "Agent registered.", **fields), offset)

    historical = [registration(20, 1), registration(21, 11)]
    literal_id = "<b>" + "long-public-id-" * 12 + "</b>"
    spoof = at(message(
        25, "Agent registered.", channel="system",
        system_event={"category": "agents", "action": "registered", "agent": "spoof"},
    ), 31)
    initial = historical + [
        at(activity(22, "server", "unexpected_exit", "Server warning"), 12),
        registration(23, 20, agent=literal_id),
        message(1000, "General chatter interleaved with the System history"),
        registration(24, 30, agent="first-ten-seconds"),
        spoof,
        registration(26, 32, agent="single"),
        at(activity(27, "channels", "archived", "Channel archived"), 33),
        registration(28, 40, agent="split-start"),
        registration(29, 50),
        registration(30, 51, agent="next-window"),
        registration(31, 52, agent="next-window-second"),
        at(activity(32, "agents", "reconnected", "Agents reconnected."), 53),
        registration(33, 86_399, agent="before-midnight"),
        registration(34, 86_400, agent="after-midnight"),
    ]
    # The previous day's pair stops at midnight. The final paged event starts
    # the next window one second earlier, moving its old last entry outside it.
    earlier = [registration(15, -2), registration(16, -1), registration(17, 0)]

    def connect(socket):
        sockets.append(socket)

        def handle(frame):
            event = json.loads(frame)
            if event["type"] == "load_earlier":
                requests.append(event)
                send(socket, "history_earlier", channel="system", has_more=False, messages=earlier)

        socket.on_message(handle)
        send(socket, "settings", data={"channels": ["general", "system"], "archived_channels": ["system"]})
        send(socket, "history", messages=initial)
        send(socket, "history_complete", has_more={"system": True})

    page.route_web_socket(re.compile(r"/ws\?"), connect)
    page.goto(url)
    groups = page.locator(".system-registration-group")
    expect(groups).to_have_count(4)
    history_group = groups.filter(has=page.locator("#message-20"))
    historical_toggle = history_group.get_by_role("button", name="Agents registered 2")
    expect(historical_toggle).to_have_attribute("title", "Show 2 events")
    expect(history_group.locator(".system-registration-range")).to_have_attribute("aria-label", "00:00:01 to 00:00:11")
    expect(history_group.locator(".system-registration-agents")).to_be_hidden()
    expect(history_group.locator("#message-21")).to_be_hidden()
    historical_toggle.press("Enter")
    expect(historical_toggle).to_be_focused()
    expect(historical_toggle).to_have_attribute("aria-expanded", "true")
    expect(historical_toggle).to_have_attribute("title", "Hide 2 events")
    expect(history_group.get_by_role("listitem")).to_have_count(2)
    expect(history_group.locator("#message-20")).to_have_text(re.compile("00:00:01.*Agent registered", re.S))
    historical_toggle.press("Space")
    expect(historical_toggle).to_be_focused()
    expect(historical_toggle).to_have_attribute("aria-expanded", "false")

    named = groups.filter(has=page.locator("#message-23"))
    expect(named.locator(".system-registration-agents")).to_have_text(f"· {literal_id}, first-ten-seconds")
    expect(named.locator(".system-registration-agents b")).to_have_count(0)
    expect(groups.filter(has=page.locator("#message-28")).locator(".system-registration-agents")).to_have_text("· split-start")
    expect(groups.filter(has=page.locator("#message-30")).locator(".system-registration-agents")).to_have_text(
        "· next-window, next-window-second",
    )
    for msg_id in (22, 25, 26, 27, 32, 33, 34):
        expect(page.locator(f"#messages > #message-{msg_id}")).to_be_visible()

    page.set_viewport_size({"width": 390, "height": 680})
    widths = named.evaluate("""row => [row, ...row.querySelectorAll('*')].map(el =>
        [el.className, el.clientWidth, el.scrollWidth, getComputedStyle(el).overflowWrap])""")
    assert widths[0][2] <= widths[0][1], widths
    page.evaluate("window.scrollToMessage(24, {instant: true})")
    expect(named.get_by_role("button")).to_have_attribute("aria-expanded", "true")
    expect(named.locator("#message-24")).to_have_class(re.compile(r"\bhighlight\b"))
    expect(named.locator("#message-23 .system-registration-agent")).to_have_text(literal_id)
    assert named.evaluate("el => el.scrollWidth <= el.clientWidth")
    page.emulate_media(reduced_motion="reduce")
    assert named.locator("button svg").evaluate("el => getComputedStyle(el).transitionDuration") == "0s"

    filters = page.get_by_role("group", name="Activity categories")
    filters.get_by_role("button", name="Server", exact=True).click()
    expect(groups.filter(visible=True)).to_have_count(0)
    expect(page.locator("#messages > .date-divider[data-channel=system]").filter(visible=True)).to_have_count(1)
    send(sockets[0], "message", data=registration(35, 86_405, agent="live"))
    expect(groups).to_have_count(5)
    expect(groups.filter(visible=True)).to_have_count(0)
    filters.get_by_role("button", name="Agents", exact=True).click()
    live = groups.filter(has=page.locator("#message-35"))
    live_toggle = live.get_by_role("button")
    live_toggle.press("Enter")
    send(sockets[0], "message", data=registration(36, 86_410, agent="live-last"))
    expect(live.locator(".system-registration-agents")).to_have_text("· after-midnight, live, live-last")
    expect(live_toggle).to_be_focused()
    expect(live_toggle).to_have_attribute("aria-expanded", "true")
    expect(live.get_by_role("listitem")).to_have_count(3)

    historical_toggle.press("Enter")
    page.get_by_role("button", name="Load earlier messages").click()
    expect(groups).to_have_count(6)
    assert requests[0]["before_id"] == 20
    expect(history_group.locator(".system-registration-list .message")).to_have_count(2)
    assert history_group.locator(".system-registration-list .message").evaluate_all(
        "rows => rows.map(row => Number(row.dataset.id))",
    ) == [17, 20]
    expect(page.locator("#messages > #message-21")).to_be_visible()
    expect(history_group.get_by_role("button")).to_have_attribute("aria-expanded", "true")
    assert not errors, errors
    print("PASS: registration boundaries, history merge, live updates, filters, navigation, keyboard, and narrow wrapping")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--browser", type=Path, required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    marked = (root / "tests/fixtures/marked-12.0.2.min.js").read_bytes()
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with TemporaryDirectory(prefix="system-channel-", dir=args.scratch) as profile, sync_playwright() as pw:
            browser = pw.chromium.launch_persistent_context(
                profile, executable_path=args.browser, headless=True, viewport={"width": 1100, "height": 700},
                timezone_id="UTC",
            )
            try:
                verify(browser.pages[0], f"http://127.0.0.1:{server.server_port}/static/index.html", marked)
                verify_registration_groups(browser.new_page(), f"http://127.0.0.1:{server.server_port}/static/index.html", marked)
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
