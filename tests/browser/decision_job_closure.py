"""Exercise a linked Job closing its decision card through the real chat page."""
import argparse
import re
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from chat_composer import FixtureServer
from chat_timeline import message, send
from side_panels import QuietHandler


def decision(msg_id, channel="general", **metadata):
    return message(msg_id, "Choose an option", "decision", channel=channel,
                   metadata={"choices": ["Approve", "Decline"], **metadata})


def closed_decision(msg_id, job_id, channel="general"):
    return decision(msg_id, channel, resolved=True,
                    closed_by_job={"job_id": job_id, "job_uid": f"fixture-job-{job_id}"})


def verify(page, url, marked):
    sockets, errors = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("https://cdn.jsdelivr.net/npm/marked/**", lambda route: route.fulfill(
        body=marked, content_type="application/javascript",
    ))
    page.route("**/api/**", lambda route: route.fulfill(json=[]))
    page.route("**/sounds/**", lambda route: route.fulfill(status=204))
    page.route("**/api/decision-mail", lambda route: route.fulfill(json={
        str(msg_id): {"status": "resolved_via_email"} for msg_id in (10, 11, 14)
    }))
    page.add_init_script("window.__SESSION_TOKEN__ = 'fixture-token'")

    def connect(socket):
        sockets.append(socket)
        send(socket, "history", messages=[
            closed_decision(10, 79),
            decision(11),
            decision(12, "background"),
            decision(13),
            decision(14, resolved=True, chosen="Approve"),
            decision(15, job_reopen={"job_id": 44, "job_uid": "reopen-job", "request_id": "reopen",
                                     "expected_version": 3}),
            decision(16, unsupported=True, resolved=True,
                     closed_by_job={"job_id": 79, "job_uid": "fixture-job-79"}),
        ])
        send(socket, "history_complete", has_more={})

    def reject_stale_choice(route):
        assert route.request.post_data_json == {"choice": "Approve"}
        route.fulfill(status=409, json={"error": "decision closed by Job", "message": closed_decision(13, 81)})

    def record_reopen_choice(route):
        assert route.request.post_data_json == {"job_uid": "reopen-job", "expected_version": 3,
                                                "decision": "approve"}
        route.fulfill(json={"choice": "Approve", "request": {"status": "approved"}})

    page.route("**/api/messages/13/resolve_decision", reject_stale_choice)
    page.route("**/api/jobs/44/reopen-requests/reopen/decision", record_reopen_choice)
    page.route_web_socket(re.compile(r"/ws\?"), connect)
    page.goto(url)

    def card(msg_id):
        return page.locator(f"#message-{msg_id}")

    def expect_closed(msg_id, job_id):
        status = card(msg_id).locator(".decision-job-closed")
        expect(status).to_have_text(f"Closed because Job #{job_id} closed")
        expect(status.locator("svg")).to_have_attribute("aria-hidden", "true")
        expect(card(msg_id).locator(".decision-choice, .decision-resolved")).to_have_count(0)
        expect(card(msg_id).get_by_role("img", name="Resolved via email reply")).to_have_count(0)
        return status

    announcement = page.locator("#decision-card-status[role=status][aria-atomic=true]")
    expect_closed(10, 79)
    expect(announcement).to_be_empty()
    page.reload()
    expect_closed(10, 79)
    expect(announcement).to_be_empty()
    expect(card(14).locator(".decision-resolved")).to_have_text("You chose: Approve")
    expect(card(14).get_by_role("img", name="Resolved via email reply")).to_be_visible()
    expect(card(16).locator(".decision-choices")).to_have_count(0)

    choice = card(11).get_by_role("button", name="Approve")
    choice.focus()
    expect(choice).to_be_focused()
    send(sockets[-1], "message_update", message=closed_decision(11, 79))
    expect(expect_closed(11, 79)).to_be_focused()
    expect(announcement).to_have_text("Decision #11 closed because Job #79 closed.")
    expect(card(11).locator(".decision-mail-badge")).to_be_hidden()

    composer = page.locator("#input")
    composer.focus()
    send(sockets[-1], "message_update", message=closed_decision(12, 80, "background"))
    expect_closed(12, 80)
    expect(composer).to_be_focused()
    expect(announcement).to_have_text("Decision #11 closed because Job #79 closed.")

    stale_choice = card(13).get_by_role("button", name="Approve")
    stale_choice.focus()
    stale_choice.press("Enter")
    expect(expect_closed(13, 81)).to_be_focused()
    expect(page.locator("#action-error")).to_be_hidden()
    expect(announcement).to_have_text("Decision #13 closed because Job #81 closed.")
    send(sockets[-1], "message_update", message=closed_decision(13, 81))
    send(sockets[-1], "message_update", message=closed_decision(11, 79))
    send(sockets[-1], "message", data=message(17, "Sync"))
    expect(card(17)).to_be_visible()
    expect(announcement).to_have_text("Decision #13 closed because Job #81 closed.")

    card(15).get_by_role("button", name="Approve").click()
    expect(card(15).locator(".decision-resolved")).to_have_text("You chose: Approve")
    expect(announcement).to_have_text("Decision #13 closed because Job #81 closed.")

    for theme in ("dark", "light"):
        send(sockets[-1], "settings", data={"theme_mode": theme})
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        for width in (1100, 360):
            page.set_viewport_size({"width": width, "height": 700})
            status = expect_closed(10, 79)
            expect(status).to_be_visible()
            expect(status).to_have_css("font-style", "normal")
            assert status.evaluate("node => node.scrollWidth <= node.clientWidth")
            assert status.evaluate("""node => {
                const bubble = node.closest('.chat-bubble');
                const context = document.createElement('canvas').getContext('2d');
                function luminance(color) {
                    context.fillStyle = color;
                    context.fillRect(0, 0, 1, 1);
                    const rgb = Array.from(context.getImageData(0, 0, 1, 1).data).slice(0, 3);
                    return rgb.reduce((sum, value, index) => {
                        const srgb = value / 255;
                        const linear = srgb <= 0.04045 ? srgb / 12.92 : ((srgb + 0.055) / 1.055) ** 2.4;
                        return sum + linear * [0.2126, 0.7152, 0.0722][index];
                    }, 0);
                }
                const colors = [luminance(getComputedStyle(node).color),
                                luminance(getComputedStyle(bubble).backgroundColor)];
                return (Math.max(...colors) + 0.05) / (Math.min(...colors) + 0.05) >= 4.5;
            }""")
    assert not errors, errors
    print("PASS: linked Job decision reload, realtime and stale-click closure, focus, announcements, "
          "recorded and reopen decisions, and dark/light desktop and narrow contrast")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--browser", type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    marked = (root / "tests/fixtures/marked-12.0.2.min.js").read_bytes()
    server = FixtureServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with TemporaryDirectory(prefix="job95-browser-", dir=args.scratch) as profile, sync_playwright() as driver:
            context = driver.chromium.launch_persistent_context(
                profile, headless=True, executable_path=args.browser, viewport={"width": 1100, "height": 700},
            )
            try:
                verify(context.pages[0], f"http://127.0.0.1:{server.server_port}/static/index.html", marked)
            finally:
                context.close()
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
