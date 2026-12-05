"""Headless Rules panel regression with the approved HTTP and WebSocket contract."""

import argparse
import json
import mimetypes
import re
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://127.0.0.1:8121"
FAILED_TEXT = "#all Keep Unicode café\n#invalid Unrecognized"
IMPORT_TEXT = "#worker Inspect paths\n#leader Report blockers\n#worker Keep Unicode café\n#leader Send updates"
EXPORT_TEXT = "#worker Keep Unicode café\n#worker Inspect paths\n#all Send updates\n#worker Retire this rule\n"


def change(kind, text, old_line, new_line, old_tag, new_tag):
    return dict(kind=kind, text=text, old_line=old_line, new_line=new_line,
                old_tag=old_tag, new_tag=new_tag)


CHANGES = [
    change("reorder", "Inspect paths", 2, 1, "#worker", "#worker"),
    change("add", "Report blockers", None, 2, None, "#leader"),
    change("reorder", "Keep Unicode café", 1, 3, "#worker", "#worker"),
    change("role", "Send updates", 3, 4, "#all", "#leader"),
    change("archive", "Retire this rule", 4, None, "#worker", None),
]
RULES = [
    {"id": 9, "status": "active", "text": "Keep Unicode café", "roles": ["worker"]},
    {"id": 2, "status": "active", "text": "Inspect paths", "roles": ["worker"]},
    {"id": 1, "status": "active", "text": "Send updates"},
    {"id": 3, "status": "active", "text": "Retire this rule", "roles": ["worker"]},
    {"id": 4, "status": "draft", "text": "Existing draft"},
    {"id": 5, "status": "archived", "text": "Earlier archive"},
]
APPLIED_RULES = [
    RULES[1],
    {"id": 6, "status": "active", "text": "Report blockers", "roles": ["leader"]},
    RULES[0],
    {**RULES[2], "roles": ["leader"]},
    {**RULES[3], "status": "archived"},
    *RULES[4:],
]


def check(browser, screenshots):
    page = browser.new_page(viewport={"width": 1220, "height": 860}, reduced_motion="reduce")
    applied = []
    sockets = []
    page_errors = []
    epoch = 10
    export_error = False

    def route_http(route):
        url = urlsplit(route.request.url)
        path = url.path
        if url.netloc == "cdn.jsdelivr.net" and path.endswith("/marked.min.js"):
            route.fulfill(path=ROOT / "tests/fixtures/marked-12.0.2.min.js", content_type="text/javascript")
        elif f"{url.scheme}://{url.netloc}" != ORIGIN:
            route.abort()
        elif path in ("/", "/favicon.ico") or path.startswith("/static/"):
            file = ROOT / ("static/index.html" if path == "/" else path.lstrip("/"))
            if not file.is_file():
                route.fulfill(status=404)
                return
            media_type = "text/javascript" if file.suffix == ".js" else mimetypes.guess_type(file.name)[0]
            route.fulfill(path=file, content_type=media_type)
        elif path == "/api/rules/export":
            assert route.request.headers["x-session-token"] == "rules-fixture"
            if export_error:
                route.fulfill(status=422, json={"errors": [
                    {"line": 1, "message": "Active rule #1: uses an unsupported tag."},
                ]})
            else:
                route.fulfill(body=EXPORT_TEXT, content_type="text/plain; charset=utf-8")
        elif path == "/api/rules/import/preview":
            assert route.request.headers["x-session-token"] == "rules-fixture"
            text = route.request.post_data_json["text"]
            if text == FAILED_TEXT:
                route.fulfill(status=422, json={"errors": [{"line": 2, "message": "Unknown tag #invalid."}]})
            elif text == EXPORT_TEXT:
                route.fulfill(json=dict(epoch=epoch, active_count=4, changes=[],
                                        summary=dict(added=0, archived=0, changed=0, unchanged=4)))
            else:
                assert text == IMPORT_TEXT
                route.fulfill(json=dict(epoch=epoch, active_count=4, changes=CHANGES,
                                        summary=dict(added=1, archived=1, changed=3, unchanged=0)))
        elif path == "/api/rules/import/apply":
            assert route.request.headers["x-session-token"] == "rules-fixture"
            posted = route.request.post_data_json
            applied.append(posted)
            if posted["epoch"] < epoch:
                route.fulfill(status=409, json={"error": "Rules changed"})
            elif len(applied) == 2:
                route.fulfill(status=500, json={"error": "Write failed"})
            else:
                route.fulfill(json=dict(epoch=epoch + 1, active_count=4, changed=True))
                sockets[0].send(json.dumps({"type": "rules", "data": APPLIED_RULES}))
        else:
            route.fulfill(json={})

    page.route("**/*", route_http)
    page.route_web_socket(re.compile(r"/ws\?"), lambda socket: sockets.append(socket))
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    page.add_init_script("window.__SESSION_TOKEN__ = 'rules-fixture'; localStorage.setItem('help_seen', '1')")
    page.goto(ORIGIN)
    page.locator("#rules-toggle").click()
    panel = page.locator("#rules-panel")
    drawer = panel.locator("#rules-import-drawer")
    toggle = panel.get_by_role("button", name="Import rules (.txt)")
    export = panel.get_by_role("button", name="Export active rules (.txt)")
    expect(export).to_be_disabled()
    assert sockets, page_errors
    sockets[0].send(json.dumps({"type": "rules", "data": RULES}))
    expect(export).to_be_enabled()

    with page.expect_download() as exported:
        export.click()
    assert exported.value.suggested_filename == "dchatroom-rules.txt"
    assert exported.value.path().read_bytes() == EXPORT_TEXT.encode("utf-8")
    expect(panel.locator("#rules-transfer-status")).to_have_text(
        "Exported 4 active rules to dchatroom-rules.txt")
    export_error = True
    export.click()
    expect(panel.locator("#rules-transfer-error")).to_contain_text("Active rule #1")

    panel.get_by_role("button", name="Add Rule").click()
    draft = panel.locator(".rule-create-text")
    draft.fill("Unsubmitted draft")
    panel.get_by_role("button", name="Active | All", exact=False).click()
    page.locator("#input").fill("Unsent chat message")
    toggle.press("Enter")
    textarea = drawer.get_by_role("textbox", name="Active rules text")
    expect(textarea).to_be_focused()
    expect(page.locator("#timeline")).to_be_visible()
    expect(drawer.get_by_role("button", name="Preview changes")).to_be_disabled()
    textarea.fill(FAILED_TEXT)
    sockets[0].send(json.dumps({"type": "rules", "data": RULES}))
    expect(textarea).to_have_value(FAILED_TEXT)
    expect(textarea).to_be_focused()
    expect(draft).to_have_value("Unsubmitted draft")
    expect(panel.get_by_role("button", name="Active | All", exact=False)).to_have_attribute("aria-expanded", "true")
    expect(page.locator("#input")).to_have_value("Unsent chat message")
    drawer.get_by_role("button", name="Preview changes").click()
    error = drawer.get_by_role("alert")
    expect(error).to_be_focused()
    expect(error).to_contain_text("Unknown tag #invalid")
    expect(drawer.get_by_role("button", name="Apply 4 rules")).to_have_count(0)
    expect(textarea).to_have_value(FAILED_TEXT)
    error.get_by_role("button", name="Line 2").click()
    expect(textarea).to_be_focused()
    assert textarea.evaluate("e => e.value.slice(e.selectionStart, e.selectionEnd)") == "#invalid Unrecognized"
    if screenshots:
        panel.screenshot(path=screenshots / "job121-validation.png")
    textarea.press("Escape")
    expect(toggle).to_be_focused()
    expect(drawer).to_be_hidden()

    toggle.click()
    file_input = drawer.locator('input[type="file"]')
    file_input.set_input_files(dict(name="invalid.txt", mimeType="text/plain", buffer=b"\xff"))
    expect(error).to_contain_text("Could not read this file as UTF-8 text")
    file_input.set_input_files(
        dict(name="rules.txt", mimeType="text/plain", buffer=b"\xef\xbb\xbf" + EXPORT_TEXT.encode("utf-8")))
    expect(textarea).to_have_value(EXPORT_TEXT)
    drawer.get_by_role("button", name="Preview changes").click()
    apply = drawer.get_by_role("button", name="Apply 4 rules")
    expect(apply).to_be_disabled()
    expect(drawer.get_by_text("The imported list matches", exact=False)).to_be_visible()
    drawer.get_by_role("button", name="Edit text").click()
    expect(textarea).to_have_value(EXPORT_TEXT)
    expect(textarea).to_be_focused()
    textarea.fill(IMPORT_TEXT)
    drawer.get_by_role("button", name="Preview changes").click()
    expect(drawer.get_by_role("heading", name="Preview import · 4 active rules")).to_be_focused()
    expect(drawer.locator("#rules-import-diff > li")).to_have_count(5)
    expect(drawer.locator("#rules-import-diff")).to_contain_text("#all → #leader")
    expect(drawer.locator("#rules-import-diff")).to_contain_text("was #4")
    expect(drawer.locator("#rules-import-preservation")).to_contain_text("archive history (1 → 2)")
    assert applied == []
    if screenshots:
        panel.screenshot(path=screenshots / "job121-preview.png")

    panel.evaluate("e => e.style.setProperty('--panel-size', '260px')")
    assert panel.bounding_box()["width"] == 260
    buttons_fit = panel.locator(".side-panel-header").evaluate("""header => {
        const box = header.getBoundingClientRect();
        return [...header.querySelectorAll('button')].every(button => {
            const rect = button.getBoundingClientRect();
            return rect.left >= box.left && rect.right <= box.right && rect.width === 26;
        });
    }""")
    assert buttons_fit
    expect(apply).to_be_in_viewport()
    if screenshots:
        panel.screenshot(path=screenshots / "job121-preview-260px.png")

    epoch += 1
    apply.click()
    expect(error).to_contain_text("Preview again before applying")
    expect(textarea).to_have_value(IMPORT_TEXT)
    drawer.get_by_role("button", name="Preview changes").click()
    apply.click()
    expect(error).to_contain_text("Write failed")
    expect(apply).to_be_enabled()
    apply.click()
    expect(toggle).to_be_focused()
    expect(drawer).to_be_hidden()
    expect(panel.locator("#rules-transfer-status")).to_have_text("Applied 4 active rules (1 added, 1 archived).")
    expect(panel.get_by_role("button", name="Archive (2)")).to_be_attached()
    worker_header = panel.get_by_role("button", name="Active | worker (2)")
    worker_header.click()
    worker_group_id = worker_header.get_attribute("aria-controls")
    expect(panel.locator(f'[id="{worker_group_id}"] .rule-text')).to_have_text([
        "1. Inspect paths", "3. Keep Unicode café",
    ])
    expect(draft).to_have_value("Unsubmitted draft")
    expect(page.locator("#input")).to_have_value("Unsent chat message")
    assert applied == [dict(text=IMPORT_TEXT, epoch=value) for value in (10, 11, 11)]
    assert not page_errors, page_errors
    page.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        check(browser, args.screenshots)
        browser.close()
    print("PASS: export, paste/file import, validation, stale/write recovery, active card order, focus, and 260px layout")
