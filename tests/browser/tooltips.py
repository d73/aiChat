"""Check the shared 500 ms hint behavior with an isolated chat fixture."""
import json
import os
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from side_panels import QuietHandler, mock_chat_routes


def check(page, url):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("if (!sessionStorage.getItem('guest')) window.__SESSION_TOKEN__='fixture-token'")
    sockets = []

    def connect(socket):
        sockets.append(socket)
        socket.send(json.dumps({"type": "settings", "data": {
            "username": "Reviewer", "channels": ["general", "work"],
            "ui_prefs": {"sidebar_mode": "sidebar", "channel_attention": "highlight"},
        }}))
        socket.send(json.dumps({"type": "history_complete", "has_more": {}}))

    mock_chat_routes(page, connect)
    page.goto(url)
    settings = page.locator("#settings-toggle")
    hint = page.locator(".app-hint")
    expect(settings).to_be_visible()
    expect(settings).to_have_accessible_name("Settings")
    assert settings.get_attribute("title") is None
    # A visible box can still be painted behind the padded header.
    page.locator("#agent-status").evaluate("""row => {
        const pill = document.createElement("button");
        pill.className = "status-pill";
        pill.dataset.hint = "Idle";
        pill.innerHTML = '<span class="status-dot"></span><span class="status-label">Reviewer</span>';
        row.append(pill);
    }""")
    pill = page.locator('#agent-status [data-hint="Idle"]')
    pill.hover()
    expect(hint).to_have_text("Idle")
    assert hint.evaluate("""tip => {
        const rect = tip.getBoundingClientRect();
        return document.elementFromPoint(rect.left + rect.width / 2, rect.top + 2) === tip;
    }""")
    pill.evaluate("el => el.remove()")
    expect(hint).to_have_count(0)
    settings.hover()
    page.wait_for_timeout(400)
    expect(hint).to_have_count(0, timeout=50)
    expect(hint).to_have_text("Settings", timeout=220)
    page.keyboard.press("Escape")
    expect(hint).to_have_count(0)
    page.mouse.move(0, 0)
    page.keyboard.press("Tab")
    settings.focus()
    expect(hint).to_have_text("Settings")
    settings.blur()
    expect(hint).to_have_count(0)
    settings.click()
    grip = page.locator(".side-panel-grip[aria-controls=settings-bar]")
    grip.hover()
    page.wait_for_timeout(650)
    expect(hint).to_have_count(0)
    assert grip.get_attribute("title") is None
    expect(grip).to_have_accessible_name("Resize Settings")
    page.evaluate("""() => {
        const probe = document.createElement('button');
        probe.id = 'hint-probe';
        probe.style.cssText = 'position:fixed;left:50px;top:100px;z-index:9999;white-space:nowrap;overflow:hidden';
        probe.dataset.hint = probe.textContent = 'Full label';
        document.body.append(probe);
    }""")
    probe = page.locator("#hint-probe")
    probe.hover()
    page.wait_for_timeout(650)
    expect(hint).to_have_count(0)
    page.mouse.move(0, 0)
    probe.evaluate("el => el.style.width = '30px'")
    probe.hover()
    expect(hint).to_have_text("Full label")
    probe.evaluate("el => el.remove()")
    expect(hint).to_have_count(0)
    assert not errors, errors


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root))) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"))
                for width in (1100, 650):
                    page = browser.new_page(viewport={"width": width, "height": 740})
                    page.set_default_timeout(5000)
                    check(page, f"http://127.0.0.1:{server.server_port}/static/index.html")
                    page.close()
                browser.close()
        finally:
            server.shutdown()
    print("PASS: delay, keyboard, removal, accessible names, overflow and cleanup")
