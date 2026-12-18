"""Exercise panel width preferences in a persistent, disposable browser profile."""

import argparse
from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from agent_pill_order import free_ports, server
from side_panel_restore import mock_markdown


LEFT_KEY = "aichat-channel-sidebar-w"
RIGHT_KEY = "aichat-side-panel-width"


@contextmanager
def browser_profile(chromium, directory):
    context = chromium.launch_persistent_context(
        directory,
        headless=True,
        executable_path=os.environ.get("AICHAT_TEST_BROWSER"),
        viewport={"width": 1280, "height": 900},
        reduced_motion="reduce",
    )
    try:
        yield context
    finally:
        context.close()


def open_room(page, url, errors):
    page.on("pageerror", lambda error: errors.append(str(error)))
    mock_markdown(page)
    page.goto(url)
    page.wait_for_function("historyReceived")


def drag(page, grip, delta, *, return_to_start=False):
    box = grip.bounding_box()
    assert box
    x = box["x"] + box["width"] / 2
    y = box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + delta, y, steps=5)
    if return_to_start:
        page.mouse.move(x, y, steps=5)
    page.mouse.up()


def assert_width(page, selector, width):
    expect(page.locator(selector)).to_have_css("width", f"{width}px")


def check_widths(chromium, directory, screenshot):
    profile = directory / "browser-profile"
    ports = free_ports()
    errors = []

    with ExitStack() as browser:
        with server(directory, ports) as url:
            with browser_profile(chromium, profile) as context:
                page = context.pages[0]
                open_room(page, url, errors)
                page.evaluate("setChannelSidebarMode('sidebar')")
                assert_width(page, "#channel-sidebar", 200)
                drag(page, page.locator("#channel-sidebar-grip"), 70)
                assert_width(page, "#channel-sidebar", 270)

                # A fresh profile inherits the left width. Explicit preferences remain local.
                with browser_profile(chromium, directory / "second-profile") as second:
                    other = second.pages[0]
                    open_room(other, url, errors)
                    assert_width(other, "#channel-sidebar", 270)
                    assert_width(other, "#jobs-panel", 340)
                    assert_width(other, "#settings-bar", 340)

                    left = other.get_by_role("separator", name="Resize Channels")
                    left.press("ArrowRight")
                    assert_width(other, "#channel-sidebar", 286)
                    other.wait_for_function("!pendingAppearanceSettings.has('channel_sidebar_width')")
                    assert_width(page, "#channel-sidebar", 270)
                    left.press("ArrowLeft")
                    assert_width(other, "#channel-sidebar", 270)

                    page.locator("#jobs-toggle").click()
                    assert_width(page, "#jobs-panel", 340)
                    drag(page, page.locator("#jobs-panel .side-panel-grip"), -80)
                    assert_width(page, "#jobs-panel", 420)
                    assert_width(other, "#jobs-panel", 340)

                    page.locator("#settings-toggle").click()
                    assert_width(page, "#settings-bar", 420)
                    grip = page.get_by_role("separator", name="Resize Settings")
                    grip.press("ArrowLeft")
                    assert_width(page, "#settings-bar", 436)
                    expect(grip).to_have_attribute("aria-valuenow", "436")
                    assert_width(other, "#settings-bar", 340)
                    for panel in page.locator(".side-panel").all():
                        expect(panel).to_have_css("width", "436px")
                        expect(panel.locator(".side-panel-grip")).to_have_attribute("aria-valuenow", "436")

                    other.evaluate("localStorage.setItem('aichat-side-panel-width-jobs-panel', '380')")
                    other.reload()
                    assert_width(other, "#channel-sidebar", 270)
                    assert_width(other, "#jobs-panel", 380)
                    assert_width(other, "#inbox-panel", 380)

            # The server stays running while the browser process closes and reopens.
            context = browser.enter_context(browser_profile(chromium, profile))
            page = context.pages[0]
            open_room(page, url, errors)
            assert_width(page, "#channel-sidebar", 270)
            assert_width(page, "#jobs-panel", 436)
            assert_width(page, "#settings-bar", 436)
            page.goto("about:blank")

        # Keep this browser process open while restarting the isolated server.
        with server(directory, ports) as url:
            check_after_restart(page, url, screenshot)

    assert not errors, errors


def check_after_restart(page, url, screenshot):
    page.goto(url)
    page.wait_for_function("historyReceived")
    assert_width(page, "#channel-sidebar", 270)
    assert_width(page, "#jobs-panel", 436)
    assert_width(page, "#settings-bar", 436)
    page.locator("#jobs-toggle").click()
    expect(page.get_by_role("separator", name="Resize Jobs")).to_have_attribute("aria-valuenow", "436")
    if screenshot:
        page.screenshot(path=screenshot, animations="disabled")

    page.set_viewport_size({"width": 360, "height": 760})
    page.reload()
    assert_width(page, "#jobs-panel", 360)
    grip = page.get_by_role("separator", name="Resize Jobs")
    grip.press("ArrowLeft")
    assert_width(page, "#jobs-panel", 360)
    assert page.evaluate("key => localStorage.getItem(key)", RIGHT_KEY) == "436"
    drag(page, grip, -2)
    assert_width(page, "#jobs-panel", 360)
    assert page.evaluate("key => localStorage.getItem(key)", RIGHT_KEY) == "436"
    drag(page, grip, 40, return_to_start=True)
    assert_width(page, "#jobs-panel", 360)
    assert page.evaluate("key => localStorage.getItem(key)", RIGHT_KEY) == "436"
    page.set_viewport_size({"width": 1280, "height": 900})
    assert_width(page, "#jobs-panel", 436)
    page.reload()
    assert_width(page, "#jobs-panel", 436)

    page.set_viewport_size({"width": 360, "height": 760})
    grip.press("ArrowRight")
    assert_width(page, "#jobs-panel", 344)
    assert page.evaluate("key => localStorage.getItem(key)", RIGHT_KEY) == "344"
    page.set_viewport_size({"width": 1280, "height": 900})
    page.reload()
    assert_width(page, "#jobs-panel", 344)

    page.evaluate("key => localStorage.setItem(key, '420px')", RIGHT_KEY)
    page.reload()
    assert_width(page, "#jobs-panel", 340)
    assert_width(page, "#channel-sidebar", 270)

    page.evaluate("""keys => {
        const setItem = Storage.prototype.setItem;
        Storage.prototype.setItem = function(key, value) {
            if (keys.includes(key)) throw new DOMException('Storage blocked', 'QuotaExceededError');
            return setItem.call(this, key, value);
        };
    }""", [LEFT_KEY, RIGHT_KEY])
    page.evaluate("key => localStorage.removeItem(key)", LEFT_KEY)
    drag(page, page.locator("#channel-sidebar-grip"), -20)
    assert_width(page, "#channel-sidebar", 250)
    page.get_by_role("separator", name="Resize Jobs").press("ArrowLeft")
    assert_width(page, "#jobs-panel", 356)
    page.wait_for_function("!pendingAppearanceSettings.has('channel_sidebar_width')")
    page.reload()
    page.wait_for_function("historyReceived")
    assert_width(page, "#channel-sidebar", 250)
    assert_width(page, "#jobs-panel", 340)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="panel-widths-", dir=args.work_dir) as scratch, sync_playwright() as playwright:
        check_widths(playwright.chromium, Path(scratch), args.screenshot)
    print("PASS: browser-local widths with server fallback for left and browser-local right drag and keyboard widths through browser and server restarts")


if __name__ == "__main__":
    main()
