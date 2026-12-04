"""Verify the System activity view with fixture history and WebSocket events."""

import argparse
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
            )
            try:
                verify(browser.pages[0], f"http://127.0.0.1:{server.server_port}/static/index.html", marked)
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
