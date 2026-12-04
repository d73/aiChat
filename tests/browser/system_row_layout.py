"""Check the System activity columns against a disposable dChatroom server."""

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from agent_pill_order import ROOT, free_ports, server
from side_panel_restore import seed
from dchatroom.server.store import MessageStore


EVENTS = {
    "server": "ready",
    "agents": "reconnected",
    "jobs": "watchdog_nudge",
    "away": "set_idle",
    "schedules": "dispatched",
    "channels": "restored",
    "decision_mail": "resolved",
}
LONG_OUTCOME = (
    "Decision email resolved after the operator reviewed the proposed wording "
    "and confirmed the selected choice. The room recorded the resolution and "
    "linked the decision to the follow-up Job for anyone reviewing this activity."
)


def seed_events(directory):
    job_id = seed(directory)
    log = directory / "data" / "dchatroom_log.jsonl"
    store = MessageStore(log)
    decision = store.add("operator", "Choose the proposed wording", msg_type="decision")
    for category, action in EVENTS.items():
        links = {"job_id": job_id, "decision_id": decision["id"]} if category == "decision_mail" else {}
        store.append_system_event(f"layout-{category}", category=category, action=action, **links)

    # Exercise a longer future outcome through the real read and rendering paths.
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    rows[-1]["text"] = LONG_OUTCOME
    log.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def check_layout(page, width, theme):
    page.set_viewport_size({"width": width, "height": 760})
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    rows = page.locator("#messages .system-activity-row:visible")
    measures = rows.evaluate_all("""rows => rows.map(row => {
        const category = row.querySelector('.system-event-category');
        const content = row.querySelector('.system-event-content');
        const outcome = row.querySelector('.system-event-outcome');
        const column = content.getBoundingClientRect();
        const center = el => {
            const box = el.getBoundingClientRect();
            return box.top + box.height / 2;
        };
        const textRects = el => {
            const range = document.createRange();
            range.selectNodeContents(el);
            return [...range.getClientRects()];
        };
        const links = [...content.querySelectorAll('.system-event-link')];
        const outcomeRects = textRects(outcome);
        const fragments = [...outcomeRects, ...links.flatMap(link => [
            ...link.getClientRects(), ...textRects(link),
        ])];
        return {
            category: row.dataset.systemCategory,
            centered: Math.abs(center(category) - center(row)) <= 1,
            left: outcomeRects[0].left,
            inside: fragments.every(rect => rect.left >= column.left - 1 && rect.right <= column.right + 1),
            links: links.length,
            lines: outcomeRects.length,
            columns: getComputedStyle(row).gridTemplateColumns.split(' ').slice(0, 2),
            gap: getComputedStyle(row).columnGap,
        };
    })""")
    assert set(EVENTS) <= {row["category"] for row in measures}, measures
    left = measures[0]["left"]
    columns, gap = (["52px", "96px"], "8px") if width < 480 else (["64px", "112px"], "12px")
    for row in measures:
        assert abs(row["left"] - left) <= 1, row
        assert row["centered"] and row["inside"], row
        assert row["columns"] == columns and row["gap"] == gap, row
        if row["category"] == "decision_mail":
            assert row["lines"] >= 2 and row["links"] == 2, row
    print(f"PASS: System row alignment and wrapping at {width}px in {theme}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="system-row-layout-", dir=args.scratch) as folder:
        directory = Path(folder)
        seed_events(directory)
        with server(directory, free_ports()) as url, sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("DCHATROOM_TEST_BROWSER"))
            try:
                page = browser.new_page()
                marked = (ROOT / "tests/fixtures/marked-12.0.2.min.js").read_bytes()
                page.route("https://cdn.jsdelivr.net/npm/marked/**", lambda route: route.fulfill(
                    body=marked, content_type="application/javascript",
                ))
                page.goto(url)
                page.locator("#channel-tabs").get_by_role("button", name="#system, read-only").click()
                expect(page.locator(".system-event-outcome").filter(has_text=LONG_OUTCOME)).to_be_visible()
                for width in (1080, 360):
                    for theme in ("light", "dark"):
                        check_layout(page, width, theme)
                    if args.screenshots:
                        page.screenshot(path=args.screenshots / f"system-rows-{width}.png")
            finally:
                browser.close()


if __name__ == "__main__":
    main()
