"""Exercise Job waiting controls through the browser and the agreed HTTP/WS shapes."""

import argparse
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from side_panels import mock_chat_routes

ORIGIN = "http://aichat.test"
ROOT = Path(__file__).resolve().parents[2]


def check_waiting(page, theme, panel_width, screenshots):
    jobs = [
        {"id": 20, "title": "Another target", "status": "open", "channel": "general"},
        {"id": 10, "title": "Waiting Job", "status": "done", "waiting_on": "Derek",
         "assignee": "worker", "channel": "general"},
        {"id": 13, "title": "Cyclic target", "status": "done", "channel": "general",
         "wait_target": {"kind": "job", "status": "waiting", "job_id": 10}},
        {"id": 12, "title": "Previously completed", "status": "archived", "channel": "general",
         "lifecycle": {"core_id": "core.closed", "close_outcome": "completed", "version": 1}},
        {"id": 11, "title": "Open target", "status": "done", "channel": "general"},
        {"id": 14, "title": "Cancelled target", "status": "done", "channel": "general",
         "lifecycle": {"core_id": "core.closed", "close_outcome": "cancelled", "version": 1}},
        {"id": 15, "title": "Legacy archived target", "status": "archived", "channel": "general"},
    ]
    source = jobs[1]
    sockets, requests, errors = [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    mock_chat_routes(page, lambda socket: sockets.append(socket))
    page.route(f"{ORIGIN}/static/**", lambda route: route.fulfill(
        path=ROOT / urlsplit(route.request.url).path.lstrip("/"),
    ))
    page.add_init_script("window.__SESSION_TOKEN__ = 'browser-test-token';")

    def publish_job(job):
        sockets[-1].send(json.dumps({"type": "job", "action": "update", "data": job}))

    def update_target(job):
        publish_job(job)
        page.wait_for_function(
            "({id, status}) => jobsData.some(job => job.id === id && job.status === status)",
            arg=job,
        )

    def send_update(**fields):
        source.update(waiting_on=None, **fields)
        if "wait_target" not in fields:
            source.pop("wait_target", None)
        publish_job(source)

    def patch(route):
        assert route.request.method == "PATCH"
        assert route.request.headers["x-session-token"] == "browser-test-token"
        body = route.request.post_data_json
        requests.append(body)
        if len(requests) == 1:
            route.fulfill(status=409, json={"error": "The target Job is closed."})
            return
        if "wait_target" in body:
            target = body["wait_target"]
            source.update(waiting_on=None, wait_target=target if target["kind"] == "server_restart"
                          else {**target, "status": "waiting"})
        else:
            if "waiting_on" in body:
                source.pop("wait_target", None)
            source.update(body)
        route.fulfill(json=source)

    page.route("**/api/jobs/10", patch)
    page.goto(f"{ORIGIN}/static/index.html")
    page.wait_for_function("() => Boolean(window.Jobs && composer?.mentions && jobsBoard && jobDetail)")
    page.evaluate("""({theme, jobs}) => {
        document.documentElement.dataset.theme = theme;
        applyAgentConfig({
            worker: {label: 'Worker', color: '#60a5fa'},
            agy: {label: 'Agy', color: '#8b5cf6'},
            codex: {label: 'Codex', color: '#10b981'},
        });
        Hub.emit('jobs', {data: jobs});
    }""", {"theme": theme, "jobs": jobs})
    expect(page.locator("#jobs-panel")).to_have_js_property("inert", True)
    page.locator("#jobs-toggle").click()
    panel = page.locator("#jobs-panel")
    panel.evaluate("(panel, width) => panel.style.setProperty('--panel-size', width)", f"{panel_width}px")

    def capture(name):
        if screenshots:
            panel.screenshot(path=screenshots / f"{theme}-{name}.png", animations="disabled")

    card = panel.get_by_role("button", name="Job #10: Waiting Job")
    capture("1-jobs-list")
    card.click()
    back = panel.get_by_role("button", name="Back to Jobs")
    expect(back).to_be_focused()
    expect(back).to_have_text("")
    expect(back).to_have_attribute("data-hint", "Back to Jobs (Esc)")
    expect(back).to_have_attribute("aria-keyshortcuts", "Escape")
    expect(panel.locator("#job-detail-id")).to_have_text("#10")
    expect(panel.locator("#job-detail-status")).to_have_class("job-status-dot done")
    expect(panel.get_by_role("link", name="#general")).to_be_visible()
    header = panel.locator(".jobs-conv-header").bounding_box()
    close = panel.get_by_role("button", name="Close Jobs").bounding_box()
    assert 0 <= header["x"] + header["width"] - close["x"] - close["width"] <= 16
    capture("2-active-job")
    title = panel.locator("#jobs-conv-title")
    arrow = back.bounding_box()
    assert arrow["x"] < panel.locator("#job-detail-status").bounding_box()["x"]
    assert abs(arrow["y"] + arrow["height"] / 2 - close["y"] - close["height"] / 2) < 1
    assert title.bounding_box()["y"] >= arrow["y"] + arrow["height"]
    assert title.evaluate("el => el.parentElement.childElementCount === 1")
    title.press("Enter")
    expect(title.get_by_role("textbox")).to_be_focused()
    title.get_by_role("textbox").press("Escape")
    expect(title).to_have_text("Waiting Job")

    state = panel.locator("#job-detail-state")
    channel = panel.locator("#job-detail-channel")
    expect(channel).to_have_attribute("data-hint", channel.inner_text())
    original = channel.inner_text()
    channel.evaluate("node => node.textContent = '#' + 'long-channel'.repeat(10)")
    label, pill = channel.bounding_box(), state.bounding_box()
    assert label["x"] + label["width"] <= pill["x"] < close["x"] - pill["width"]
    assert abs(pill["y"] + pill["height"] / 2 - close["y"] - close["height"] / 2) < 1
    channel.evaluate("(node, text) => node.textContent = text", original)
    state.press("ArrowDown")
    state_list = panel.get_by_role("listbox", name="State")
    expect(state_list.get_by_role("option")).to_have_text(["To Do", "Active", "Closed"])
    expect(state_list.get_by_role("option", name="Active")).to_be_focused()
    menu = state_list.bounding_box()
    assert header["x"] <= menu["x"] and menu["x"] + menu["width"] <= header["x"] + header["width"]
    capture("3-state-dropdown")
    page.keyboard.press("Escape")
    expect(state).to_be_focused()

    toggle = panel.locator("#job-waiting-toggle")
    expect(toggle).to_have_text("Waiting On: Derek")
    toggle.press("Enter")
    picker = panel.get_by_role("listbox", name="Waiting On")
    values = picker.get_by_role("option").evaluate_all(
        "options => options.map(option => option.dataset.value)"
    )
    assert values == ["", "person:agy", "person:codex", "person:Derek", "person:user", "person:worker",
                     "job:10", "job:11", "job:13", "job:20", "restart"], values
    expect(picker.get_by_role("option", name="Derek")).to_be_focused()
    for value, description in [("job:10", "This Job"), ("job:13", "Would create a cycle")]:
        option = picker.locator(f'[data-value="{value}"]')
        expect(option).to_be_disabled()
        expect(option).to_have_accessible_description(description)
    capture("4-waiting-dropdown")
    candidate = picker.get_by_role("option", name="#11", exact=True)
    candidate.click()
    expect(panel.get_by_role("alert")).to_have_text("The target Job is closed.")
    expect(toggle).to_have_text("Waiting On: Derek")
    page.keyboard.press("Escape")
    target = next(job for job in jobs if job["id"] == 11)
    update_target({**target, "status": "archived",
                   "lifecycle": {"core_id": "core.closed", "close_outcome": "completed", "version": 1}})
    toggle.press("Enter")
    expect(candidate).to_have_count(0)
    page.keyboard.press("Escape")

    update_target({**target, "lifecycle": {"core_id": "core.active", "version": 2}})
    toggle.press("Enter")
    expect(candidate).to_be_enabled()
    page.keyboard.press("End")
    page.keyboard.press("ArrowUp")
    expect(picker.get_by_role("option", name="#20", exact=True)).to_be_focused()
    page.keyboard.press("ArrowUp")
    expect(candidate).to_be_focused()
    page.keyboard.press("Enter")
    expect(picker).to_be_hidden()
    expect(toggle).to_be_focused()
    expect(toggle).to_have_text("Waiting On: Job #11")
    assert requests[:2] == [{"wait_target": {"kind": "job", "job_id": 11}}] * 2

    back.click()
    expect(card).to_be_focused()
    card_link = panel.locator('.job-card[data-id="10"]').get_by_role("link", name="Waiting on Job #11")
    card_link.hover()
    expect(page.locator(".job-card-tooltip")).to_contain_text("Clears when completed.")
    card_link.click()
    expect(back).to_be_focused()
    expect(title).to_have_text("Open target")
    back.click()
    card.click()
    expect(back).to_be_focused()

    send_update(wait_target={"kind": "job", "status": "cancelled", "job_id": 11})
    expect(toggle).to_have_text("Waiting On: Job #11 (cancelled)")
    expect(toggle).to_have_accessible_description("The target Job was cancelled. Review and update Waiting on.")
    send_update(wait_target={"kind": "job", "status": "deleted"})
    expect(toggle).to_have_text("Waiting On: Job (deleted)")
    send_update(wait_target={"kind": "job", "status": "waiting"})
    expect(toggle).to_have_text("Waiting On: Job")

    toggle.press("Enter")
    restart = picker.get_by_role("option", name="Server restart", exact=True)
    expect(restart).to_have_accessible_description(
        "Clears automatically when the next server starts successfully and is ready, then wakes the assignee."
    )
    page.keyboard.press("End")
    expect(restart).to_be_focused()
    capture('4b-waiting-targets')
    page.keyboard.press("Enter")
    expect(toggle).to_have_text("Waiting On: Server restart")
    assert requests[-1] == {"wait_target": {"kind": "server_restart"}}

    toggle.press("Enter")
    page.keyboard.press("Home")
    expect(picker.get_by_role("option").first).to_be_focused()
    page.keyboard.press("Enter")
    expect(toggle).to_have_text("Waiting On: —")
    assert requests[-1] == {"waiting_on": None}

    toggle.press("Enter")
    picker.get_by_role("option", name="Worker").click()
    expect(toggle).to_have_text("Waiting On: Worker")
    assert requests[-1] == {"waiting_on": "worker"}
    toggle.press("Enter")
    page.keyboard.press("Escape")
    expect(picker).to_be_hidden()
    expect(toggle).to_be_focused()

    assignee = panel.locator("#job-detail-assignee")
    assignee.press("Enter")
    assign_list = panel.get_by_role("listbox", name="Assigned To")
    expect(assign_list.get_by_role("option")).to_have_text(["Agy", "Codex", "Worker"])
    expect(assign_list.get_by_role("option", name="Worker")).to_be_focused()
    capture("5-assigned-dropdown")
    page.keyboard.press("ArrowUp")
    page.keyboard.press("Enter")
    expect(assignee).to_have_text("Assigned To: Codex")
    expect(assignee).to_be_focused()
    assert requests[-1] == {"assignee": "codex"}

    send_update(wait_target={"kind": "server_restart"})
    expect(toggle).to_have_text("Waiting On: Server restart")
    send_update()
    sockets[-1].send(json.dumps({"type": "job", "action": "message", "data": {
        "job_id": 10, "message": {"id": 1, "sender": "system", "type": "system",
                                  "text": "Waiting on Server restart cleared (server ready)"},
    }}))
    expect(toggle).to_have_text("Waiting On: —")
    expect(panel.get_by_text("Waiting on Server restart cleared (server ready)", exact=True)).to_be_visible()
    title.click()
    title.get_by_role("textbox").fill("Renamed Job")
    title.get_by_role("textbox").press("Enter")
    expect(title).to_have_text("Renamed Job")
    assert requests[-1] == {"title": "Renamed Job"}

    state.press("Enter")
    state_list.get_by_role("option", name="Closed").click()
    expect(state).to_have_text("Closed")
    expect(back).to_be_focused()
    assert requests[-1] == {"status": "archived"}

    back.click()
    panel.locator('.jobs-group-header[data-status="archived"].collapsed').click()
    panel.get_by_role("button", name="Job #12: Previously completed").click()
    expect(back).to_be_focused()
    expect(state).to_have_text("Closed")
    expect(toggle).to_be_disabled()
    expect(panel.get_by_role("button", name="Request reopen")).to_be_visible()
    capture("6-closed-job")
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"))
        for theme in ("light", "dark"):
            for width, panel_width in ((430, 260), (1280, 420)):
                page = browser.new_page(viewport={"width": width, "height": 850}, reduced_motion="reduce")
                page.set_default_timeout(5000)
                check_waiting(page, theme, panel_width, args.screenshots if theme == "dark" and panel_width == 420 else None)
                page.close()
        browser.close()
    print("PASS: Waiting on picker and badges in four light/dark and narrow/wide layouts")


if __name__ == "__main__":
    main()
