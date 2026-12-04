"""Exercise Job waiting controls through the browser and the agreed HTTP/WS shapes."""

import argparse
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from side_panels import mock_chat_routes

ORIGIN = "http://dchatroom.test"
ROOT = Path(__file__).resolve().parents[2]


def check_waiting(page, theme, panel_width, screenshots):
    jobs = [
        {"id": 10, "title": "Waiting Job", "status": "done", "waiting_on": "Derek"},
        {"id": 11, "title": "Open target", "status": "done"},
        {"id": 12, "title": "Previously completed", "status": "archived"},
        {
            "id": 13, "title": "Cyclic target", "status": "done",
            "wait_target": {"kind": "job", "status": "waiting", "job_id": 10},
        },
    ]
    source = jobs[0]
    sockets, requests, errors = [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    mock_chat_routes(page, lambda socket: sockets.append(socket))
    page.route(f"{ORIGIN}/static/**", lambda route: route.fulfill(
        path=ROOT / urlsplit(route.request.url).path.lstrip("/"),
    ))
    page.add_init_script("window.__SESSION_TOKEN__ = 'browser-test-token';")

    def send_update(**fields):
        source.clear()
        source.update(id=10, title="Waiting Job", status="done", **fields)
        sockets[-1].send(json.dumps({"type": "job", "action": "update", "data": source}))

    def patch(route):
        assert route.request.method == "PATCH"
        assert route.request.headers["x-session-token"] == "browser-test-token"
        body = route.request.post_data_json
        requests.append(body)
        if len(requests) == 1:
            route.fulfill(status=409, json={"error": "This would create a cycle"})
            return
        waiting = body.get("wait_target")
        response = {**source, "waiting_on": body.get("waiting_on")}
        response.pop("wait_target", None)
        if waiting:
            response["wait_target"] = {**waiting, "status": "waiting"} if waiting["kind"] == "job" else waiting
        source.clear()
        source.update(response)
        route.fulfill(json=response)

    page.route("**/api/jobs/10", patch)
    page.goto(f"{ORIGIN}/static/index.html")
    page.wait_for_function("() => Boolean(window.Jobs && composer?.mentions && jobsBoard && jobDetail)")
    page.evaluate("""({theme, jobs}) => {
        document.documentElement.dataset.theme = theme;
        window.username = 'Derek';
        applyAgentConfig({worker: {label: 'Worker', color: '#60a5fa'}});
        Hub.emit('jobs', {data: jobs});
    }""", {"theme": theme, "jobs": jobs})
    page.locator("#jobs-toggle").click()
    panel = page.locator("#jobs-panel")
    panel.evaluate("(panel, width) => panel.style.setProperty('--panel-size', width)", f"{panel_width}px")

    def capture(name):
        if screenshots:
            panel.screenshot(path=screenshots / f"{theme}-{name}.png", animations="disabled")

    def capture_board(name, label):
        if screenshots:
            panel.get_by_role("button", name="Back to Jobs").click()
            expect(panel.locator('.job-card[data-id="10"]').get_by_role("img", name=label)).to_be_visible()
            capture(name)
            panel.get_by_role("button", name="Job #10: Waiting Job").click()

    panel.get_by_role("button", name="Job #10: Waiting Job").click()
    expect(panel.locator(".job-waiting-current")).to_contain_text("Waiting on: Derek")
    toggle = panel.get_by_role("button", name="Set Waiting on")
    toggle.press("Enter")
    picker = panel.get_by_role("region", name="Waiting on")
    expect(picker.get_by_role("button", name="Person", exact=True)).to_be_focused()
    picker.get_by_role("button", name="Job #", exact=True).press("Enter")
    expect(picker.get_by_role("tooltip")).to_have_text("Clears when the target Job completes.")
    assert picker.get_by_role("tooltip").evaluate("""el => {
        const box = el.getBoundingClientRect();
        const picker = el.closest('#job-waiting-picker').getBoundingClientRect();
        const modes = el.previousElementSibling.getBoundingClientRect();
        return box.left >= picker.left && box.right <= picker.right && box.top >= modes.bottom;
    }""")
    assert len(set(picker.locator("[data-wait-mode]").evaluate_all("els => els.map(el => el.clientHeight)"))) == 1
    expect(picker.get_by_role("button", name="#10 Waiting Job This Job")).to_be_disabled()
    expect(picker.get_by_role("button", name="#12 Previously completed Closed")).to_be_disabled()
    expect(picker.get_by_role("button", name="#13 Cyclic target Would create a cycle")).to_be_disabled()
    capture("1-job-picker")
    search = picker.get_by_role("searchbox", name="Filter Jobs by number or title")
    search.fill("Open TARGET")
    expect(picker.locator(".job-wait-candidate")).to_have_count(1)
    candidate = picker.get_by_role("button", name="#11 Open target Active")
    search.press("Tab")
    expect(candidate).to_be_focused()
    candidate.press("Enter")
    expect(picker.get_by_role("alert")).to_have_text("This would create a cycle")
    candidate.press("Enter")
    expect(picker).to_be_hidden()
    expect(toggle).to_be_focused()
    assert requests[:2] == [{"wait_target": {"kind": "job", "job_id": 11}}] * 2

    header_link = panel.locator(".job-waiting-current").get_by_role("link", name="Waiting on Job #11")
    header_link.focus()
    expect(header_link).to_have_accessible_description("Open target. Open target Job. Clears when completed.")
    assert "Clears when completed" in header_link.evaluate("el => getComputedStyle(el, '::after').content")
    capture("3-open-detail")
    header_link.press("Enter")
    expect(panel.locator("#jobs-conv-title")).to_have_text("Open target")
    panel.get_by_role("button", name="Back to Jobs").click()
    card = panel.locator('.job-card[data-id="10"]')
    card_link = card.get_by_role("link", name="Waiting on Job #11")
    card_link.hover()
    tooltip = page.locator(".job-card-tooltip")
    expect(tooltip).to_contain_text("Clears when completed.")
    assert tooltip.evaluate("""el => {
        const bounds = el.getBoundingClientRect();
        const panel = document.getElementById('jobs-panel').getBoundingClientRect();
        return bounds.left >= panel.left && bounds.right <= panel.right;
    }""")
    capture("4-open-card")
    card_link.click()
    expect(panel.locator("#jobs-conv-title")).to_have_text("Open target")
    panel.get_by_role("button", name="Back to Jobs").click()
    panel.get_by_role("button", name="Job #10: Waiting Job").click()

    send_update(waiting_on=None, wait_target={"kind": "job", "status": "cancelled", "job_id": 11})
    warning = panel.locator(".job-waiting-current").get_by_role("img", name="Waiting on Job #11 (cancelled)")
    expect(warning).to_be_visible()
    expect(warning).to_have_accessible_description("The target Job was cancelled. Review and update Waiting on.")
    capture("5-cancelled-detail")
    capture_board("5b-cancelled-card", "Waiting on Job #11 (cancelled)")
    send_update(waiting_on=None, wait_target={"kind": "job", "status": "deleted"})
    expect(panel.get_by_role("img", name="Waiting on Job (deleted)")).to_be_visible()
    expect(panel.locator(".job-waiting-current a")).to_have_count(0)
    capture("6-deleted-detail")
    capture_board("6b-deleted-card", "Waiting on Job (deleted)")
    send_update(waiting_on=None, wait_target={"kind": "job", "status": "waiting"})
    expect(panel.get_by_role("img", name="Waiting on Job", exact=True)).to_be_visible()
    expect(panel.locator(".job-waiting-current a")).to_have_count(0)

    toggle.press("Enter")
    picker.get_by_role("button", name="Server restart", exact=True).press("Enter")
    expect(picker.get_by_role("tooltip")).to_have_text("Server restart")
    restart = picker.get_by_role("button", name="Wait for next server restart")
    expect(restart).to_have_accessible_description(
        "Clears automatically when the next server starts successfully and is ready, then wakes the assignee."
    )
    capture("2-restart-picker")
    restart.press("Enter")
    expect(panel.get_by_role("img", name="Waiting on server restart")).to_be_visible()
    capture("7-restart-detail")
    capture_board("7b-restart-card", "Waiting on server restart")
    assert requests[-1] == {"wait_target": {"kind": "server_restart"}}
    toggle.press("Enter")
    expect(picker.get_by_role("button", name="Server restart", exact=True)).to_be_focused()
    picker.get_by_role("button", name="Clear Waiting on").press("Enter")
    expect(panel.locator(".job-waiting-current")).to_be_empty()
    assert requests[-1] == {"waiting_on": None}

    toggle.press("Enter")
    picker.get_by_role("combobox", name="Person to wait on").select_option("worker")
    picker.get_by_role("button", name="Select", exact=True).press("Enter")
    expect(panel.locator(".job-waiting-current")).to_contain_text("Waiting on: Worker")
    assert requests[-1] == {"waiting_on": "worker"}
    toggle.press("Enter")
    page.keyboard.press("Escape")
    expect(picker).to_be_hidden()
    expect(toggle).to_be_focused()

    send_update(waiting_on=None, wait_target={"kind": "server_restart"})
    expect(panel.get_by_role("img", name="Waiting on server restart")).to_be_visible()
    send_update(waiting_on=None)
    sockets[-1].send(json.dumps({"type": "job", "action": "message", "data": {
        "job_id": 10, "message": {"id": 1, "sender": "system", "type": "system",
                                  "text": "Waiting on Server restart cleared (server ready)"},
    }}))
    expect(panel.locator(".job-waiting-current")).to_be_empty()
    expect(panel.get_by_text("Waiting on Server restart cleared (server ready)", exact=True)).to_be_visible()
    capture("8-audit-line")
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("DCHATROOM_TEST_BROWSER"))
        for theme in ("light", "dark"):
            for width, panel_width in ((430, 260), (1280, 420)):
                page = browser.new_page(viewport={"width": width, "height": 850}, reduced_motion="reduce")
                page.set_default_timeout(5000)
                check_waiting(page, theme, panel_width, args.screenshots if panel_width == 260 else None)
                page.close()
        browser.close()
    print("PASS: Waiting on picker and badges in four light/dark and narrow/wide layouts")


if __name__ == "__main__":
    main()
