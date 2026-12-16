"""Verify the shared channel rename UI in tabs and in the sidebar."""

import json
import os
import re
import time
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import TimeoutError, expect, sync_playwright

from side_panels import QuietHandler, mock_chat_routes


def check_branding_and_preferences(page, url, screenshots):
    settings = {
        "title": "aiChat",
        "subtitle": "Review server",
        "username": "Reviewer",
        "channels": ["general", "work"],
    }
    requests = []
    page.on("request", lambda request: requests.append(request.url))

    def connect(socket):
        def send_settings():
            socket.send(json.dumps({"type": "settings", "data": settings}))

        def handle(raw):
            frame = json.loads(raw)
            if frame["type"] == "update_settings" and "ui_prefs" in frame["data"]:
                settings.update(frame["data"])
                send_settings()

        socket.on_message(handle)
        send_settings()
        socket.send(json.dumps({"type": "history_complete", "has_more": {}}))

    mock_chat_routes(page, connect)
    page.route("**/api/sessions/active?*", lambda route: route.fulfill(body="null", content_type="application/json"))
    page.route("**/api/export", lambda route: route.fulfill(body=b"archive", content_type="application/zip"))
    page.goto(url)
    expect(page).to_have_title("aiChat - Review server")
    expect(page.get_by_role("heading", name="aiChat", exact=True)).to_be_visible()
    expect(page.get_by_role("img", name="aiChat", exact=True)).to_be_visible()
    subtitle = page.locator("#room-subtitle")
    upstream_controls = page.locator("#update-pill, .discord-pill, .channel-support")
    expect(subtitle).to_have_text("Reviewer @ Review server - # general")
    expect(subtitle).to_be_visible()
    expect(upstream_controls).to_have_count(0)
    expect(page.locator("#channel-tabs .active")).to_have_attribute("data-channel", "general")
    assert page.evaluate("localStorage.getItem('dchatroom-channel-sidebar-mode')") is None
    if screenshots:
        page.screenshot(
            path=screenshots / "dchatroom-header.png", animations="disabled",
            clip={"x": 0, "y": 0, "width": page.viewport_size["width"], "height": 86},
        )
    with page.expect_download() as download:
        page.evaluate("exportHistory()")
    assert download.value.suggested_filename == "dchatroom-export.zip"

    page.locator('#channel-tabs [data-channel="work"]').click()
    page.locator("#settings-toggle").click()
    sidebar_setting = page.locator("#setting-channel-sidebar")
    sidebar_setting.locator("xpath=ancestor::details").locator("summary").click()
    sidebar_setting.select_option("sidebar")
    expect(page.locator('#channel-sidebar-list [data-channel="work"]')).to_be_visible()
    page.wait_for_function("localStorage.getItem('dchatroom-channel-sidebar-mode') === 'sidebar'")
    assert page.evaluate("localStorage.getItem('dchatroom-channel')") == "work"
    expect(page.locator("#channel-bar")).to_be_hidden()
    page.wait_for_function("_serverUiPrefs.sidebar_mode === 'sidebar'")
    page.evaluate("localStorage.removeItem('dchatroom-channel-sidebar-mode')")
    page.reload()
    expect(page.locator("#channel-sidebar-list .active")).to_have_attribute("data-channel", "work")
    expect(page).to_have_title("aiChat - Review server")
    expect(subtitle).to_have_text("Reviewer @ Review server - # work")
    expect(subtitle).to_be_visible()
    expect(upstream_controls).to_have_count(0)
    assert settings["ui_prefs"]["sidebar_mode"] == "sidebar"
    assert page.evaluate("localStorage.getItem('dchatroom-channel-sidebar-mode')") == "sidebar"
    assert all("/api/version_check" not in request for request in requests)


def check_channels(page, url, mode, screenshots=None):
    channels = ["zeta", "work", "general"]
    actions = []
    sockets = []
    errors = []
    prefs = {"sidebar_mode": mode, "channel_attention": "highlight"}
    page.on("pageerror", lambda error: errors.append(str(error)))

    def send(event):
        sockets[-1].send(json.dumps(event))

    def settings():
        return {"username": "Reviewer", "channels": channels, "ui_prefs": prefs}

    def connect(socket):
        sockets.append(socket)

        def handle(raw):
            frame = json.loads(raw)
            if frame["type"] == "channel_create":
                actions.append(frame)
                channels.append(frame["name"])
                send({"type": "settings", "data": settings()})
            elif frame["type"] == "channel_rename":
                actions.append(frame)
                old, new = frame["old_name"], frame["new_name"]
                channels[channels.index(old)] = new
                send({"type": "channel_renamed", "old_name": old, "new_name": new, "data": settings()})
            elif frame["type"] == "channel_delete":
                actions.append(frame)
                channels.remove(frame["name"])
                send({"type": "settings", "data": settings()})

        socket.on_message(handle)
        send({"type": "settings", "data": settings()})
        send({"type": "history_complete", "has_more": {}})

    mock_chat_routes(page, connect)
    marked = Path(__file__).resolve().parents[1] / "fixtures" / "marked-12.0.2.min.js"
    page.route("https://cdn.jsdelivr.net/npm/marked/marked.min.js", lambda route: route.fulfill(
        path=marked, content_type="application/javascript",
    ))
    page.route("**/api/sessions/active?*", lambda route: route.fulfill(body="null", content_type="application/json"))
    page.route("**/api/sessions/active-all", lambda route: route.fulfill(json=[]))
    page.goto(url)
    try:
        page.wait_for_function("soundEnabled", timeout=8_000)
    except TimeoutError as error:
        raise AssertionError(f"Chat failed to initialize: {errors}") from error
    sidebar = mode == "sidebar"
    container = page.locator("#channel-sidebar-list" if sidebar else "#channel-tabs")
    entry = ".channel-sidebar-row" if sidebar else ".channel-tab"
    work = container.locator(f'{entry}[data-channel="work"]')
    expect(work).to_be_visible()
    assert container.locator(entry).evaluate_all("rows => rows.map(row => row.dataset.channel)") == [
        "general", "work", "zeta",
    ]
    if sidebar:
        zeta = container.locator(f'{entry}[data-channel="zeta"]')
        page.evaluate("window.channelUnread.zeta = 3; window.renderChannelTabs()")
        badge = zeta.locator(".channel-sidebar-row-unread")
        expect(badge).to_have_text("3")
        page.mouse.move(0, 0)
        idle = badge.bounding_box()
        zeta.hover()
        expect(zeta.locator(".channel-sidebar-row-actions")).to_have_css("opacity", "1")
        hovered = badge.bounding_box()
        assert (idle["x"], idle["y"]) == (hovered["x"], hovered["y"]), (idle, hovered)
        assert zeta.evaluate("""row => {
            const badge = row.querySelector('.channel-sidebar-row-unread').getBoundingClientRect();
            const actions = row.querySelector('.channel-sidebar-row-actions').getBoundingClientRect();
            return actions.right <= badge.left;
        }""")
        # Actions on a row without a badge stop before the badge column instead of overlapping it.
        actions_bar = work.locator(".channel-sidebar-row-actions")
        expect(actions_bar).to_have_css("margin-inline-end", "22px")
        work.hover()
        expect(work.locator(".channel-sidebar-row-actions")).to_have_css("margin-inline-end", "22px")
        work_actions = work.locator(".channel-sidebar-row-actions").bounding_box()
        assert work_actions["x"] + work_actions["width"] <= idle["x"], (work_actions, idle)
        expect(actions_bar).to_have_css("opacity", "1")
        zeta.hover()
        # The space must survive hover-out, including the collapsing animation.
        assert actions_bar.evaluate("""async bar => {
            for (let i = 0; i < 12; ++i) {
                await new Promise(requestAnimationFrame);
                if (getComputedStyle(bar).marginInlineEnd !== '22px') return false;
            }
            return true;
        }""")
        work.focus()
        expect(actions_bar).to_have_css("opacity", "1")
        expect(actions_bar).to_have_css("margin-inline-end", "22px")
        work.evaluate("row => row.blur()")
        page.mouse.move(0, 0)
        page.evaluate("window.channelUnread.zeta = 100; window.renderChannelTabs()")
        expect(badge).to_have_text("99+")
        assert badge.evaluate("node => node.scrollWidth <= node.clientWidth")
        page.evaluate("window.channelUnread.zeta = 0; window.renderChannelTabs()")
    send({"type": "message", "data": {
        "id": 55, "type": "chat", "sender": "codex", "text": "@Reviewer please review",
        "channel": "work", "timestamp": time.time(),
    }})
    expect(work).to_have_attribute("data-hint", "Needs your input: unread mention of you")
    work.press("Enter")
    expect(work).to_have_class(re.compile(r"\bactive\b"))
    expect(work).not_to_have_class(re.compile(r"\bneeds-you\b"))

    def open_action(channel, title):
        if sidebar:
            channel.hover()
        else:
            channel.press("Enter")
        channel.get_by_role("button", name=title, exact=True).press("Enter")

    open_action(work, "Rename")
    editor = container.locator(".channel-inline-create input")
    expect(editor).to_be_focused()
    expect(editor).to_have_value("work")
    editor.press("Escape")
    expect(editor).to_have_count(0)
    expect(work).to_be_visible()
    assert actions == []

    open_action(work, "Rename")
    editor.fill("Review-Notes")
    editor.press("Enter")
    renamed = container.locator(f'{entry}[data-channel="review-notes"]')
    expect(renamed).to_have_class(re.compile(r"\bactive\b"))
    expect(page.locator("#message-55")).to_have_attribute("data-channel", "review-notes")
    assert actions == [{"type": "channel_rename", "old_name": "work", "new_name": "review-notes"}]

    open_action(renamed, "Delete")
    renamed.get_by_role("button", name="Confirm delete", exact=True).press("Enter")
    expect(renamed).to_have_count(0)
    expect(container.locator(f'{entry}[data-channel="general"]')).to_have_class(re.compile(r"\bactive\b"))
    assert actions[-1] == {"type": "channel_delete", "name": "review-notes"}

    add = page.locator("#channel-sidebar-add" if sidebar else "#channel-add-btn")
    add.press("Enter")
    editor = container.get_by_role("textbox", name="Channel name")
    alert = page.locator("#channel-input-error")
    for name, message in [
        ("team/release.v2", "Slashes aren’t allowed in channel names."),
        ("ZETA", "A channel with this name already exists."),
        ("x" * 101, "Channel names can be at most 100 characters (101 entered)."),
        ("release.WIKI", "Channel names can’t end in .git or .wiki."),
    ]:
        editor.fill(name)
        editor.press("Enter")
        expect(editor).to_have_value(name)
        expect(editor).to_be_focused()
        expect(editor).to_have_attribute("aria-invalid", "true")
        expect(alert).to_have_text(message)
        if screenshots and name == "x" * 101:
            page.screenshot(animations="disabled", path=screenshots / f"{mode}-{page.viewport_size['width']}-error.png")
    editor.press("Escape")
    expect(add).to_be_focused()
    expect(alert).to_have_count(0)

    long_name = ".config_" + "x" * 92
    for name in ("__proto__", "constructor", "123", long_name):
        add.press("Enter")
        editor.fill(name.upper())
        editor.press("Enter")
        expect(container.locator(f'{entry}[data-channel="{name}"]')).to_have_class(re.compile(r"\bactive\b"))
        assert actions[-1] == {"type": "channel_create", "name": name}

    toolbar = page.locator("#header-toolbar").bounding_box()
    assert toolbar["x"] + toolbar["width"] <= page.viewport_size["width"]
    assert page.evaluate("(name) => renderMarkdown('#' + name, { hashtags: true }).querySelector('.msg-hashtag')?.textContent", long_name) == "#" + long_name
    long_entry = container.get_by_role("button", name="# " + long_name, exact=True)
    tooltip = page.locator(".channel-name-tooltip")
    long_entry.hover()
    expect(tooltip).to_have_text("# " + long_name)
    tooltip_rect = tooltip.bounding_box()
    assert 0 <= tooltip_rect["x"] <= page.viewport_size["width"] - tooltip_rect["width"]
    if screenshots:
        page.screenshot(animations="disabled", path=screenshots / f"{mode}-{page.viewport_size['width']}-long.png")
    tooltip.hover()
    expect(tooltip).to_be_visible()
    page.keyboard.press("Escape")
    expect(tooltip).to_have_count(0)
    page.mouse.move(0, 0)
    long_entry.press("Tab")
    page.keyboard.press("Shift+Tab")
    expect(long_entry).to_be_focused()
    expect(tooltip).to_have_text("# " + long_name)
    long_entry.press("Escape")
    expect(tooltip).to_have_count(0)

    open_action(long_entry, "Rename")
    editor.fill("team/channel")
    editor.press("Enter")
    expect(alert).to_have_text("Slashes aren’t allowed in channel names.")
    if screenshots:
        page.screenshot(animations="disabled", path=screenshots / f"{mode}-{page.viewport_size['width']}-rename.png")
    editor.fill(".Config")
    editor.press("Enter")
    expect(container.locator(f'{entry}[data-channel=".config"]')).to_have_class(re.compile(r"\bactive\b"))
    styled = page.evaluate("""() => {
        const el = document.createElement('div');
        el.append(renderMarkdown('See #.CONFIG. #__proto__ #123 #.config-extra', { hashtags: true }));
        return el.innerHTML;
    }""")
    assert styled == ('See <span class="msg-hashtag">#.CONFIG</span>. '
                      '<span class="msg-hashtag">#__proto__</span> #123 #.config-extra')
    assert not errors, errors


def main():
    root = Path(__file__).resolve().parents[2]
    assets = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    Thread(target=assets.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"),
            )
            url = f"http://127.0.0.1:{assets.server_port}/static/index.html"
            screenshot_path = os.environ.get("AICHAT_CHANNEL_TEST_SCREENSHOTS")
            screenshots = Path(screenshot_path) if screenshot_path else None
            page = browser.new_page(viewport={"width": 1100, "height": 740})
            check_branding_and_preferences(page, url, screenshots)
            page.close()
            for mode in ("top", "sidebar"):
                for width in (650, 1100):
                    page = browser.new_page(viewport={"width": width, "height": 740})
                    check_channels(page, url, mode, screenshots)
                    page.close()
            browser.close()
        print("PASS: aiChat branding, preference persistence, and channel actions in tabs and sidebar")
    finally:
        assets.shutdown()
        assets.server_close()


if __name__ == "__main__":
    main()
