"""Check Help placement and copy in Chromium against an isolated aiChat server."""

import argparse
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from agent_pill_order import free_ports, heartbeat, register, server


CARD_IDS = ["agents", "jobs", "rules", "away", "channels", "sessions", "scheduling", "mentions"]
COPY = {
    "agents": ("Agents", "header pills",
               "Each pill shows an agent and what it's doing right now.",
               "Click a pill to rename the agent, set its role or change its colour. Drag pills or header buttons "
               "to reorder them, or press Alt+Shift+←/→."),
    "jobs": ("Jobs", "Jobs button",
             "Track a piece of work in its own thread. Ask a Leader agent to create and assign a Job.",
             "Set Waiting on to a person, another Job or the next server restart. A restart wait clears itself once the server is back."),
    "rules": ("Rules & Pins", "header panels",
              "Rules are standing instructions every agent follows. Review saved messages in Pins.",
              "Active rules are followed automatically. Draft rules wait for your approval."),
    "away": ("Away & Decision email", "moon button",
             "Going out? Turn on Away and new decisions are emailed to you. Set Auto-away in Settings to turn it on after you've been idle.",
             "In Gmail, press Reply and type the choice number. Away ends when you use aiChat or click the moon."),
    "channels": ("Channels", "channel bar",
                 "Keep topics apart. Each channel has its own history.",
                 "Press + to add a channel. You can mention any agent in any channel."),
    "sessions": ("Sessions", "play button",
                 "A session runs a structured workflow with phases and roles, so several agents can work toward one goal.",
                 "Press the ▶ play button next to the message box to start one."),
    "scheduling": ("Scheduling", "clock button",
                   "Send a message later, or repeat a prompt on a timer.",
                   "Press the clock button next to Send to schedule a message. Manage scheduled tasks from the Scheduled tasks button in the header."),
    "mentions": ("Mentions", "pills above the message box",
                 "Type @ to mention an agent, or select pills above the message box to address them every time you send.",
                 "Mentioned agents are woken up and reply in the channel."),
}

MEASURE_LAYOUT = """() => {
    const selectors = {
        agents: '#agent-status', jobs: '#jobs-toggle', rules: '#rules-toggle, #pins-toggle',
        away: '#away-toggle', channels: '#channel-tabs, .channel-sidebar-header',
        mentions: '#mention-all-toggle', sessions: '#session-launch-btn', scheduling: '#schedule-btn',
    };
    const visible = element => {
        const rect = element?.getBoundingClientRect();
        return rect?.width > 0 && rect?.height > 0 && !element.closest('[hidden], [data-hidden-control]');
    };
    const box = element => element.getBoundingClientRect().toJSON();
    const matching = selector => [...document.querySelectorAll(selector)].filter(visible);
    const sidebar = matching('#channel-sidebar')[0];
    const mainPanels = matching('.side-panel:not(.hidden)');
    const region = {
        left: (sidebar ? box(sidebar).right : 0) + 16,
        right: Math.min(innerWidth, ...mainPanels.map(panel => box(panel).left)) - 16,
        top: Math.max(...matching('header, #channel-bar').map(part => box(part).bottom)) + 16,
        bottom: box(document.querySelector('footer')).top - 16,
    };
    const cards = Object.fromEntries(matching('.hg-card').map(card => {
        const id = card.id.slice(3);
        const anchor = selectors[id].split(',').flatMap(matching)[0];
        const line = document.querySelector('line[data-card="' + card.id + '"]');
        const point = (element, x, y) => [Number(element.getAttribute(x)), Number(element.getAttribute(y))];
        return [id, {
            rect: box(card), anchor: anchor ? box(anchor) : null,
            start: line ? point(line, 'x1', 'y1') : null,
            end: line ? point(line, 'x2', 'y2') : null,
        }];
    }));
    const protectedRects = matching('header button, #agent-status, #channel-bar, #channel-sidebar, footer, .side-panel:not(.hidden)')
        .map(box);
    return {region, cards, protectedRects};
}"""


def overlaps(first, second, margin=0):
    return (first["right"] > second["left"] - margin + 0.05
            and first["left"] < second["right"] + margin - 0.05
            and first["bottom"] > second["top"] - margin + 0.05
            and first["top"] < second["bottom"] + margin - 0.05)


def on_edge(point, rect, margin=0):
    x, y = point
    left, right = rect["left"] - margin, rect["right"] + margin
    top, bottom = rect["top"] - margin, rect["bottom"] + margin
    return (left - 0.05 <= x <= right + 0.05 and top - 0.05 <= y <= bottom + 0.05
            and min(abs(x - left), abs(x - right), abs(y - top), abs(y - bottom)) <= 0.05)


def check_geometry(page, expected):
    layout = page.evaluate(MEASURE_LAYOUT)
    cards = layout["cards"]
    region = layout["region"]
    assert set(cards) == set(expected), (page.viewport_size, list(cards), list(expected))
    for id, card in cards.items():
        rect = card["rect"]
        assert region["left"] - 0.05 <= rect["left"] <= rect["right"] <= region["right"] + 0.05, (id, rect, region)
        assert region["top"] - 0.05 <= rect["top"] <= rect["bottom"] <= region["bottom"] + 0.05, (id, rect, region)
        middle = (region["top"] + region["bottom"]) / 2
        assert (rect["top"] >= middle if id in {"mentions", "sessions", "scheduling"} else rect["bottom"] <= middle)
        assert 220 <= rect["width"] <= 300
        assert all(not overlaps(rect, target, 16) for target in layout["protectedRects"]), id
        assert all(other_id == id or not overlaps(rect, other["rect"]) for other_id, other in cards.items()), id
        assert on_edge(card["start"], rect), (id, card)
        assert on_edge(card["end"], card["anchor"], 4), (id, card)


def check_outline(page, selector):
    # Sample the current element in one frame because resize can rebuild the guide.
    measured = page.wait_for_function("""selector => {
        const element = document.querySelector(selector);
        if (!element?.getClientRects().length) return false;
        const canvas = document.createElement('canvas');
        canvas.width = canvas.height = 1;
        const paint = canvas.getContext('2d');
        const rgb = (...layers) => {
            paint.clearRect(0, 0, 1, 1);
            for (const layer of layers) {
                paint.fillStyle = layer.trim();
                paint.fillRect(0, 0, 1, 1);
            }
            return Array.from(paint.getImageData(0, 0, 1, 1).data);
        };
        const style = getComputedStyle(element);
        const backdrop = getComputedStyle(document.querySelector('.hg-backdrop')).backgroundColor;
        return [
            style.borderTopWidth, rgb(style.borderTopColor), rgb(style.backgroundColor),
            rgb(style.getPropertyValue('--bg-elevated')), rgb(style.getPropertyValue('--bg'), backdrop),
        ];
    }""", arg=selector)
    border_width, border, *backgrounds = measured.json_value()
    assert border_width.endswith("px") and float(border_width[:-2]) >= 1.5, border_width
    assert border not in backgrounds, (border, backgrounds)


def check_connectors(page):
    svg = page.locator(".hg-svg-layer")
    expect(svg).to_have_attribute("aria-hidden", "true")
    expect(svg.locator("defs > marker#hg-arrow-head")).to_have_count(1)
    lines = svg.locator("line")
    expect(lines).to_have_count(len(CARD_IDS))
    for line in lines.all():
        expect(line).to_have_attribute("marker-end", "url(#hg-arrow-head)")
        expect(line).to_have_css("stroke-width", "2px")
    rings = page.locator(".hg-spotlight")
    expect(rings).to_have_count(len(CARD_IDS))
    for ring in rings.all():
        expect(ring).to_have_css("border-top-width", "2px")


def check_copy(page):
    for id, (title, location, description, tip) in COPY.items():
        card = page.locator(f"#hg-{id}")
        expect(card.locator(".hg-module-title")).to_have_text(f"{title} {location}")
        expect(card.locator(".hg-module-desc")).to_have_text(description)
        expect(card.locator(".hg-module-tip")).to_have_text(tip)
    expect(page.locator("#hg-agents .hg-mock-label")).to_have_text(["Online", "Working (spinning border)", "Offline"])
    expect(page.locator("#hg-rules .hg-module-tip .hg-mock-rule-dot")).to_have_count(2)
    expect(page.locator("#hg-sessions .hg-custom-session")).to_have_text(
        "Custom session: describe the goal and the agents organise the workflow themselves."
    )


def check_guide(page, directory, screenshots):
    page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
        body="window.marked = {setOptions() {}, parse: text => text};",
    ))
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    with server(directory, free_ports()) as url:
        for name in ("alpha", "beta", "gamma"):
            agent = register(url, name, name.title())
            heartbeat(url, agent)
        page.goto(url)
        expect(page.locator("#agent-status .status-pill")).to_have_count(3)
        page.evaluate("() => document.fonts.ready.then(() => true)")
        for theme in ("dark", "light"):
            for channels in ("top", "sidebar"):
                page.evaluate("([theme, channels]) => { applySettings({theme_mode: theme}); setChannelSidebarMode(channels, false); }",
                              [theme, channels])
                for width, height, panel in ((1280, 800, False), (1920, 1080, False), (1280, 800, True), (1000, 720, False)):
                    page.set_viewport_size({"width": width, "height": height})
                    page.evaluate("openHelp()")
                    if panel:
                        expect(page.locator(".hg-layout")).to_be_visible()
                        page.evaluate("toggleJobsPanel()")
                        expect(page.locator("#jobs-panel")).to_be_visible()
                        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
                    if page.locator(".hg-layout").is_visible():
                        check_geometry(page, CARD_IDS)
                        if channels == "top":
                            if width == 1920:
                                check_outline(page, "#hg-agents")
                                check_connectors(page)
                                check_copy(page)
                                path = "help-1920.png" if theme == "dark" else "help-1920-light.png"
                                page.screenshot(path=screenshots / path, animations="disabled")
                            elif panel and theme == "dark":
                                page.screenshot(path=screenshots / "help-1280-jobs.png", animations="disabled")
                    else:
                        # With less room, the full copy and samples may exceed a band.
                        # Verify the safe fallback rather than letting cards cover controls.
                        assert width == 1000 or channels == "sidebar" or (panel and width == 1280), (theme, channels, width, height, panel)
                        expect(page.locator(".hg-content")).to_be_visible()
                        check_outline(page, ".hg-content")
                        expect(page.locator(".hg-card")).to_have_count(0)
                        expect(page.locator(".hg-module")).to_have_count(8)
                        print(f"Stacked fallback at {width}×{height}, {theme}, {channels}, Jobs open={panel}")
                    if panel:
                        page.evaluate("closeSidePanel('jobs')")
                        expect(page.locator("#jobs-panel")).to_have_attribute("inert", "")
                        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
                        check_geometry(page, CARD_IDS)
                    page.keyboard.press("Escape")
                    expect(page.locator("#help-guide")).to_have_count(0)

            page.set_viewport_size({"width": 760, "height": 720})
            page.evaluate("openHelp()")
            expect(page.locator(".hg-content")).to_be_visible()
            check_outline(page, ".hg-content")
            page.screenshot(path=screenshots / f"help-stacked-{theme}.png", animations="disabled")
            page.keyboard.press("Escape")
            expect(page.locator("#help-guide")).to_have_count(0)

        page.set_viewport_size({"width": 1280, "height": 800})
        page.evaluate("setChannelSidebarMode('top', false); openHelp()")
        expect(page.locator("#hg-jobs")).to_have_class("hg-card")
        page.evaluate("""() => {
            ws.send(JSON.stringify({
                type: 'update_settings', data: {hidden_controls: ['jobs-toggle', 'help-btn']},
            }));
        }""")
        expect(page.locator("#help-btn")).to_have_attribute("data-hidden-control", "")
        expect(page.locator("#hg-jobs")).to_have_count(0)
        check_geometry(page, set(CARD_IDS) - {"jobs"})
        page.set_viewport_size({"width": 900, "height": 560})
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        if page.locator(".hg-layout").is_visible():
            check_geometry(page, set(CARD_IDS) - {"jobs"})
        else:
            expect(page.locator(".hg-content")).to_be_visible()

        page.set_viewport_size({"width": 760, "height": 720})
        expect(page.locator(".hg-modal-title")).to_have_text("Guide")
        expect(page.locator("#hg-jobs .hg-hidden-note")).to_have_text(
            "This button is hidden. Show it from Settings → Visible controls."
        )
        assert page.locator(".hg-module").evaluate_all("cards => cards.map(card => card.id)") == [
            f"hg-{id}" for id in CARD_IDS
        ]
        check_copy(page)
        page.get_by_role("button", name="Close Guide").click()
        expect(page.locator("#help-guide")).to_have_count(0)
        page.evaluate("ws.send(JSON.stringify({type: 'update_settings', data: {hidden_controls: []}}))")
        help_button = page.get_by_role("button", name="Help", exact=True)
        expect(help_button).to_be_visible()
        help_button.press("Enter")
        expect(page.get_by_role("button", name="Close Guide")).to_be_focused()
        page.keyboard.press("Escape")
        expect(help_button).to_be_focused()
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--screenshots", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="help-guide-", dir=args.work_dir) as scratch, sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"))
        page = browser.new_page(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
        check_guide(page, Path(scratch), args.screenshots)
        browser.close()
    print("PASS: Help contrast, layout, anchors, copy, visibility, resize, fallback, and screenshots")


if __name__ == "__main__":
    main()
