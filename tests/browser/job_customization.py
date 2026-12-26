"""Synthetic chat customization requests in isolated headless Chromium."""
import os
from functools import partial
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from chat_composer import FixtureServer
from side_panels import QuietHandler, mock_chat_routes


def check(page, url):
    errors, requests = [], []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    mock_chat_routes(page, lambda socket: None)
    state = dict(channel="dtu", version=1, active=False, can_activate=False,
                 minutes=30, tag="UI", existing_changed=0, reviewer="Reviewer")
    status = 200

    def command(route):
        body = route.request.post_data_json
        requests.append(body)
        action = body["action"]
        assert route.request.method == "POST" and body["channel"] == "dtu"
        if action == "preview":
            assert body["text"] == ("Require independent review for new UI Jobs. "
                                    "Escalate after 30 minutes and show overdue reviews.")
        else:
            assert body["version"] == state["version"]
        if status != 200:
            return route.fulfill(status=status, json={})
        if action in ("activate", "undo"):
            assert state["can_activate"]
            state.update(active=action == "activate", version=state["version"] + 1)
        result = state.copy()
        if action == "simulate":
            result["simulation"] = [dict(minute=m, overdue=m == 30, alerts=int(m == 30),
                                         can_close=False) for m in (0, 29, 30)]
        route.fulfill(json=result)

    page.route("**/api/jobs/customization", command)
    page.goto(url)
    page.evaluate("async () => { await jobsBoardReady; activeChannel = 'dtu' }")
    expect(page.locator("#jobs-customize")).to_have_count(1)
    assert page.locator("#jobs-customize").evaluate("el => el.hidden")
    page.evaluate("window.Jobs.customize()")
    assert not requests
    page.evaluate("Hub.emit('settings', {data:{job_customization_enabled:true}})")
    if page.evaluate("!!window.JobsPanel"):
        page.evaluate("""() => {
            Hub.emit('jobs', {data:[41,42].map(id => ({
                id, title:'Example ' + id, channel:'dtu', status:'done',
                workflow:{id:'independent_review', state:'awaiting_review', overdue:id === 41}
            }))});
            window.JobsPanel.setMode('new');
        }""")
        page.click("#jobs-toggle")
        page.click("#jobs-reviews")
        cards = page.locator("#jobs-list .job-card")
        expect(cards).to_have_count(2)
        page.click("#jobs-overdue")
        expect(cards).to_have_count(1)
        expect(cards).to_have_attribute("data-id", "41")
        page.click("#jobs-customize")
    else:
        page.evaluate("window.Jobs.customize()")
    dialog = page.locator("#job-customization")

    def button(name):
        return dialog.get_by_role("button", name=name, exact=True)

    expect(dialog).to_contain_text("New Jobs tagged UI in #dtu")
    button("Simulate 30 minutes").click()
    expect(dialog).to_contain_text("No alert")
    expect(dialog).to_contain_text("Overdue · 1 alert")
    expect(dialog).to_contain_text("Blocked")
    expect(button("Approve & activate")).to_be_disabled()
    assert [r["action"] for r in requests] == ["preview", "simulate"]
    button("Cancel").click()
    expect(dialog).to_have_count(0)
    state["can_activate"] = True
    if page.evaluate("!!window.JobsPanel"):
        page.click("#jobs-panel-switch")
        page.click("#jobs-customize")
    else:
        page.evaluate("window.Jobs.customize()")
    button("Simulate 30 minutes").click()
    expect(button("Approve & activate")).to_be_enabled()
    status = 409
    button("Approve & activate").click()
    expect(dialog).to_contain_text("rules changed")
    expect(button("Approve & activate")).to_have_count(0)
    status = 200
    button("Refresh preview").click()
    button("Simulate 30 minutes").click()
    button("Approve & activate").click()
    expect(dialog).to_contain_text("v2 · Active")
    button("Preview undo").click()
    expect(dialog).to_contain_text("replies, approvals and history")
    assert state["active"]
    status = 403
    button("Confirm undo").click()
    expect(dialog).to_contain_text("do not have access")
    assert state["active"]
    status = 200
    button("Refresh preview").click()
    button("Preview undo").click()
    button("Confirm undo").click()
    expect(dialog).to_contain_text("Previous rules restored")
    assert state["version"] == 3 and not state["active"]
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
    page.evaluate("setJobsEnabled(false)")
    expect(dialog).to_have_count(0)
    assert not errors, errors


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    with FixtureServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root))) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"))
                for width in (1200, 650, 360):
                    page = browser.new_page(viewport={"width": width, "height": 740})
                    page.set_default_timeout(4000)
                    check(page, f"http://127.0.0.1:{server.server_port}/static/index.html")
                    page.close()
                browser.close()
        finally:
            server.shutdown()
    print("PASS: Job customization preview, permissions, simulation, stale version and undo")
