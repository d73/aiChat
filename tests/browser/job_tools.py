"""Synthetic Job creation, delivery and review through the real browser modules."""
from functools import partial
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from chat_composer import FixtureServer
from side_panels import QuietHandler, mock_chat_routes


def check(page, url):
    errors, writes = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("window.__SESSION_TOKEN__='fixture'")
    mock_chat_routes(page, lambda socket: socket.on_message(lambda frame: None))
    event = dict(id="abc", job_id=41, title="<b>Check</b>", channel="general", time=123,
                 kind="review", state="uncertain", history=[dict(label="Saved", time=122)])
    flow = dict(id="independent_review", version=1, reviewer="Riley",
                state="awaiting_review", actions=["request_changes", "approve"],
                history=[dict(action="request", actor="Morgan", time=122, note="Check build")])
    job = dict(id=41, uid="fixture", title="Check", channel="general", assignee="Morgan",
               status="done", workflow=flow, lifecycle=dict(version=2, core_id="core.active"))

    def route_api(route):
        request = route.request
        path = urlsplit(request.url).path
        if request.method == "POST":
            writes.append(request.post_data_json)
            route.fulfill(json=job)
        elif path.endswith("/events"):
            cursor = None if "cursor=" in request.url else "more"
            route.fulfill(json=dict(events=[event], next_cursor=cursor))
        elif path.endswith("/abc"):
            route.fulfill(json=event)
        elif path.endswith("/review"):
            route.fulfill(json=flow)
        else:
            route.fulfill(json=[])

    page.route("**/api/jobs**", route_api)
    page.goto(url)
    page.evaluate("""async job => {
        await Promise.all([toolsReady, jobsBoardReady, jobDetailReady]);
        Hub.emit('settings', {data:{username:'Riley',channels:['general']}});
        window.orderedAgentEntries = () => [['Morgan', {label:'Morgan'}], ['Riley', {label:'Riley'}]];
        Hub.emit('jobs', {data:[job]});
    }""", job)
    page.locator("#jobs-toggle").click()
    dialog = page.locator("dialog.job-tools")
    button = lambda label: dialog.get_by_role("button", name=label, exact=True)
    page.locator(".job-tool-trigger").filter(has_text="Events").click(timeout=2000)
    dialog.get_by_label("Delivery state").select_option("uncertain")
    button("Load older events").click()
    expect(dialog.locator(".delivery-row")).to_have_count(2)
    dialog.locator(".delivery-row").first.click()
    expect(dialog).to_contain_text("Automatic retry")
    expect(dialog.locator("h2")).to_have_text(event["title"])
    button("‹ Events").click()
    expect(dialog.get_by_label("Delivery state")).to_have_value("uncertain")
    button("‹ Jobs").click()
    assert not writes
    page.locator(".job-tool-trigger").filter(has_text="New Job").click()
    expect(dialog.locator("[value=standard]")).to_be_checked()
    dialog.get_by_label("Title").fill("Check")
    dialog.get_by_label("Assign to").select_option("Morgan")
    dialog.locator("[value=independent_review]").check()
    expect(dialog.get_by_label("Reviewer")).to_have_value("Riley")
    expect(dialog.locator("select[name=reviewer] option[value=Morgan]")).to_have_count(0)
    dialog.get_by_label("UI tag").check()
    button("Create Job").click()
    expect(dialog).to_be_hidden()
    assert writes.pop() == dict(title="Check", channel="general", assignee="Morgan",
                                workflow="independent_review", reviewer="Riley", tags=["UI"])
    assert not page.evaluate("job => Jobs.canClose(job)", job)
    page.evaluate("Jobs.openSidebarJob(41)")
    page.locator("#job-review").click()
    expect(dialog).to_contain_text("Check build")
    dialog.locator("textarea").fill("Verified")
    button("Approve work").click()
    expect(dialog).to_be_hidden()
    assert writes.pop() == dict(job_uid="fixture", expected_version=2, action="approve", note="Verified")
    flow.update(state="approved", actions=[])
    assert not page.evaluate("job => Jobs.canClose(job)", job)
    flow.update(actions=["close"])
    assert page.evaluate("job => Jobs.canClose(job)", job)
    assert not errors, errors


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    with FixtureServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root))) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                for width in (650, 1200):
                    page = browser.new_page(viewport={"width": width, "height": 740})
                    page.set_default_timeout(3000)
                    check(page, f"http://127.0.0.1:{server.server_port}/static/index.html")
                    page.close()
                browser.close()
        finally:
            server.shutdown()
    print("PASS: Job tools")
