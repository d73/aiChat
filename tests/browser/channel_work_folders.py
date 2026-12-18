"""Headless channel folder popover checks and optional PNGs for UX review."""

import json
import os
import re
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from side_panels import QuietHandler, mock_chat_routes


class FolderTestServer(ThreadingHTTPServer):
    # Keep the fixture available while Chromium loads the page's modules in parallel.
    request_queue_size = 64


def folder_title(path):
    return f"{path}\nClick to edit · Double-click to open in Explorer"


def check_open(page, url, mode, screenshots):
    if mode == "sidebar":
        page.add_init_script("localStorage.setItem('aichat-channel-sidebar-mode', 'sidebar')")
    path = r"C:\Projects\linked & literal"
    settings = {"channels": ["general", "system", "termgrid", "other"]}
    links = {
        "general": {"path": None, "revision": "general"},
        "termgrid": {"path": path, "revision": "linked"},
        "other": {"path": None, "revision": "other"},
    }
    opens, validations, snapshots, sockets, errors = [], [], [], [], []
    page.on("pageerror", lambda error: errors.append(error))

    def connect(socket):
        sockets.append(socket)
        socket.on_message(lambda _: None)

    def route_folders(route):
        if route.request.method == "GET":
            snapshots.append(True)
            route.fulfill(json={"channels": links, "double_click_ms": 500})
        elif route.request.url.endswith("/open"):
            opens.append(route)
        else:
            validations.append(route.request.post_data_json)
            route.fulfill(json={**validations[-1], "status": "local"})

    mock_chat_routes(page, connect)
    page.route("**/api/channel-work-folders**", route_folders)
    page.goto(url)
    page.wait_for_function("window.ws?.readyState === WebSocket.OPEN")
    sockets[0].send(json.dumps({"type": "settings", "data": settings}))
    sockets[0].send(json.dumps({"type": "history_complete", "has_more": {}}))
    container, alternate = ("#channel-sidebar-list", "#channel-tabs") if mode == "sidebar" else (
        "#channel-tabs", "#channel-sidebar-list",
    )
    trigger = page.locator(f'{container} [data-channel="termgrid"] .channel-folder-button')
    alternate_trigger = page.locator(f'{alternate} [data-channel="termgrid"] .channel-folder-button')
    dialog = page.get_by_role("dialog", name="#termgrid")
    field = dialog.get_by_role("textbox", name="Local work folder")
    expect(trigger).to_have_attribute("data-hint", folder_title(path))
    expect(trigger).to_have_accessible_name(f"Local work folder — {path}")
    if screenshots:
        # Native title bubbles sit outside headless page screenshots. Transcribe the DOM title
        # into this evidence image beside its actual control, then remove the test-only caption.
        trigger.hover()
        trigger.evaluate("""button => {
            const caption = document.createElement('div');
            caption.id = 'test-tooltip-preview';
            caption.textContent = button.dataset.hint;
            const { bottom, left } = button.getBoundingClientRect();
            Object.assign(caption.style, {
                position: 'fixed', top: (bottom + 2) + 'px', left: Math.min(left, innerWidth - 310) + 'px',
                zIndex: 10000, whiteSpace: 'pre', padding: '5px 8px', border: '1px solid #777',
                background: '#fff', color: '#111', pointerEvents: 'none',
            });
            document.body.append(caption);
        }""")
        page.screenshot(path=screenshots / f"folder-open-{mode}-tooltip.png", animations="disabled")
        page.locator("#test-tooltip-preview").evaluate("el => el.remove()")

    page.evaluate("""() => {
        window.folderPopoverFlashes = 0;
        new MutationObserver(records => {
            for (const record of records) {
                for (const node of record.addedNodes) {
                    if (node.matches?.('.channel-folder-popover')) window.folderPopoverFlashes++;
                }
            }
        }).observe(document.body, { childList: true });
    }""")
    trigger.scroll_into_view_if_needed()
    box = trigger.bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.click(x, y)
    page.wait_for_timeout(350)
    with page.expect_request("**/api/channel-work-folders/open") as open_request:
        page.mouse.click(x, y, click_count=2)
    assert open_request.value.post_data_json == {"channel": "termgrid", "revision": "linked"}
    alternate_trigger.dispatch_event("dblclick")
    page.wait_for_timeout(520)
    assert len(opens) == 1
    assert page.evaluate("window.folderPopoverFlashes") == 0
    with page.expect_response("**/api/channel-work-folders/open"):
        opens[0].fulfill(json={"status": "opened"})

    trigger.click()
    expect(dialog).to_have_count(0)
    expect(field).to_be_focused()
    field.press("Escape")
    for key in ("Enter", "Space"):
        trigger.focus()
        trigger.press(key)
        assert dialog.is_visible(), f"{key} should open the popover immediately"
        field.press("Escape")
    assert len(opens) == 1

    trigger.click()
    page.evaluate("switchChannel('other')")
    page.wait_for_timeout(550)
    expect(dialog).to_have_count(0)
    trigger.click()
    page.evaluate("renderChannelTabs()")
    page.wait_for_timeout(550)
    expect(dialog).to_have_count(0)
    trigger.click()
    links["termgrid"].update(path=None, revision="unlinked")
    page.evaluate("refreshChannelWorkFolders()")
    expect(trigger).to_have_accessible_name("Local work folder")
    page.wait_for_timeout(550)
    expect(dialog).to_have_count(0)
    trigger.locator("..").hover()
    trigger.click()
    assert dialog.is_visible(), "an unlinked button should open immediately"
    field.press("Escape")
    links["termgrid"].update(path=path, revision="linked-again")
    page.evaluate("refreshChannelWorkFolders()")
    expect(trigger).to_have_attribute("data-hint", folder_title(path))

    with page.expect_request("**/api/channel-work-folders/open"):
        trigger.dblclick()
    before = len(snapshots)
    links["termgrid"].update(revision="latest")
    with page.expect_response("**/api/channel-work-folders"):
        opens[-1].fulfill(status=409, json={"error": "Channel changed. Reopen the local work folder."})
    assert len(snapshots) == before + 1
    expect(dialog).to_have_count(0)

    for status, error in ((404, "Folder not found."),
                          (503, "Could not open the local work folder in Explorer.")):
        before = len(validations)
        with page.expect_request("**/api/channel-work-folders/open") as request:
            trigger.dblclick()
        assert request.value.post_data_json == {"channel": "termgrid", "revision": "latest"}
        opens[-1].fulfill(status=status, json={"error": error})
        alert = dialog.get_by_role("alert")
        expect(alert).to_have_text(error)
        expect(field).to_be_focused()
        page.wait_for_timeout(250)
        expect(alert).to_have_text(error)
        assert len(validations) == before
        if screenshots:
            dialog.screenshot(path=screenshots / f"folder-open-{mode}-error-{status}.png", animations="disabled")
        field.press("Escape")
    assert len(opens) == 4
    assert not errors, errors


def check_popover(page, url, mode, screenshots):
    if mode == "sidebar":
        page.add_init_script("localStorage.setItem('aichat-channel-sidebar-mode', 'sidebar')")
    git = r"C:\Projects\termgrid"
    flat = r"C:\Projects\notes"
    missing = r"C:\Projects\missing-repo"
    settings = {"channels": ["general", "system", "aichat", "termgrid", "other"]}
    links = {
        "general": {"path": None, "revision": "general"},
        "aichat": {"path": flat, "revision": "aichat"},
        "termgrid": {"path": git, "revision": "termgrid-first"},
        "other": {"path": None, "revision": "other"},
    }
    saved, pending, sockets = [], [], []
    contexts = []
    selections = []
    errors = []
    page.on("pageerror", lambda error: errors.append(error))

    def connect(socket):
        sockets.append(socket)
        socket.on_message(lambda _: None)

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
        if "/instructions?" in route.request.url:
            route.fulfill(json={"instructions": contexts[-1]["instructions"]})
            return
        if route.request.url.endswith("/context"):
            body = route.request.post_data_json
            contexts.append(body)
            entry = links[body["channel"]]
            entry.update(paths=body["paths"], path=next(iter(body["paths"]), None),
                         has_instructions=bool(body["instructions"]), revision=entry["revision"] + "-saved")
            route.fulfill(json=body)
            return
        if route.request.method == "GET":
            route.fulfill(json={"channels": links})
            return
        request = route.request.post_data_json
        if route.request.url.endswith("/pick"):
            assert set(request) == {"channel", "revision"}
            route.fulfill(json={"path": selections.pop()})
            return
        if request["path"] in (flat, flat + "x") or request["path"].endswith("late"):
            pending.append((route, request))
        else:
            finish(route, request)

    mock_chat_routes(page, connect)
    page.route("**/api/channel-work-folders**", folders)
    page.goto(url)
    page.wait_for_function("window.ws?.readyState === WebSocket.OPEN")
    socket = sockets[0]
    socket.send(json.dumps({"type": "settings", "data": settings}))
    socket.send(json.dumps({"type": "history_complete", "has_more": {}}))
    container = "#channel-sidebar-list" if mode == "sidebar" else "#channel-tabs"
    row = page.locator(f'{container} [data-channel="termgrid"]')
    trigger = row.locator(".channel-folder-button")
    actions = row.locator(".channel-sidebar-row-actions, .channel-tab-actions")
    label = row.locator(".channel-sidebar-row-label, .channel-tab-label")
    dialog = page.get_by_role("dialog", name="#termgrid")
    field = dialog.get_by_role("textbox", name="Local work folder")
    save = dialog.get_by_role("button", name=re.compile("^Save (local work folder|channel settings)$"))

    def choose(path):
        selections.append(path)
        dialog.get_by_role("button", name="Choose folder in File Explorer").click()

    def open_editor():
        row.hover()
        trigger.click()

    def capture_layout(state):
        if screenshots is not None:
            panel = "#channel-sidebar" if mode == "sidebar" else "#channel-bar"
            bounds = page.locator(panel).bounding_box()
            if mode == "sidebar":
                last_row = row.bounding_box()
                bounds["height"] = last_row["y"] + last_row["height"] - bounds["y"] + 12
            page.screenshot(path=screenshots / f"work-folder-{mode}-{state}.png",
                            animations="disabled", clip=bounds)

    def request_matches(request, method, value):
        return (request.method == method and "/api/channel-work-folders" in request.url
                and request.post_data_json.get("path") == value)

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

    expect(page.locator(f"{container} .channel-folder-indicator")).to_have_count(0)
    expect(page.locator(f'{container} [data-channel="system"] .channel-folder-button')).to_have_count(0)
    expect(trigger).to_have_count(1)
    expect(trigger).to_have_attribute("data-hint", folder_title(git))
    expect(trigger).to_have_accessible_name(f"Local work folder — {git}")
    expect(trigger).to_have_css("opacity", "1")
    expect(actions).to_have_css("opacity", "0")

    general = page.locator(f'{container} [data-channel="general"] .channel-folder-button')
    expect(general).to_have_attribute("data-hint", "Local work folder")
    expect(general).to_have_accessible_name("Local work folder")
    expect(general).to_have_css("opacity", "0.35")
    expect(general).to_have_css("pointer-events", "auto")
    expect(general).to_have_css("background-color", "rgba(0, 0, 0, 0)")
    expect(general).to_have_css("border-top-color", "rgba(0, 0, 0, 0)")
    assert general.evaluate("""el => {
        const rect = el.getBoundingClientRect();
        return el.contains(document.elementFromPoint(rect.x + 10, rect.y + rect.height / 2))
            && el === el.parentElement.firstElementChild;
    }""")
    general_label = general.locator("+ .channel-sidebar-row-label, + .channel-tab-label")
    idle_label = general_label.evaluate("el => el.offsetLeft")
    general.focus()
    expect(general).to_have_css("opacity", "1")
    assert general_label.evaluate("el => el.offsetLeft") == idle_label
    general.blur()
    expect(general).to_have_css("opacity", "0.35")
    general.locator("..").hover()
    expect(general).to_have_css("opacity", "1")
    assert general_label.evaluate("el => el.offsetLeft") == idle_label
    page.mouse.move(0, 0)
    expect(general).to_have_css("opacity", "0.35")

    general.click()
    general_dialog = page.get_by_role("dialog", name="#general")
    expect(general_dialog).to_be_visible()
    if screenshots and mode == "sidebar":
        general_dialog.screenshot(path=screenshots / "picker-empty.png", animations="disabled")
    page.mouse.move(0, 0)
    expect(general).to_have_css("opacity", "1")
    general_dialog.get_by_role("textbox").press("Escape")
    general.blur()
    expect(general).to_have_css("opacity", "0.35")

    if mode == "sidebar":
        system = page.locator(f'{container} [data-channel="system"]')
        assert system.locator(".system-lock").bounding_box()["x"] == general.bounding_box()["x"]
        assert system.locator(".channel-sidebar-row-label").bounding_box()["x"] == general_label.bounding_box()["x"]

    assert trigger.evaluate("""el => {
        const style = getComputedStyle(el);
        const probe = document.createElement('span');
        probe.style.color = 'var(--accent-ink)';
        el.appendChild(probe);
        const matchesAccent = style.color === getComputedStyle(probe).color;
        probe.remove();
        return matchesAccent && style.width === '20px' && el === el.parentElement.firstElementChild;
    }""")

    if mode == "top":
        label.click()
        page.mouse.move(0, 0)
    links["general"]["path"] = flat
    page.evaluate("refreshChannelWorkFolders()")
    expect(general).to_have_attribute("data-hint", folder_title(flat))
    other_row = page.locator(f'{container} [data-channel="other"]')
    other_folder = other_row.locator(".channel-folder-button")
    other_label = other_row.locator(".channel-sidebar-row-label, .channel-tab-label")
    idle_label = label.evaluate("el => el.offsetLeft")
    other_idle_label = other_label.evaluate("el => el.offsetLeft")
    assert label.evaluate("el => el.scrollWidth <= el.clientWidth")
    expect(other_folder).to_have_css("opacity", "0.35")
    expect(actions).to_have_css("max-width", "0px")
    capture_layout("idle")
    if mode == "sidebar":
        other_label.hover()
        shown_actions = other_row.locator(".channel-sidebar-row-actions")
        shown_label = other_label
        state = "hover"
    else:
        label.click()
        other_label.hover()
        shown_actions = actions
        shown_label = label
        state = "editing"
    expect(other_folder).to_have_css("opacity", "1")
    expect(trigger).to_have_css("opacity", "1")
    expect(shown_actions).to_have_css("opacity", "1")
    for title in ("Rename", "Archive", "Delete"):
        expect(shown_actions.get_by_role("button", name=title, exact=True)).to_be_visible()
    label_box = shown_label.bounding_box()
    actions_box = shown_actions.bounding_box()
    assert actions_box["x"] >= label_box["x"] + label_box["width"]
    assert label.evaluate("el => el.offsetLeft") == idle_label
    assert other_label.evaluate("el => el.offsetLeft") == other_idle_label
    capture_layout(state)
    if mode == "top":
        label.click()
    page.mouse.move(0, 0)
    expect(actions).to_have_css("opacity", "0")
    trigger.click()
    expect(field).to_have_value(git)
    expect(dialog.get_by_role("status")).to_have_text("✓ Git repo (main)")
    expect(save).to_be_enabled()
    expect(field).to_be_focused()
    assert field.evaluate("el => [el.selectionStart, el.selectionEnd]") == [0, len(git)]
    capture("git")

    expect(field).to_be_editable()
    arrow = dialog.get_by_role("button", name="Choose folder in File Explorer")
    box, icon = field.bounding_box(), arrow.bounding_box()
    assert 0 < box["x"] + box["width"] - icon["x"] - icon["width"] < 6
    assert box["y"] < icon["y"] < icon["y"] + icon["height"] < box["y"] + box["height"]
    choose(None)
    expect(dialog.get_by_role("status")).to_have_text("✓ Git repo (main)")
    expect(field).to_have_value(git)
    field.fill(missing)
    expect(dialog.get_by_role("alert")).to_have_text("Folder not found.")
    expect(field).to_have_attribute("aria-invalid", "true")
    expect(save).to_be_disabled()
    capture("invalid")
    field.press("Enter")
    assert saved == []

    with page.expect_request(lambda request: request_matches(request, "POST", flat + "x")):
        field.fill(flat + "x")
    expect(dialog.get_by_role("status")).to_have_text("Checking…")
    expect(field).to_be_editable()
    expect(save).to_be_disabled()
    capture("checking")
    with page.expect_event("requestfailed",
                           predicate=lambda request: request_matches(request, "POST", flat + "x")):
        with page.expect_request(lambda request: request_matches(request, "POST", flat)):
            choose(flat)
    expect(field).to_have_value(flat)
    expect(field).to_be_focused()
    expect(save).to_be_disabled()
    superseded, newest = pending
    assert superseded[1]["path"] == flat + "x"
    pending.clear()
    finish(*superseded)
    expect(dialog.get_by_role("status")).to_have_text("Checking…")
    finish(*newest)
    expect(dialog.get_by_role("status")).to_have_text("✓ Local folder")
    expect(field).not_to_have_attribute("aria-invalid", "true")
    capture("local")
    with page.expect_request(lambda request: request_matches(request, "PUT", flat)):
        field.press("Enter")
    expect(dialog.get_by_role("status")).to_have_text("Saving…")
    expect(field).to_be_disabled()
    expect(save).to_be_disabled()
    capture("saving")
    assert pending
    finish(*pending.pop(0))
    expect(dialog).to_have_count(0)
    expect(trigger).to_have_accessible_name(f"Local work folder — {flat}")
    expect(trigger).to_be_focused()

    with page.expect_request(lambda request: request_matches(request, "POST", flat)):
        open_editor()
    expect(field).to_be_editable()
    expect(save).to_be_disabled()
    finish(*pending.pop(0))
    expect(save).to_be_enabled()
    field.fill("")
    expect(dialog.get_by_role("status")).to_have_text("Leave empty and save to unlink.")
    expect(save).to_be_enabled()
    capture("empty")
    field.press("Escape")
    expect(dialog).to_have_count(0)
    expect(trigger).to_be_focused()
    assert len(saved) == 1
    with page.expect_request(lambda request: request_matches(request, "POST", flat)):
        open_editor()
    expect(field).to_be_editable()
    expect(save).to_be_disabled()
    finish(*pending.pop(0))
    expect(save).to_be_enabled()
    field.fill("")
    save.click()
    expect(dialog).to_have_count(0)
    expect(trigger).to_have_accessible_name("Local work folder")
    expect(trigger).to_have_class("channel-folder-button")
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
    field.fill(git)
    add = dialog.get_by_role("button", name="Add folder", exact=True)
    expect(add).to_have_text("+")
    expect(save).to_have_text("✓")
    left, right = add.bounding_box(), save.bounding_box()
    assert left["y"] == right["y"] and 0 <= right["x"] - left["x"] - left["width"] <= 10
    add.click()
    additional = dialog.get_by_label("Additional folder")
    expect(additional).to_be_focused()
    additional.fill(flat)
    dialog.locator("summary").click()
    instructions = dialog.get_by_label("Channel instructions in Markdown")
    instructions.fill("# Release\nCheck both directories before publishing.")
    expect(save).to_be_enabled()
    assert save.evaluate("button => button.scrollWidth <= button.clientWidth")
    if screenshots:
        dialog.screenshot(path=screenshots / f"channel-context-{mode}.png", animations="disabled")
    save.click()
    expect(dialog).to_have_count(0)
    expect(trigger).to_have_attribute("data-hint", re.compile("instructions.md"))
    assert contexts[-1]["paths"] == [git, flat]
    open_editor()
    expect(additional).to_have_value(flat)
    expect(instructions).to_have_value(contexts[-1]["instructions"])
    dialog.get_by_label("Remove folder link").last.click()
    field.fill("")
    save.click()
    expect(dialog).to_have_count(0)
    expect(trigger).to_have_attribute("data-hint", "Channel instructions.md")
    assert contexts[-1]["paths"] == [] and contexts[-1]["instructions"]
    open_editor()
    expect(instructions).to_have_value(contexts[-1]["instructions"])
    instructions.fill("")
    save.click()
    expect(dialog).to_have_count(0)
    expect(trigger).to_have_attribute("data-hint", "Local work folder")

    open_editor()
    with page.expect_request(lambda request: request_matches(request, "POST", r"C:\Projects\late")):
        choose(r"C:\Projects\late")
    expect(field).to_be_editable()
    late = pending.pop(0)
    settings["channels"] = ["general", "system", "aichat", "renamed", "other"]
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
    renamed = page.locator(f'{container} [data-channel="renamed"] .channel-folder-button')
    expect(renamed).to_have_accessible_name("Local work folder")
    assert len(saved) == 2
    assert not errors, errors


def main():
    root = Path(__file__).resolve().parents[2]
    assets = FolderTestServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    Thread(target=assets.serve_forever, daemon=True).start()
    output = os.environ.get("AICHAT_CHANNEL_TEST_SCREENSHOTS")
    screenshots = Path(output) if output else None
    if screenshots:
        screenshots.mkdir(parents=True, exist_ok=True)
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"),
            )
            for mode, width in (("top", 780), ("sidebar", 1100)):
                page = browser.new_page(viewport={"width": width, "height": 740})
                url = f"http://127.0.0.1:{assets.server_port}/static/index.html"
                check_popover(page, url, mode, screenshots)
                page.close()
                page = browser.new_page(viewport={"width": width, "height": 740})
                check_open(page, url, mode, screenshots)
                page.close()
            browser.close()
    finally:
        assets.shutdown()
        assets.server_close()
    print("PASS: channel folder editor, Explorer timing, deduplication, and error states in tabs and sidebar")


if __name__ == "__main__":
    main()
