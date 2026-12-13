"""Headless channel folder popover checks and optional PNGs for UX review."""

import json
import os
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from side_panels import QuietHandler, mock_chat_routes


def check_popover(page, url, mode, screenshots):
    if mode == "sidebar":
        page.add_init_script("localStorage.setItem('dchatroom-channel-sidebar-mode', 'sidebar')")
    git = r"C:\Projects\termgrid"
    flat = r"C:\Projects\notes"
    missing = r"C:\Projects\missing-repo"
    settings = {"channels": ["general", "system", "termgrid", "other"]}
    links = {
        "general": {"path": None, "revision": "general"},
        "termgrid": {"path": git, "revision": "termgrid-first"},
        "other": {"path": None, "revision": "other"},
    }
    saved, pending, sockets = [], [], []
    errors = []
    page.on("pageerror", lambda error: errors.append(error))

    def connect(socket):
        sockets.append(socket)
        socket.on_message(lambda _: None)
        socket.send(json.dumps({"type": "settings", "data": settings}))
        socket.send(json.dumps({"type": "history_complete", "has_more": {}}))

    def finish(route, request):
        value = request["path"]
        result = dict(request, status="empty", path=value or None)
        status = 200
        if value == git:
            result.update(status="git", branch="main")
        elif value == flat:
            result.update(status="local")
        elif value:
            result.update(status="invalid", error="Folder not found.")
            status = 400
        if route.request.method == "PUT" and status == 200:
            saved.append(request.copy())
            entry = links[request["channel"]]
            entry.update(path=result["path"], revision=entry["revision"] + "-saved")
        route.fulfill(status=status, json=result)

    def folders(route):
        if route.request.method == "GET":
            route.fulfill(json={"channels": links})
            return
        request = route.request.post_data_json
        if request["path"] == flat or (route.request.method == "POST" and request["path"].endswith("late")):
            pending.append((route, request))
        else:
            finish(route, request)

    mock_chat_routes(page, connect)
    page.route("**/api/channel-work-folders**", folders)
    page.goto(url)
    container = "#channel-sidebar-list" if mode == "sidebar" else "#channel-tabs"
    row = page.locator(f'{container} [data-channel="termgrid"]')
    trigger = row.get_by_role("button", name="Local work folder")
    indicator = row.locator(".channel-folder-indicator")
    dialog = page.get_by_role("dialog", name="#termgrid")
    field = dialog.get_by_role("textbox", name="Local work folder")
    save = dialog.get_by_role("button", name="Save local work folder")

    def open_editor():
        if mode == "top":
            if "active" not in row.get_attribute("class").split():
                row.click()
            if "editing" not in row.get_attribute("class").split():
                row.click()
        else:
            row.hover()
        trigger.click()

    def capture(state):
        if screenshots is not None and mode == "sidebar":
            rect = dialog.bounding_box()
            assert rect
            margin = 5
            x, y = max(0, int(rect["x"]) - margin), max(0, int(rect["y"]) - margin)
            if state == "git":
                x, y = 0, 0  # Include the channel sidebar and the anchored button.
            page.screenshot(path=screenshots / f"work-folder-{state}.png", animations="disabled", clip={
                "x": x, "y": y, "width": int(rect["x"] + rect["width"]) - x + margin,
                "height": int(rect["y"] + rect["height"]) - y + margin,
            })

    expect(indicator).to_have_attribute("title", git)
    expect(page.locator(f'{container} [data-channel="system"] .channel-folder-button')).to_have_count(0)
    open_editor()
    expect(field).to_have_value(git)
    expect(dialog.get_by_role("status")).to_have_text("✓ Git repo (main)")
    expect(save).to_be_enabled()
    expect(field).to_be_focused()
    assert field.evaluate("el => [el.selectionStart, el.selectionEnd]") == [0, len(git)]
    capture("git")

    field.fill(missing)
    expect(dialog.get_by_role("alert")).to_have_text("Folder not found.")
    expect(field).to_have_attribute("aria-invalid", "true")
    expect(save).to_be_disabled()
    capture("invalid")
    field.press("Enter")
    assert saved == []

    field.fill(flat)
    expect(dialog.get_by_role("status")).to_have_text("Checking…")
    expect(field).to_be_disabled()
    expect(save).to_be_disabled()
    capture("checking")
    assert pending
    finish(*pending.pop(0))
    expect(dialog.get_by_role("status")).to_have_text("✓ Local folder")
    expect(field).not_to_have_attribute("aria-invalid", "true")
    capture("local")
    field.press("Enter")
    expect(dialog.get_by_role("status")).to_have_text("Saving…")
    expect(field).to_be_disabled()
    expect(save).to_be_disabled()
    capture("saving")
    assert pending
    finish(*pending.pop(0))
    expect(dialog).to_have_count(0)
    expect(indicator).to_have_attribute("title", flat)
    expect(trigger).to_be_focused()

    open_editor()
    expect(field).to_be_disabled()
    finish(*pending.pop(0))
    expect(field).to_be_enabled()
    field.fill("")
    expect(dialog.get_by_role("status")).to_have_text("Leave empty and save to unlink.")
    expect(save).to_be_enabled()
    capture("empty")
    field.press("Escape")
    expect(dialog).to_have_count(0)
    expect(trigger).to_be_focused()
    assert len(saved) == 1
    open_editor()
    expect(field).to_be_disabled()
    finish(*pending.pop(0))
    expect(field).to_be_enabled()
    field.fill("")
    save.click()
    expect(dialog).to_have_count(0)
    expect(indicator).to_be_hidden()
    assert [record["path"] for record in saved] == [flat, ""]

    open_editor()
    dialog.get_by_role("button", name="Close", exact=True).click()
    expect(trigger).to_be_focused()
    open_editor()
    timeline = page.locator("#timeline").bounding_box()
    popover = dialog.bounding_box()
    assert timeline and popover
    x = timeline["x"] + timeline["width"] - 16
    y = timeline["y"] + timeline["height"] - 16
    assert x >= popover["x"] + popover["width"] or y >= popover["y"] + popover["height"]
    page.mouse.click(x, y)
    expect(dialog).to_have_count(0)
    expect(trigger).to_be_focused()

    open_editor()
    field.fill(r"C:\Projects\late")
    expect(field).to_be_disabled()
    late = pending.pop(0)
    settings["channels"] = ["general", "system", "renamed", "other"]
    links["renamed"] = {"path": None, "revision": "renamed"}
    links.pop("termgrid")
    sockets[0].send(json.dumps({"type": "channel_renamed", "old_name": "termgrid",
                                "new_name": "renamed", "data": settings}))
    expect(dialog).to_have_count(0)
    # A delayed validation response belongs to the closed editor.
    try:
        finish(*late)
    except RuntimeError:
        pass
    expect(page.locator(f'{container} [data-channel="renamed"] .channel-folder-indicator')).to_be_hidden()
    assert len(saved) == 2
    assert not errors, errors


def main():
    root = Path(__file__).resolve().parents[2]
    assets = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    Thread(target=assets.serve_forever, daemon=True).start()
    output = os.environ.get("DCHATROOM_CHANNEL_TEST_SCREENSHOTS")
    screenshots = Path(output) if output else None
    if screenshots:
        screenshots.mkdir(parents=True, exist_ok=True)
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=os.environ.get("DCHATROOM_TEST_BROWSER"),
            )
            for mode, width in (("top", 780), ("sidebar", 1100)):
                page = browser.new_page(viewport={"width": width, "height": 740})
                check_popover(page, f"http://127.0.0.1:{assets.server_port}/static/index.html", mode, screenshots)
                page.close()
            browser.close()
    finally:
        assets.shutdown()
        assets.server_close()
    print("PASS: channel folder popover, links, keyboard, focus, and stale responses in tabs and sidebar")


if __name__ == "__main__":
    main()
