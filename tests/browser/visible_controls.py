"""Verify synced control visibility and recovery in a disposable room."""

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from agent_pill_order import free_ports, server
from side_panel_restore import FIXTURES, KEY, mock_markdown, saved_panel, seed
from toolbar_reorder import DEFAULT_ORDER, drag_before, wait_for_order


EXTRA = ["session-launch-btn", "mic", "schedule-btn", "composer-hints", "add-channel", "clear-chat-btn"]
ALL = [*DEFAULT_ORDER, *EXTRA]


def settings(page):
    return page.locator("#settings-bar")


def open_visibility(page):
    if settings(page).evaluate("panel => panel.inert"):
        page.get_by_role("button", name="Room menu", exact=True).press("Enter")
        expect(page.locator("#room-menu-settings")).to_be_focused()
        page.locator("#room-menu-settings").press("Enter")
    expect(settings(page)).to_have_js_property("inert", False)
    layout = settings(page).locator('[data-section="layout"]')
    if layout.get_attribute("open") is None:
        layout.locator("summary").click()
    return layout.locator("#visible-controls")


def read_hidden(page):
    return page.evaluate("""async () => {
        const response = await fetch('/api/settings', {headers: {'X-Session-Token': window.SESSION_TOKEN}});
        return (await response.json()).hidden_controls;
    }""")


def show_all_from_menu(page):
    room_menu = page.get_by_role("button", name="Room menu", exact=True)
    room_menu.press("Space")
    expect(page.locator("#room-menu-settings")).to_be_focused()
    page.keyboard.press("Tab")
    expect(page.locator("#room-menu-show-controls")).to_be_focused()
    page.keyboard.press("Enter")
    expect(room_menu).to_be_focused()
    expect(room_menu).to_have_attribute("aria-expanded", "false")


def check(browser, directory, screenshots):
    job_id = seed(directory)
    settings_path = directory / "config" / "settings.json"
    settings_path.parent.mkdir(exist_ok=True)
    settings_path.write_text(json.dumps({"hidden_controls": ["clear-chat-btn", "room-menu-button"]}), encoding="utf-8")
    ports = free_ports()
    first = browser.new_page(viewport={"width": 1400, "height": 960})
    second = browser.new_page(viewport={"width": 360, "height": 850})
    errors = []
    for page in (first, second):
        page.set_default_timeout(8000)
        mock_markdown(page)
        page.on("pageerror", lambda error: errors.append(str(error)))

    with server(directory, ports) as url:
        first.goto(url)
        second.goto(url)
        expect(first.locator("#clear-chat-btn")).to_have_attribute("data-hidden-control", "")
        expect(second.locator("#clear-chat-btn")).to_have_attribute("data-hidden-control", "")
        assert read_hidden(first) == ["clear-chat-btn"]

        first.locator("#jobs-toggle").click()
        expect(first.locator("#jobs-list").get_by_text(FIXTURES["jobs"], exact=True)).to_be_visible()
        assert saved_panel(first) == "jobs"
        options = open_visibility(second)
        options.get_by_role("checkbox", name="Jobs", exact=True).uncheck()
        expect(first.locator("#jobs-toggle")).to_be_hidden()
        expect(first.locator("#jobs-panel")).to_have_js_property("inert", True)
        assert saved_panel(first) is None
        first.evaluate("key => localStorage.setItem(key, 'jobs')", KEY)
        first.reload()
        first.wait_for_function("historyReceived")
        expect(first.locator("#jobs-toggle")).to_be_hidden()
        expect(first.locator("#jobs-panel")).to_have_js_property("inert", True)
        first.goto(f"{url}/?job={job_id}")
        expect(first.locator("#jobs-conversation-view").get_by_text("Loaded linked Job conversation")).to_be_visible()
        expect(first.locator("#jobs-toggle")).to_be_hidden()

        # Hide a second toolbar item while the explicit Job link is open.
        options.get_by_role("checkbox", name="Settings", exact=True).uncheck()
        expect(second.locator("#settings-toggle")).to_be_hidden()
        expect(options.get_by_text("Settings button hidden.", exact=True)).to_be_visible()
        expect(first.locator("#jobs-conversation-view")).to_be_visible()
        settings(second).get_by_role("button", name="Close settings", exact=True).press("Enter")
        expect(second.get_by_role("button", name="Room menu", exact=True)).to_be_focused()
        second.evaluate("key => localStorage.setItem(key, 'settings')", KEY)
        second.reload()
        second.wait_for_function("historyReceived")
        expect(settings(second)).to_have_js_property("inert", True)
        options = open_visibility(second)

        # Hidden IDs retain their slots even when a visible button moves over them.
        wait_for_order(first, DEFAULT_ORDER)
        first.locator("#schedules-toggle").press("Alt+Shift+ArrowLeft")
        keyboard_order = [*DEFAULT_ORDER[:3], "schedules-toggle", "rules-toggle", *DEFAULT_ORDER[5:]]
        wait_for_order(second, keyboard_order)
        expect(first.locator("#header-toolbar-order-status")).to_contain_text("moved to position 2 of 6.")
        drag_before(first, "pins-toggle", "schedules-toggle")
        saved_order = [*DEFAULT_ORDER[:3], "pins-toggle", "schedules-toggle", "rules-toggle", *DEFAULT_ORDER[6:]]
        wait_for_order(second, saved_order)
        if screenshots:
            second.locator("#visible-controls").screenshot(path=screenshots / "visible-controls-settings-dark.png")

        # A hidden Help anchor has no spotlight even when the guide remains open.
        first.locator("#help-btn").click()
        expect(first.locator("#help-guide")).to_be_visible()
        options.get_by_role("checkbox", name="Schedule message", exact=True).uncheck()
        expect(first.locator('.hg-spotlight[data-anchor="#schedule-btn"]')).to_be_hidden()
        first.keyboard.press("Escape")

        options.get_by_role("checkbox", name="Add channel", exact=True).uncheck()
        expect(first.locator("#channel-add-btn")).to_have_attribute("data-hidden-control", "")
        settings(second).locator("#setting-channel-sidebar").select_option("sidebar")
        expect(second.locator("#channel-sidebar-add")).to_have_attribute("data-hidden-control", "")
        expect(second.locator("#channel-sidebar-add")).to_be_hidden()
        expect(second.locator("#channel-sidebar")).to_be_visible()
        second.wait_for_function("""async () => {
            const response = await fetch('/api/settings', {headers: {'X-Session-Token': window.SESSION_TOKEN}});
            return (await response.json()).ui_prefs?.sidebar_mode === 'sidebar';
        }""", polling=100)

        for control in ALL:
            options.locator(f'input[value="{control}"]').uncheck()
        expect(first.locator("#header-toolbar")).to_be_hidden()
        expect(second.locator("#header-toolbar")).to_be_hidden()
        assert set(read_hidden(first)) == set(ALL)
        expect(second.get_by_role("textbox", name="Message", exact=True)).to_be_visible()
        expect(second.get_by_role("button", name="Send", exact=True)).to_be_visible()
        expect(second.locator("#scroll-anchor")).not_to_have_attribute("data-hidden-control", "")
        expect(second.locator("#room-menu-button")).to_be_visible()
        first.evaluate("""ws.send(JSON.stringify({type: 'update_settings', data: {away: {on: true}}}));""")
        expect(second.locator("#away-banner")).to_contain_text("You are Away")
        expect(second.locator("#away-toggle")).to_be_hidden()
        if screenshots:
            first.set_viewport_size({"width": 1050, "height": 760})
            # Preserve Away for this capture. Keyboard recovery is exercised below.
            first.locator("#room-menu-button").evaluate("button => button.click()")
            expect(first.locator("#room-menu-settings")).to_be_focused()
            expect(first.locator("#away-banner")).to_be_visible()
            first.evaluate("document.documentElement.dataset.theme = 'light'")
            menu = first.locator("#room-menu-actions").bounding_box()
            first.screenshot(path=screenshots / "room-menu-desktop-light.png",
                             clip={"x": 0, "y": 0, "width": 1050, "height": menu["y"] + menu["height"] + 8})
            first.keyboard.press("Escape")
        first.goto("about:blank")
        second.goto("about:blank")

    with server(directory, ports) as url:
        second.goto(url)
        second.wait_for_function("historyReceived")
        expect(second.locator("#header-toolbar")).to_be_hidden()
        expect(settings(second)).to_have_js_property("inert", True)
        assert set(read_hidden(second)) == set(ALL)
        menu = second.locator("#room-menu-button")
        menu.press("Enter")
        expect(second.locator("#room-menu-settings")).to_be_focused()
        box = second.locator("#room-menu-actions").bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= 360
        if screenshots:
            second.locator("#room-menu-actions").screenshot(path=screenshots / "room-menu-narrow-dark.png")
        second.keyboard.press("Escape")
        expect(menu).to_be_focused()
        open_visibility(second)
        expect(settings(second)).to_have_js_property("inert", False)
        show_all_from_menu(second)
        expect(second.locator("#header-toolbar > [data-hidden-control]")).to_have_count(0)
        wait_for_order(second, saved_order)
        assert read_hidden(second) == []
        layout = settings(second).locator("#setting-channel-sidebar")
        layout.select_option("top")
        expect(second.locator("#channel-add-btn")).to_be_visible()
        layout.select_option("sidebar")
        expect(second.locator("#channel-sidebar-add")).to_be_visible()
        expect(second.locator("#send")).to_be_visible()

    first.close()
    second.close()
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as folder, sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"))
        check(browser, Path(folder), args.screenshots)
        browser.close()
    print("PASS: Operator visibility persists, syncs, preserves controls, and is recoverable on narrow and wide screens")


if __name__ == "__main__":
    main()
