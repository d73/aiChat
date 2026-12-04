"""Verify Away UI and the operator activity contract in a disposable room."""

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from agent_pill_order import free_ports, heartbeat, register, server
from toolbar_reorder import DEFAULT_ORDER, drag_before, wait_for_order


def open_room(page, url):
    with page.expect_response(lambda response: response.url == f"{url}/api/settings" and response.ok):
        page.goto(url)
    page.wait_for_function("ws?.readyState === WebSocket.OPEN")


def toolbar_fits(page, narrow):
    assert page.evaluate("""narrow => {
        const box = selector => document.querySelector(selector).getBoundingClientRect();
        const title = box('.header-left');
        const banner = box('#away-banner');
        const pills = box('#agent-status');
        const toolbar = box('#header-toolbar');
        const controls = [...document.querySelectorAll('#header-toolbar > button')];
        return controls.length === 7 && controls.every(button => {
            const rect = button.getBoundingClientRect();
            return rect.width > 0 && rect.left >= 0 && rect.right <= innerWidth;
        }) && (narrow
            ? title.bottom <= banner.top && banner.bottom <= pills.top + 14 && pills.bottom - 14 <= toolbar.top
            : title.right <= banner.left && banner.right <= pills.left && pills.right <= toolbar.left);
    }""", narrow)


def check_away(browser, directory, screenshot, desktop_screenshot, idle_screenshot=None):
    legacy = [key for key in reversed(DEFAULT_ORDER) if key != "away-toggle"]
    migrated = [*legacy, "away-toggle"]
    settings_path = directory / "data" / "settings.json"
    settings_path.parent.mkdir()
    settings_path.write_text(json.dumps({"toolbar_order": legacy}), encoding="utf-8")
    ports = free_ports()
    context = browser.new_context(viewport={"width": 1400, "height": 900})
    context.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
        body="window.marked = {setOptions() {}, parse: text => text};",
    ))
    first, second = context.new_page(), context.new_page()
    activity = []
    errors = []
    for page in (first, second):
        page.on("pageerror", lambda error: errors.append(str(error)))
    first.on("websocket", lambda socket: socket.on("framesent", lambda value: activity.append(json.loads(value))))

    moon = first.get_by_role("button", name="Away", exact=True)
    banner = first.locator("#away-banner")
    other_moon = second.get_by_role("button", name="Away", exact=True)
    with server(directory, ports) as url:
        for name in ("alpha", "beta", "gamma"):
            agent = register(url, name, name.title())
            heartbeat(url, agent)
        open_room(first, url)
        open_room(second, url)
        first.bring_to_front()
        wait_for_order(first, migrated)
        wait_for_order(second, migrated)
        expect(first.locator("#agent-status .status-pill")).to_have_count(3)
        expect(banner).to_be_hidden()
        expect(moon).to_have_attribute("aria-pressed", "false")
        expect(moon).to_have_attribute("aria-keyshortcuts", "Alt+Shift+ArrowLeft Alt+Shift+ArrowRight")
        expect(moon).to_have_attribute("title", "Turn on Away to email new decisions immediately")

        # A legacy browser snapshot still works during an upgrade.
        first.evaluate("""order => ws.dispatchEvent(new MessageEvent('message', {
            data: JSON.stringify({type: 'settings', data: {toolbar_order: order}}),
        }))""", legacy)
        wait_for_order(first, migrated)
        moon.press("Alt+Shift+ArrowLeft")
        keyboard = [*migrated[:-2], "away-toggle", migrated[-2]]
        wait_for_order(first, keyboard)
        wait_for_order(second, keyboard)
        expect(moon).to_be_focused()
        expect(first.locator("#header-toolbar-order-status")).to_have_text(
            "Away moved to position 6 of 7.", use_inner_text=False,
        )
        drag_before(first, "away-toggle", keyboard[0])
        saved_order = ["away-toggle", *legacy]
        wait_for_order(second, saved_order)

        # A trusted scale-independent click on the moon is only the manual toggle.
        activity.clear()
        moon.press("Space")
        expect(moon).to_have_attribute("aria-pressed", "true")
        expect(other_moon).to_have_attribute("aria-pressed", "true")
        expect(banner).to_have_text("You are Away · Emails new decisions")
        expect(moon).to_have_attribute("title", "Turn off Away")
        assert not any(frame.get("type") == "operator_activity" for frame in activity)
        toolbar_fits(first, False)
        dark = banner.evaluate("el => getComputedStyle(el).color")
        if desktop_screenshot:
            first.locator("header").screenshot(path=desktop_screenshot)

        first.set_viewport_size({"width": 360, "height": 760})
        toolbar_fits(first, True)
        if screenshot:
            first.locator("header").screenshot(path=screenshot)
        # Force a row break at 360 px to exercise pointer targeting across rows.
        first.locator("#header-toolbar").evaluate("el => el.style.maxWidth = '185px'")
        toolbar_fits(first, True)
        drop_target = saved_order[-1]
        assert first.locator(f"#{drop_target}").bounding_box()["y"] > moon.bounding_box()["y"]
        drag_before(first, "away-toggle", drop_target)
        wrapped_order = [*legacy[:-1], "away-toggle", legacy[-1]]
        wait_for_order(second, wrapped_order)
        expect(moon).to_have_attribute("aria-pressed", "true")
        assert not any(frame.get("type") == "operator_activity" for frame in activity)
        first.locator("#header-toolbar").evaluate("el => el.style.maxWidth = ''")

        # Most activity is ignored while Away. The first actual visible input clears it.
        first.mouse.move(20, 140)
        first.locator("#room-title").dispatch_event("click")
        first.locator("#room-title").dispatch_event("keydown", {"key": "a"})
        first.keyboard.press("Shift")
        first.evaluate("""Object.defineProperty(document, 'visibilityState', {
            configurable: true, value: 'hidden',
        })""")
        first.locator("#room-title").click()
        first.evaluate("delete document.visibilityState")
        expect(moon).to_have_attribute("aria-pressed", "true")
        assert not any(frame.get("type") == "operator_activity" for frame in activity)
        stale_revision = first.evaluate("""async () => {
            const response = await fetch('/api/settings', {headers: {'X-Session-Token': SESSION_TOKEN}});
            return (await response.json()).away.revision;
        }""")
        assert stale_revision
        first.locator("#room-title").click()
        expect(banner).to_be_hidden()
        expect(other_moon).to_have_attribute("aria-pressed", "false")
        assert [frame for frame in activity if frame.get("type") == "operator_activity"] == [
            {"type": "operator_activity", "revision": stale_revision},
        ]
        # A second off-state click arrives immediately. Only its first ping is sent.
        activity.clear()
        first.locator("#room-title").dblclick()
        first.wait_for_function("true")
        assert sum(frame.get("type") == "operator_activity" for frame in activity) == 1

        settings = first.get_by_role("button", name="Settings", exact=True)
        settings.click()
        panel = first.get_by_role("complementary", name="Settings")
        panel.get_by_text("Appearance & Layout", exact=True).click()
        panel.get_by_text("Light", exact=True).click()
        expect(first.locator("html")).to_have_attribute("data-theme", "light")
        panel.get_by_text("Away & Email Notifications", exact=True).click()
        minutes = panel.get_by_role("spinbutton", name="Auto-away after dChatroom idle")
        idle_section = panel.locator('details[data-section="away"]')
        idle_status = idle_section.get_by_role("status")
        idle_error = idle_section.get_by_role("alert")
        other_minutes = second.locator("#idle-away-minutes")
        expect(minutes).to_have_value("0")
        expect(idle_status).to_have_text("Disabled")
        minutes.fill("15")
        expect(other_minutes).to_have_value("0")
        minutes.press("Enter")
        expect(idle_status).to_have_text("Active")
        expect(other_minutes).to_have_value("15")

        for invalid in ("", "-5", "1.5", "1e2", "9007199254740992"):
            activity.clear()
            minutes.fill(invalid)
            minutes.press("Enter")
            expect(minutes).to_have_attribute("aria-invalid", "true")
            expect(idle_error).to_contain_text("Keeping saved value: 15 min.")
            expect(other_minutes).to_have_value("15")
            assert not any("idle_away_minutes" in frame.get("data", {}) for frame in activity)
        minutes.fill("-5")
        minutes.press("Enter")
        if idle_screenshot:
            idle_section.screenshot(path=idle_screenshot)

        # Tamper with the outgoing value once so the real server acknowledges the last saved value.
        first.evaluate("""() => {
            const send = ws.send;
            ws.send = function (payload) {
                const event = JSON.parse(payload);
                if (event.type === 'update_settings' && 'idle_away_minutes' in event.data) {
                    this.send = send;
                    event.data.idle_away_minutes = -1;
                    payload = JSON.stringify(event);
                }
                return send.call(this, payload);
            };
        }""")
        minutes.fill("7")
        minutes.press("Enter")
        expect(idle_error).to_have_text("The room did not save the change. Keeping saved value: 15 min.")
        expect(minutes).to_have_value("15")
        expect(other_minutes).to_have_value("15")

        minutes.fill("9007199254740991")
        minutes.press("Enter")
        expect(idle_status).to_have_text("Active")
        expect(other_minutes).to_have_value("9007199254740991")
        minutes.fill("0")
        minutes.press("Tab")
        expect(idle_status).to_have_text("Disabled")
        expect(other_minutes).to_have_value("0")
        minutes.fill("1441")
        minutes.press("Tab")
        expect(idle_status).to_have_text("Active")
        expect(other_minutes).to_have_value("1441")
        first.get_by_role("button", name="Close settings").click()
        moon.click()
        expect(other_moon).to_have_attribute("aria-pressed", "true")
        assert banner.evaluate("el => getComputedStyle(el).color") != dark
        toolbar_fits(first, True)
        first.evaluate("revision => ws.send(JSON.stringify({type: 'operator_activity', revision}))", stale_revision)
        # Settings sent on the same socket form a round-trip barrier after the stale ping.
        first.evaluate("saveAppearanceSettings({idle_away_minutes: 1441})")
        first.wait_for_function("!pendingAppearanceSettings.has('idle_away_minutes')")
        expect(moon).to_have_attribute("aria-pressed", "true")

        activity.clear()
        first.evaluate("window.awayTestSocket = ws; ws.close()")
        first.wait_for_function("ws !== window.awayTestSocket && ws.readyState === WebSocket.OPEN")
        first.evaluate("saveAppearanceSettings({idle_away_minutes: 1441})")
        first.wait_for_function("!pendingAppearanceSettings.has('idle_away_minutes')")
        expect(moon).to_have_attribute("aria-pressed", "true")
        assert not any(frame.get("type") == "operator_activity" for frame in activity)
        first.keyboard.press("a")
        expect(other_moon).to_have_attribute("aria-pressed", "false")
        moon.press("Enter")
        expect(other_moon).to_have_attribute("aria-pressed", "true")
        first.reload()
        wait_for_order(first, wrapped_order)
        expect(moon).to_have_attribute("aria-pressed", "true")
        expect(first.locator("#idle-away-minutes")).to_have_value("1441")
        first.goto("about:blank")
        second.goto("about:blank")

    # Disposable restart preserves Away, the seven-control order, and the selected timer.
    with server(directory, ports) as url:
        open_room(first, url)
        wait_for_order(first, wrapped_order)
        expect(moon).to_have_attribute("aria-pressed", "true")
        saved = json.loads(settings_path.read_text(encoding="utf-8"))
        assert saved["idle_away_minutes"] == 1441
        expect(first.locator("#idle-away-minutes")).to_have_value("1441")
        assert saved["toolbar_order"] == wrapped_order
        first.evaluate("revision => ws.send(JSON.stringify({type: 'operator_activity', revision}))", stale_revision)
        first.evaluate("saveAppearanceSettings({idle_away_minutes: 1441})")
        first.wait_for_function("!pendingAppearanceSettings.has('idle_away_minutes')")
        expect(moon).to_have_attribute("aria-pressed", "true")
        touch = browser.new_page(viewport={"width": 360, "height": 760}, has_touch=True)
        touch.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
            body="window.marked = {setOptions() {}, parse: text => text};",
        ))
        open_room(touch, url)
        expect(touch.locator("#away-banner")).to_be_visible()
        touch.locator("#room-title").tap()
        expect(moon).to_have_attribute("aria-pressed", "false")
        touch.close()

    context.close()
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--screenshot", type=Path)
    parser.add_argument("--desktop-screenshot", type=Path)
    parser.add_argument("--idle-screenshot", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="away-ui-", dir=args.work_dir) as temporary, sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("DCHATROOM_TEST_BROWSER"))
        check_away(browser, Path(temporary), args.screenshot, args.desktop_screenshot, args.idle_screenshot)
        browser.close()
    print("PASS: desktop and 360px Away UI, trusted activity, two-tab sync, legacy order, reload, and restart")


if __name__ == "__main__":
    main()
