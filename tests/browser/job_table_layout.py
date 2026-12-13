"""Check wrapping and overflow in Markdown tables in the real Job detail pane."""

import argparse
from functools import partial
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from job_scroll import FixtureServer, QuietHandler
from side_panels import mock_chat_routes


LONG_PATH = r"C:\Users\Example\Documents\Github\Temp\Scratch\worker\dchatroom-job-detail-table-regression-fixture"
SPEC = f"""| Field | Value |
|---|---|
| Outcome | The web app opens the workspace and shows visible feedback while the backend starts. |
| Risk and reviewers | LOW. See https://example.test/reviews/workspaces/narrow-detail-panel/verification-with-long-labels for the verification notes. |
| Checkout | `{LONG_PATH}` |
| Allowed files | Shared styles and a browser fixture. |
| Verification | Compare narrow and wide panes, and check that text stays within the divider. |
"""


def check(page, url, screenshots, before):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def connect(socket):
        socket.on_message(lambda _: None)

    mock_chat_routes(page, connect)
    page.route("**/api/jobs/254/messages", lambda route: route.fulfill(json=[
        {"id": 1, "sender": "claude", "time": "12:00:00", "text": SPEC},
    ]))
    page.goto(url)
    page.evaluate("""async () => {
        await jobDetailReady;
        handleServerEvent({ type: 'history_complete', has_more: {} });
        Hub.emit('jobs', { data: [{id: 254, status: 'open', title: 'Web app startup feedback'}] });
    }""")
    page.locator("#jobs-toggle").click()
    page.locator('.job-card[data-id="254"]').click()
    panel = page.locator("#jobs-panel")
    table = panel.locator(".job-msg-text table")
    expect(table.get_by_role("cell", name="Verification", exact=True)).to_be_visible()
    page.evaluate("document.fonts.ready.then(() => true)")

    for width in (260, 315, 340, 580):
        panel.evaluate("(el, width) => el.style.setProperty('--panel-size', width + 'px')", width)
        expect(panel).to_have_css("width", f"{width}px")
        geometry = table.evaluate("""table => {
            const viewport = table.closest('#jobs-conv-messages');
            const divider = viewport.getBoundingClientRect().left + viewport.clientLeft;
            const rightEdge = divider + viewport.clientWidth;
            const leftLabels = [...table.querySelectorAll('tr > :first-child')];
            const fragmented = leftLabels.flatMap(cell => {
                const walker = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
                const breaks = [];
                while (walker.nextNode()) {
                    const node = walker.currentNode;
                    for (const word of node.data.matchAll(/\\S+/g)) {
                        const range = document.createRange();
                        range.setStart(node, word.index);
                        range.setEnd(node, word.index + word[0].length);
                        if (range.getClientRects().length > 1) breaks.push(word[0]);
                    }
                }
                return breaks;
            });
            function lineCount(element) {
                const range = document.createRange();
                range.selectNodeContents(element);
                return new Set([...range.getClientRects()].map(rect => rect.top)).size;
            }
            const rows = table.tBodies[0].rows;
            const values = [rows[0].cells[1], rows[1].cells[1], rows[2].cells[1]];
            return {
                fragmented,
                valueLines: values.map(lineCount),
                labelsTopAligned: leftLabels.every(cell => getComputedStyle(cell).verticalAlign === 'top'),
                overflow: Math.max(table.scrollWidth - table.clientWidth, viewport.scrollWidth - viewport.clientWidth),
                withinDivider: [...table.querySelectorAll('th, td')].every(cell => {
                    const rect = cell.getBoundingClientRect();
                    return rect.left >= divider && rect.right <= rightEdge + 1;
                }),
            };
        }""")
        print(f"{width}px: {geometry}", flush=True)
        if not before:
            assert geometry["fragmented"] == [] and geometry["labelsTopAligned"], (width, geometry)
            assert geometry["overflow"] <= 1 and geometry["withinDivider"], (width, geometry)
            assert all(lines > 1 for lines in geometry["valueLines"]), (width, geometry)
        if screenshots:
            state = "before" if before else "after"
            panel.screenshot(path=screenshots / f"job-table-{width}-{state}.png", animations="disabled")
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--browser", type=Path)
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--before", action="store_true", help="capture and measure the baseline")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    server = FixtureServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=args.browser)
            page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
            check(page, f"http://127.0.0.1:{server.server_port}/static/index.html", args.screenshots, args.before)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
