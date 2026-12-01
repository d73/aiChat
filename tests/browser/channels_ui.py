"""Verify the shared channel rename UI in tabs and in the sidebar."""

import json
import os
import re
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from side_panels import QuietHandler, mock_chat_routes


def check_channels(page, url, mode):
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
            if frame["type"] == "channel_rename":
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
    page.goto(url)
    page.wait_for_function("soundEnabled")
    sidebar = mode == "sidebar"
    container = page.locator("#channel-sidebar-list" if sidebar else "#channel-tabs")
    entry = ".channel-sidebar-row" if sidebar else ".channel-tab"
    work = container.locator(f'{entry}[data-channel="work"]')
    expect(work).to_be_visible()
    assert container.locator(entry).evaluate_all("rows => rows.map(row => row.dataset.channel)") == [
        "general", "work", "zeta",
    ]
    send({"type": "message", "data": {
        "id": 55, "type": "chat", "sender": "codex", "text": "@Reviewer please review",
        "channel": "work", "timestamp": 1796148000,
    }})
    expect(work).to_have_attribute("title", "Needs your input: unread mention of you")
    work.press("Enter")
    expect(work).to_have_class(re.compile(r"\bactive\b"))
    expect(work).not_to_have_class(re.compile(r"\bneeds-you\b"))

    def open_action(channel, title):
        if sidebar:
            channel.hover()
        else:
            channel.press("Enter")
        channel.get_by_title(title, exact=True).press("Enter")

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
    renamed.get_by_title("Confirm delete", exact=True).press("Enter")
    expect(renamed).to_have_count(0)
    expect(container.locator(f'{entry}[data-channel="general"]')).to_have_class(re.compile(r"\bactive\b"))
    assert actions[-1] == {"type": "channel_delete", "name": "review-notes"}
    assert not errors, errors


def main():
    root = Path(__file__).resolve().parents[2]
    assets = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    Thread(target=assets.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=os.environ.get("AGENTCHATTR_TEST_BROWSER"),
            )
            url = f"http://127.0.0.1:{assets.server_port}/static/index.html"
            check_channels(browser.new_page(viewport={"width": 650, "height": 740}), url, "top")
            check_channels(browser.new_page(viewport={"width": 1100, "height": 740}), url, "sidebar")
            browser.close()
        print("PASS: channel ordering, attention, and keyboard rename/delete in tabs and sidebar")
    finally:
        assets.shutdown()
        assets.server_close()


if __name__ == "__main__":
    main()
