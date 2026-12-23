"""Verify usage rings against synthetic readings using the real aiChat header."""

import json
import os
import re
import sys
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from quota_pause import FixtureServer
from side_panels import QuietHandler, mock_chat_routes

_EPOCH = 1767225600
_IDS = ("claude", "codex", "antigravity")
_ORDER = "aichat.usageRingOrder.v1"


def _reading(age, five_hour=None, weekly=None, state="fresh", **extra):
    def window(used):
        return {"usedPercent": used, "resetsAt": None} if used is not None else None

    return dict(observedAt=_EPOCH - age, fiveHour=window(five_hour), weekly=window(weekly), state=state, **extra)


def _contrast(foreground, background):
    def luminance(color):
        rgb = [int(channel) / 255 for channel in re.findall(r"\d+", color)]
        linear = [channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
                  for channel in rgb]
        return sum(a * b for a, b in zip((0.2126, 0.7152, 0.0722), linear))

    low, high = sorted((luminance(foreground), luminance(background)))
    return (high + 0.05) / (low + 0.05)


def check(browser, url, width, theme, captures):
    page = browser.new_page(viewport={"width": width, "height": 740})
    page.clock.set_fixed_time(datetime.fromtimestamp(_EPOCH, timezone.utc))
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    mock_chat_routes(page, lambda socket: socket.on_message(lambda _: None))
    page.add_init_script("window.__SESSION_TOKEN__ = 'usage-fixture';")
    snapshot = {"attemptedAt": _EPOCH - 30, "providers": {
        "claude": _reading(30, 25, 38),
        "codex": _reading(30, weekly=50, noFiveHourLimit=True),
        "antigravity": _reading(400, 60, 93.5, "stale", model="Gemini Fixture", effort="medium"),
    }}
    requests, held, loading = [], [], []
    mode = {"status": "up_to_date"}
    hold_initial = width == 340 and theme == "dark"

    def read_route(route):
        nonlocal hold_initial
        if hold_initial:
            hold_initial = False
            loading.append(route)
        else:
            route.fulfill(json=snapshot)

    page.route("**/api/ai-usage", read_route)

    def check_route(route):
        if requests and mode["status"] == "hold":
            assert route.request.headers["x-usage-refresh"] == "manual"
        requests.append((route.request.method, route.request.post_data))
        assert route.request.headers["x-session-token"] == "usage-fixture"
        if mode["status"] == "hold":
            held.append(route)
        elif mode["status"] == "bad":
            route.fulfill(status=503, json={})
        else:
            route.fulfill(json={"status": mode["status"]})

    page.route("**/api/ai-usage/refresh", check_route)
    page.goto(url)
    page.wait_for_function("window.ws?.readyState === WebSocket.OPEN")
    page.evaluate("""theme => {
        applySettings({title: 'Fixture room', subtitle: 'Fixture subtitle', username: 'Operator',
            channels: ['general', 'fixture'], theme_mode: theme});
        window._setActiveChannel('fixture');
        applyAgentConfig({codex: {label: 'Codex', color: '#60a5fa'}});
    }""", theme)
    row = page.locator("#ai-usage-rings")
    buttons = row.locator(".usage-ring-trigger")
    expect(buttons).to_have_count(3)
    expect(page.locator(".header-logo")).to_have_count(0)
    expect(page.locator("#room-title")).to_have_class("visually-hidden")
    expect(page.locator("#room-title")).to_have_text("Fixture room")
    expect(page.locator("#room-subtitle")).to_contain_text("# fixture")
    expect(page).to_have_title("Fixture room - Fixture subtitle")

    def provider(id):
        return row.locator(f'[data-provider="{id}"]')

    def capture(label):
        if captures:
            page.screenshot(path=captures / f"usage-{theme}-{width}-{label}.png", animations="disabled")

    claude, codex, gemini = map(provider, _IDS)
    if width == 340 and theme == "dark":
        expect(claude).to_have_attribute("data-state", "loading")
        claude.locator(".usage-ring-trigger").focus()
        expect(claude.locator(".ai-usage-popover")).to_contain_text("Checking usage…")
        capture("loading")
        loading.pop().fulfill(json=snapshot)
        claude.locator(".usage-ring-trigger").press("Escape")
    expect(claude.locator(".ai-usage-outer")).to_have_attribute("stroke-dasharray", "75 100")
    expect(codex.locator(".ai-usage-outer")).to_have_attribute("stroke-dasharray", "100 100")
    expect(codex.locator(".ai-usage-inner")).to_have_attribute("stroke-dasharray", "50 100")
    expect(gemini.locator(".ai-usage-inner")).to_have_attribute("stroke-dasharray", "6.5 100")
    expect(gemini.locator(".ai-usage-marker")).to_have_text("!")
    logos = row.locator("img.ai-usage-logo")
    expect(logos).to_have_count(3)
    logos.evaluate_all("images => Promise.all(images.map(image => image.decode()))")
    expect(claude.locator(".ai-usage-outer")).to_have_attribute("r", "29")
    expect(claude.locator(".ai-usage-inner")).to_have_attribute("r", "21.8")
    capture("header")

    trigger = codex.locator(".usage-ring-trigger")
    popover = codex.locator(".ai-usage-popover")
    trigger.focus()
    expect(trigger).to_have_attribute("aria-expanded", "true")
    expect(popover).to_contain_text("no 5h limit")
    assert 8 <= popover.bounding_box()["x"] <= width - popover.bounding_box()["width"] - 7
    capture("popover")
    page.keyboard.press("Tab")
    refresh = popover.get_by_role("button", name="Check AI usage updates")
    expect(refresh).to_be_focused()
    gemini.locator(".usage-ring-trigger").hover()
    expect(popover).to_be_visible()
    expect(gemini.locator(".ai-usage-popover")).to_be_hidden()
    expect(refresh).to_be_focused()
    if width == 340 and theme == "light":
        for palette in ("indigo", "blue", "green", "amber"):
            page.evaluate("palette => applySettings({theme_palette: palette})", palette)
            fg, bg = refresh.evaluate("""button => [
                getComputedStyle(button).color,
                getComputedStyle(button.closest('.ai-usage-popover')).backgroundColor
            ]""")
            ratio = _contrast(fg, bg)
            assert ratio >= 4.5, (palette, ratio)
            print(f"Light {palette} Refresh contrast: {ratio:.2f}:1")
        page.evaluate("applySettings({theme_palette: 'indigo'})")
    refresh.press("Enter")
    expect(popover.get_by_role("status")).to_have_text("Up to date (local cache is fresh).")
    mode["status"] = "hold"
    refresh.click()
    expect(refresh).to_have_attribute("aria-disabled", "true")
    expect(popover.get_by_role("status")).to_have_text("Checking usage…")
    refresh.press("Enter")
    assert len(held) == 1
    held.pop().fulfill(json={"status": "backoff"})
    expect(popover.get_by_role("status")).to_have_text("Retry paused after recent error — try again shortly.")
    mode["status"] = "bad"
    refresh.click()
    expect(popover.get_by_role("status")).to_have_text("Couldn't check usage.")
    expect(popover).to_contain_text("50% left")
    page.clock.set_fixed_time(datetime.fromtimestamp(_EPOCH + 301, timezone.utc))
    refresh.press("Enter")
    expect(codex).to_have_attribute("data-state", "stale")
    expect(popover).to_contain_text("5h Session: unknown")
    expect(popover).not_to_contain_text("no 5h limit")
    expect(popover).to_contain_text("Weekly: 50% left")
    expect(refresh).to_have_attribute("aria-disabled", "false")
    page.clock.set_fixed_time(datetime.fromtimestamp(_EPOCH, timezone.utc))
    mode["status"] = "partial"
    refresh.press("Enter")
    expect(popover.get_by_role("status")).to_have_text("Some usage readings could not be refreshed.")
    mode["status"] = "refreshed"
    refresh.press("Enter")
    expect(popover.get_by_role("status")).to_have_text("Usage updated.")
    assert all(method == "POST" and body is None for method, body in requests)
    refresh.press("Escape")
    expect(trigger).to_be_focused()
    expect(popover).to_be_hidden()

    # A pointer can travel from the ring to its interactive details.
    mouse_target = gemini.locator(".usage-ring-trigger")
    mouse_target.hover()
    stale_panel = gemini.locator(".ai-usage-popover")
    expect(stale_panel).to_contain_text("Showing last known values.")
    expect(stale_panel).to_contain_text("Gemini Fixture · medium effort")
    expect(stale_panel).to_contain_text("6.5% left")
    expect(stale_panel.get_by_role("status")).to_be_empty()
    stale_panel.hover()
    expect(stale_panel).to_be_visible()
    capture("stale")
    page.locator("#room-title").evaluate("el => document.activeElement.blur()")
    page.mouse.click(width - 10, 300)
    expect(stale_panel).to_be_hidden()

    # Leaving the initiating popover also discards feedback from an unfinished check.
    trigger.focus()
    mode["status"] = "hold"
    refresh.click()
    expect(popover.get_by_role("status")).to_have_text("Checking usage…")
    refresh.press("Escape")
    composer = page.locator("#input")
    composer.focus()
    mouse_target.hover()
    held.pop().fulfill(json={"status": "refreshed"})
    expect(stale_panel.get_by_role("button", name="Check AI usage updates")).to_have_attribute("aria-disabled", "false")
    expect(stale_panel.get_by_role("status")).to_be_empty()
    page.keyboard.press("Escape")
    expect(stale_panel).to_be_hidden()
    expect(composer).to_be_focused()
    mode["status"] = "refreshed"

    trigger.focus()
    trigger.press("Alt+Shift+ArrowLeft")
    expect(row.locator(":scope > :first-child")).to_have_attribute("data-provider", "codex")
    expect(trigger).to_be_focused()
    expect(page.locator("#ai-usage-order-status")).to_have_text("Codex moved to position 1 of 3.")
    bounds = popover.bounding_box()
    assert abs(bounds["x"] - max(8, min(trigger.bounding_box()["x"], width - bounds["width"] - 8))) < 1
    start = gemini.locator(".usage-ring-trigger").bounding_box()
    end = codex.locator(".usage-ring-trigger").bounding_box()
    page.mouse.move(start["x"] + 18, start["y"] + 18)
    page.mouse.down()
    page.mouse.move(end["x"] + 5, end["y"] + 18, steps=8)
    page.mouse.up()
    expect(row.locator(":scope > :first-child")).to_have_attribute("data-provider", "antigravity")
    expect(page.locator("#ai-usage-order-status")).to_have_text("Gemini moved to position 1 of 3.")
    page.reload()
    expect(row.locator(":scope > :first-child")).to_have_attribute("data-provider", "antigravity")
    stored = page.evaluate("key => JSON.parse(localStorage.getItem(key))", _ORDER)
    assert stored == ["antigravity", "codex", "claude"]
    page.evaluate("key => localStorage.setItem(key, JSON.stringify(['codex','codex','invalid']))", _ORDER)

    snapshot["providers"]["antigravity"] = _reading(30, weekly=40, state="stale")
    page.reload()
    page.evaluate("theme => applySettings({theme_mode: theme})", theme)
    expect(gemini).to_have_attribute("data-state", "stale")
    expect(gemini.locator(".ai-usage-inner")).to_have_attribute("stroke-dasharray", "60 100")
    gemini.locator(".usage-ring-trigger").focus()
    expect(gemini.locator(".ai-usage-popover")).not_to_contain_text("Last check failed")
    snapshot["providers"]["claude"] = _reading(30, state="unknown")
    snapshot["providers"]["codex"] = _reading(30, weekly=50)
    snapshot["providers"]["antigravity"] = _reading(400, state="error")
    page.reload()
    page.evaluate("theme => applySettings({theme_mode: theme})", theme)
    expect(page.locator("html")).to_have_attribute("data-theme", theme)
    expect(row.locator(":scope > :first-child")).to_have_attribute("data-provider", "claude")
    expect(claude.locator(".ai-usage-marker")).to_have_text("?")
    expect(codex.locator(".ai-usage-outer")).to_have_attribute("data-unknown", "true")
    expect(gemini.locator(".ai-usage-marker")).to_have_text("!")
    capture("unknown-error")

    snapshot["providers"]["codex"] = _reading(20, 35, 50, state="stale")
    snapshot["providers"]["codex"]["weekly"].update(observedAt=_EPOCH - 400, resetsAt=_EPOCH + 1000)
    page.reload()
    page.evaluate("theme => applySettings({theme_mode: theme})", theme)
    expect(codex).to_have_attribute("data-state", "stale")
    trigger.focus()
    expect(popover).to_contain_text("5h Session: 65% left")
    expect(popover).to_contain_text("Weekly: 50% left (retained 6m ago)")
    expect(trigger).to_have_attribute("aria-label",
                                      "Codex quota — 5h Session: 65% left, Weekly: 50% left (retained 6m ago), stale")
    capture("mixed-retained")
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    captures = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if captures:
        captures.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parents[2]
    server = FixtureServer(("127.0.0.1", 0), partial(QuietHandler, directory=root))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE"))
            for width in (340, 480, 800):
                for theme in ("dark", "light"):
                    check(browser, f"http://127.0.0.1:{server.server_port}/static/index.html", width, theme, captures)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
    print("PASS: usage rings, dark and light at 340, 480 and 800 px")
