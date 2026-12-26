"""Headless G5 round trip. --baseline checks the classic fixture alone."""
import argparse
from functools import partial
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from chat_composer import FixtureServer
from side_panels import QuietHandler, mock_chat_routes


def check(page, url, baseline):
    errors, writes = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("window.__SESSION_TOKEN__='fixture-token'")
    mock_chat_routes(page, lambda socket: socket.on_message(lambda frame: None))
    page.route("**/api/jobs/41/messages*", lambda route: route.fulfill(
        json=[dict(id=1, sender="worker", text="Saved reply")]))
    page.route("**/api/upload*", lambda route: route.fulfill(
        json=dict(name="draft.txt", url="/uploads/draft.txt", kind="file", size=6)))
    page.goto(url)
    page.evaluate("""async () => {
        await jobDetailReady;
        await jobsBoardReady;
        registerJobPresentation('fixture', {});
        Hub.emit('settings', {data:{username:'Reviewer', channels:['general'],
            ui_prefs:{sidebar_mode:'tabs'}}});
        Hub.emit('jobs', {data:[41,42].map(id => ({id, uid:'job-'+id,
            title:'Review', channel:'general', status:'open',
            workflow:{id:'independent_review', version:1, state:'awaiting_review',
                      reviewer:'Reviewer', requested_at:1700000000, history:[]}}))});
    }""")
    page.locator("#jobs-toggle").click()
    page.locator('.job-group-filters [data-filter="done"]').click()
    page.locator("#jobs-list").get_by_role("button", name="Job #41: Review", exact=True).click()
    expect(page.locator("#main-job-view")).to_contain_text("Saved reply")
    page.locator("#input").fill("Unsent draft")
    page.evaluate("() => uploadJobImage(new File(['sample'], 'draft.txt'))")
    expect(page.locator("#job-attachments")).to_contain_text("draft.txt")
    page.evaluate("jobUnread[42] = 3")
    page.locator("#input").focus()
    page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
    def state():
        return page.evaluate("""() => [
            jobsData.find(job => job.id === 41).workflow,
            Array.from(document.querySelectorAll(".job-group-filters [data-filter]"),
                       el => [el.dataset.filter, el.getAttribute("aria-pressed")])
        ]""")

    initial = state()
    assert initial[0]["state"] == "awaiting_review" and initial[1]
    for mode in ([None] if baseline else ["new", "classic"]):
        if mode:
            page.evaluate("mode => window.JobsPanel.setMode(mode)", mode)
            page.evaluate("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
            assert page.evaluate("window.JobsPanel.mode") == mode
        assert state() == initial
        expect(page.locator("#input")).to_be_focused()
        expect(page.locator("#input")).to_have_value("Unsent draft")
        expect(page.locator("#job-attachments")).to_contain_text("draft.txt")
        expect(page.locator("#main-job-view")).to_contain_text("Saved reply")
        assert page.evaluate("[activeJobId, jobUnread[42]]") == [41, 3]
        assert not errors and not writes, (errors, writes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    with FixtureServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root))) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                for width in (1200, 650):
                    page = browser.new_page(viewport={"width": width, "height": 740})
                    page.set_default_timeout(3000)
                    check(page, f"http://127.0.0.1:{server.server_port}/static/index.html",
                          args.baseline)
                    page.close()
                browser.close()
        finally:
            server.shutdown()
    print("PASS", "classic baseline" if args.baseline else "panel round trip")
