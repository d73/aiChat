"""Verify one-line recipient headers through the production channel and Job renderers."""
import argparse
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from chat_timeline import message
from side_panels import mock_chat_routes


ORIGIN = "http://aichat.test"
ROOT = Path(__file__).resolve().parents[2]
AGENTS = {
    "codex": {"color": "#34d399"},
    "claude": {"color": "#fb923c"},
    "agy": {"color": "#2dd4bf"},
    "a7": {"color": "#c4b5fd"},
    "a1": {"color": "#111111"},
    "boundary": {"color": "#818181"},
    "passing": {"color": "#f0abfc"},
}


def check_header(row, body_selector, body, recipients, edited=False):
    header = row.locator(".message-header")
    expect(row.locator(body_selector)).to_have_text(body)
    expect(header.locator(".message-header-arrow")).to_have_count(int(bool(recipients)))
    if recipients:
        expect(header.locator(".message-header-arrow")).to_have_attribute("stroke-width", "2.4")
        expect(header.locator(".sr-only")).to_have_text("to")
        expect(header.locator(".message-header-recipients .message-header-name")).to_have_text(recipients[:2])
    expect(header.locator(".message-header-edited")).to_have_count(int(edited))
    expect(header.locator(".msg-num")).to_have_text("#" + (row.get_attribute("data-msg-id") or row.get_attribute("data-id")))
    assert header.evaluate("""header => {
        const speaker = header.querySelector('.message-header-speaker').getBoundingClientRect();
        const meta = header.querySelector('.message-header-meta').getBoundingClientRect();
        return getComputedStyle(header).flexWrap === 'nowrap'
            && speaker.top < meta.bottom && meta.top < speaker.bottom && meta.left >= speaker.right;
    }""")
    return header


def run(page, screenshots):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    job = {"id": 42, "title": "Message headers", "channel": "general", "status": "open"}
    channel_messages = [
        message(1, "@Agy Approved.", sender="Derek"),
        message(2, "@Codex, @Agy: Routed the request. Ask @a7 for QA.", sender="claude", edited=True),
        message(3, "@a7 @Agy @Claude @a1 Live checks passed.", sender="codex"),
        message(4, "Ask @Agy to review.", sender="codex"),
        message(5, "    @Agy is part of this code example.", sender="codex"),
        message(6, "@passing Channel contrast.", sender="boundary"),
        message(7, "Channel contrast after recolor.", sender="passing"),
    ]
    job_messages = [
        message(11, "@Derek Please review.", sender="agy", recipient="derek"),
        message(12, "**Please review** when ready.", sender="codex", recipient="Agy", edited_at="2026-12-13"),
        message(13, "@a7 @Agy @Claude @a1 Live checks passed.", sender="a1"),
        message(14, "Ask @Agy to review.", sender="codex"),
        message(15, "@Agy @Claude Routed the request.", sender="codex"),
        message(17, "@user @passing Job contrast.", sender="boundary"),
        message(18, "Job contrast after recolor.", sender="passing", recipient="user"),
    ]
    sockets = []

    def connect(socket):
        sockets.append(socket)
        for kind, fields in [
            ("agents", {"data": AGENTS}), ("jobs", {"data": [job]}),
            ("history", {"messages": channel_messages}), ("history_complete", {"has_more": {}}),
        ]:
            socket.send(json.dumps({"type": kind, **fields}))

    mock_chat_routes(page, connect)
    page.route("**/api/jobs/42/messages", lambda route: route.fulfill(json=job_messages))
    page.route(f"{ORIGIN}/static/**", lambda route: route.fulfill(
        path=ROOT / urlsplit(route.request.url).path.lstrip("/")
    ))
    page.add_init_script("window.__SESSION_TOKEN__ = 'browser-test-token';")
    page.goto(f"{ORIGIN}/static/index.html")
    page.evaluate("document.documentElement.dataset.theme = 'dark'")

    fallback = page.evaluate("getComputedStyle(document.body).color")
    def row(index):
        return page.locator(f"#message-{index}")

    check_header(row(1), ".msg-text", "Approved.", ["Agy"])
    two = check_header(row(2), ".msg-text", "Routed the request. Ask @a7 for QA.", ["Codex", "Agy"], edited=True)
    expect(row(2).locator(".msg-text .mention")).to_have_text("@a7")
    many = check_header(row(3), ".msg-text", "Live checks passed.", ["a7", "Agy", "Claude", "a1"])
    check_header(row(4), ".msg-text", "Ask @Agy to review.", [])
    expect(row(5).locator(".msg-text pre code")).to_have_text("@Agy is part of this code example.")
    expect(row(5).locator(".message-header-arrow")).to_have_count(0)

    more = many.locator(".message-header-more")
    tooltip = many.get_by_role("tooltip")
    expect(more).to_have_text("+2")
    expect(more).to_have_attribute("aria-label", "and 2 more: Claude, a1")
    expect(tooltip).to_be_hidden()
    more.hover()
    expect(tooltip).to_have_text("To: a7, Agy, Claude, a1")
    expect(tooltip).to_be_visible()
    page.mouse.move(0, 0)
    expect(tooltip).to_be_hidden()
    page.keyboard.press("Tab")
    more.focus()
    expect(more).to_be_focused()
    expect(more).to_have_css("outline-width", "2px")
    expect(tooltip).to_be_visible()
    more.evaluate("element => element.blur()")
    expect(tooltip).to_be_hidden()
    if screenshots:
        page.locator("#messages").screenshot(path=screenshots / "channel-headers.png", animations="disabled", scale="css")

    expect(two.locator(".message-header-recipients .message-header-name").last).to_have_css("color", "rgb(45, 212, 191)")
    sockets[-1].send(json.dumps({"type": "agents", "data": {**AGENTS, "agy": {"color": "#f0abfc"}}}))
    expect(two.locator(".message-header-recipients .message-header-name").last).to_have_css("color", "rgb(240, 171, 252)")
    expect(row(2).locator(".msg-text")).to_have_text("Routed the request. Ask @a7 for QA.")
    assert row(2).get_attribute("data-raw-text") == channel_messages[1]["text"]
    channel_boundary = check_header(row(6), ".msg-text", "Channel contrast.", ["passing"])
    expect(channel_boundary.locator(".message-header-speaker")).to_have_css("color", fallback)
    expect(channel_boundary.locator(".message-header-recipients .message-header-name")).to_have_css(
        "color", "rgb(240, 171, 252)"
    )
    channel_passing = check_header(row(7), ".msg-text", "Channel contrast after recolor.", [])
    expect(channel_passing.locator(".message-header-speaker")).to_have_css("color", "rgb(240, 171, 252)")

    page.evaluate("document.documentElement.dataset.mentionAlerts = 'highlight'")
    page.locator("#jobs-toggle").click()
    page.get_by_role("button", name="Job #42: Message headers", exact=True).click()
    def job_row(index):
        return page.locator(f'.job-msg[data-msg-id="{index}"]')

    check_header(job_row(11), ".job-msg-text", "Please review.", ["Derek"])
    def bubble_style(item):
        return item.locator(".chat-bubble").evaluate("""el => {
            const s = getComputedStyle(el);
            return [s.backgroundColor, s.border, s.borderRadius, s.padding, s.lineHeight];
        }""")
    expect(job_row(14).locator(".avatar")).to_be_visible()
    assert bubble_style(job_row(14)) == bubble_style(row(4))
    addressed = check_header(job_row(12), ".job-msg-text", "Please review when ready.", ["Agy"], edited=True)
    expect(job_row(12).locator(".job-msg-text strong")).to_have_text("Please review")
    expect(addressed.locator(".message-header-recipients .message-header-name")).to_have_css("color", "rgb(240, 171, 252)")
    job_many = check_header(job_row(13), ".job-msg-text", "Live checks passed.", ["a7", "Agy", "Claude", "a1"])
    assert job_many.locator(".message-header-speaker").evaluate("el => el.style.color") == "var(--text)"
    check_header(job_row(14), ".job-msg-text", "Ask @Agy to review.", [])
    expect(job_row(14).locator(".job-msg-text .mention")).to_have_text("@Agy")
    check_header(job_row(15), ".job-msg-text", "Routed the request.", ["Agy", "Claude"])
    job_many.locator(".message-header-more").focus()
    expect(job_many.get_by_role("tooltip")).to_be_visible()
    if screenshots:
        page.locator("#jobs-conversation-view").screenshot(
            path=screenshots / "job-headers.png", animations="disabled", scale="css"
        )
    job_boundary = check_header(job_row(17), ".job-msg-text", "Job contrast.", ["user", "passing"])
    expect(job_row(17)).to_have_class(re.compile("direct-mention"))
    expect(job_boundary.locator(".message-header-speaker")).to_have_css("color", fallback)
    job_passing = check_header(job_row(18), ".job-msg-text", "Job contrast after recolor.", ["user"])
    expect(job_passing.locator(".message-header-speaker")).to_have_css("color", "rgb(240, 171, 252)")
    highlighted_recipient = job_boundary.locator(".message-header-recipients .message-header-name").last
    expect(highlighted_recipient).to_have_css("color", "rgb(240, 171, 252)")

    sockets[-1].send(json.dumps({"type": "agents", "data": {
        **AGENTS, "agy": {"color": "#f0abfc"}, "boundary": {"color": "#8fddf0"}, "passing": {"color": "#818181"},
    }}))
    expect(channel_boundary.locator(".message-header-speaker")).to_have_css("color", "rgb(143, 221, 240)")
    expect(channel_passing.locator(".message-header-speaker")).to_have_css("color", fallback)
    expect(job_boundary.locator(".message-header-speaker")).to_have_css("color", "rgb(143, 221, 240)")
    expect(highlighted_recipient).to_have_css("color", fallback)
    # Matching sender tints use the same contrast fallback in both timelines.
    expect(job_passing.locator(".message-header-speaker")).to_have_css("color", fallback)
    expect(row(6).locator(".msg-text")).to_have_text("Channel contrast.")
    expect(job_row(17).locator(".job-msg-text")).to_have_text("Job contrast.")

    page.locator("#jobs-panel").get_by_role("separator").press("Home")
    expect(page.locator("#jobs-panel")).to_have_css("width", "260px")
    sockets[-1].send(json.dumps({
        "type": "job", "action": "message", "data": {"job_id": 42, "message": message(
            16, "@AnExtremelyLongRecipientName @AnotherExtremelyLongRecipient @Agy Please review.",
            sender="AnExtremelyLongSpeakerName", edited=True,
        )},
    }))
    narrow = check_header(
        job_row(16), ".job-msg-text", "Please review.",
        ["AnExtremelyLongRecipientName", "AnotherExtremelyLongRecipient", "Agy"], edited=True,
    )
    assert narrow.evaluate("""header => {
        const names = header.querySelector('.message-header-recipients');
        const meta = header.querySelector('.message-header-meta');
        return names.scrollWidth > names.clientWidth
            && meta.getBoundingClientRect().right <= header.getBoundingClientRect().right;
    }""")
    page.evaluate("""() => window.suitePacks.follow(
        '.chat-bubble { background-color: #123456; border-radius: 10px; } .msg-text {font-family: mono;}'
    )""")
    for item in (row(4), job_row(14)):
        expect(item.locator(".chat-bubble")).to_have_css("background-color", "rgb(18, 52, 86)")
        expect(item.locator(".chat-bubble")).to_have_css("border-radius", "10px")
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"))
        try:
            run(browser.new_page(viewport={"width": 1280, "height": 760}, reduced_motion="reduce"), args.screenshots)
        finally:
            browser.close()
    print("PASS: channel and Job recipient headers, Markdown, keyboard tooltip, and recoloring")


if __name__ == "__main__":
    main()
