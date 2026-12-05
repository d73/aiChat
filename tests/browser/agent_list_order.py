"""Verify alphabetical person pickers and saved pill order across profiles."""

import argparse
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from agent_pill_order import ROOT, free_ports, heartbeat, post, register, server

sys.path.insert(0, str(ROOT))
from dchatroom.jobs.jobs import JobStore
from dchatroom.server.schedules import ScheduleStore


def open_room(browser, url):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
        body="window.marked = {setOptions() {}, parse: text => text};",
    ))
    page.goto(url)
    page.wait_for_function("ws?.readyState === WebSocket.OPEN && _agentConfigReady")
    return page


def expect_order(page, selector, expected, key="agent"):
    page.wait_for_function("""([selector, key, expected]) => {
        const values = [...document.querySelectorAll(selector)].map(node =>
            key === 'value' ? node.value : node.dataset[key]);
        return JSON.stringify(values) === JSON.stringify(expected);
    }""", arg=[selector, key, expected])


def save_order(page, identities):
    page.evaluate("order => saveAppearanceSettings({agent_pill_order: order})", identities)
    page.wait_for_function("!pendingAppearanceSettings.has('agent_pill_order')")


def check_lists(browser, directory, screenshot, fallback_screenshot):
    data = directory / "data"
    data.mkdir()
    jobs = JobStore(data / "jobs.json")
    job = jobs.create("Review agent lists", "task", "general", "user", status="done")
    jobs.add_message(job["id"], "user", "Keep an open menu during reorder.")
    ScheduleStore(data / "schedules.json").create("Order targets", ["num-ten", "all", "num-two"])
    roster = [("num-ten", "c10"), ("upper", "Coder"), ("num-two", "c2"), ("lower", "coder")]
    ports = free_ports()
    with server(directory, ports) as url:
        agents = {name: register(url, name, label) for name, label in roster}
        for agent in agents.values():
            heartbeat(url, agent)
        first, second = open_room(browser, url), open_room(browser, url)
        errors = []
        for page in (first, second):
            page.on("pageerror", lambda error: errors.append(str(error)))
        first.locator("#settings-toggle").click()
        first.get_by_text("Alerts & Sounds", exact=True).click()
        fallback = ["num-two", "num-ten", "lower", "upper"]
        expect_order(first, "#agent-status .status-pill", fallback)
        expect_order(first, "#sound-settings select", ["default", *fallback])
        if fallback_screenshot:
            first.screenshot(path=fallback_screenshot, animations="disabled")
        sound = first.locator('#sound-settings select[data-agent="num-two"]')
        sound.focus()
        input_box = second.locator("#input")
        input_box.fill("@")
        expect_order(second, "#mention-menu .mention-item", ["all", *fallback], "name")
        input_box.press("ArrowDown")
        expect(second.locator("#mention-menu .active")).to_have_attribute("data-name", "num-two")

        # An absent identity is ignored and newly unsorted agents follow the fallback.
        save_order(first, ["a" * 32, agents["upper"]["identity_id"], agents["num-ten"]["identity_id"]])
        partial = ["upper", "num-ten", "num-two", "lower"]
        expect_order(first, "#sound-settings select", ["default", *partial])
        expect(sound).to_be_focused()
        expect_order(second, "#mention-menu .mention-item", ["all", *fallback], "name")
        expect(second.locator("#mention-menu .active")).to_have_attribute("data-name", "num-two")
        expect(input_box).to_be_focused()
        input_box.press("Tab")
        expect(input_box).to_have_value("@num-two ")

        first.locator("#status-num-two").press("Alt+Shift+ArrowLeft")
        expect_order(second, "#agent-status .status-pill", ["upper", "num-two", "num-ten", "lower"])
        first.wait_for_function("!pendingAppearanceSettings.has('agent_pill_order')")
        second.locator("#jobs-toggle").click()
        second.get_by_role("button", name=f'Job #{job["id"]}: Review agent lists', exact=True).click()
        expect(second.locator("#jobs-conversation-view")).to_be_visible()
        second.locator("#job-reply-target-btn").click()
        expect_order(second, "#job-mention-menu .mention-item", fallback, "name")
        second.locator('#job-mention-menu [data-name="num-two"]').click()
        second.locator("#job-reply-target-btn").click()
        second.locator("#job-mention-menu").press("ArrowDown")
        expect(second.locator("#job-mention-menu .active")).to_have_attribute("data-name", "num-ten")
        second.locator("#job-mention-menu").press("ArrowUp")
        expect(second.locator("#job-mention-menu .active")).to_have_attribute("data-name", "num-two")
        second.evaluate("""() => {
            const menu = document.getElementById('job-mention-menu');
            window.activeAgentOption = menu.querySelector('.active');
            window.selectionChanges = 0;
            new MutationObserver(records => window.selectionChanges += records.length)
                .observe(menu, {subtree: true, attributes: true, attributeFilter: ['aria-activedescendant', 'aria-selected']});
        }""")

        custom = ["lower", "num-ten", "upper", "num-two"]
        save_order(first, [agents[name]["identity_id"] for name in custom])
        expect_order(second, "#agent-status .status-pill", custom)
        expect_order(second, "#mention-toggles .mention-toggle", custom)
        expect_order(second, "#job-mention-menu .mention-item", fallback, "name")
        chosen = second.locator('#job-mention-menu [data-name="num-two"]')
        expect(chosen).to_have_attribute("aria-selected", "true")
        expect(chosen).to_have_class("mention-item active")
        expect(second.locator("#job-mention-menu")).to_be_focused()
        assert chosen.evaluate("option => option === window.activeAgentOption && window.selectionChanges === 0")
        if screenshot:
            second.locator("#jobs-panel").screenshot(path=screenshot)
        second.locator("#job-mention-menu").press("Escape")
        job_input = second.locator("#jobs-conv-input-text")
        job_input.fill("@")
        expect_order(second, "#job-mention-menu .mention-item", ["all", *fallback], "name")
        job_input.fill("@num")
        typed_matches = ["num-two", "num-ten"]
        expect_order(second, "#job-mention-menu .mention-item", typed_matches, "name")
        job_input.press("ArrowDown")
        active = second.locator("#job-mention-menu .active")
        expect(active).to_have_attribute("data-name", "num-ten")
        active_id = active.get_attribute("id")
        reversed_order = list(reversed(custom))
        save_order(first, [agents[name]["identity_id"] for name in reversed_order])
        expect_order(second, "#agent-status .status-pill", reversed_order)
        expect_order(second, "#mention-toggles .mention-toggle", reversed_order)
        expect_order(second, "#job-mention-menu .mention-item", typed_matches, "name")
        expect(active).to_have_attribute("data-name", "num-ten")
        expect(job_input).to_have_attribute("aria-activedescendant", active_id)
        expect(job_input).to_be_focused()
        job_input.press("Enter")
        expect(job_input).to_have_value("@num-ten ")
        job_input.fill("")
        save_order(first, [agents[name]["identity_id"] for name in custom])
        expect_order(second, "#agent-status .status-pill", custom)

        second.locator("#job-waiting-toggle").click()
        wait = second.locator("#job-wait-person")
        alphabetical = ["", "num-two", "num-ten", "lower", "upper", "user"]
        action = second.locator(".job-wait-person-action")
        expect_order(second, "#job-wait-person option", alphabetical, "value")
        expect(action).to_be_disabled()
        wait.select_option("upper")
        save_order(first, [agents[name]["identity_id"] for name in reversed(custom)])
        expect_order(second, "#agent-status .status-pill", list(reversed(custom)))
        expect_order(second, "#job-wait-person option", alphabetical, "value")
        expect(wait).to_have_value("upper")
        expect(action).to_be_enabled()
        second.locator("#job-waiting-toggle").click()
        second.locator("#job-waiting-toggle").click()
        expect_order(second, "#job-wait-person option", alphabetical, "value")

        first.get_by_role("button", name="Start a session").click()
        designer = first.locator("#session-design-agent")
        expect_order(first, "#session-design-agent option", list(reversed(custom)), "value")
        designer.select_option("upper")
        save_order(second, [agents[name]["identity_id"] for name in custom])
        expect_order(first, "#session-design-agent option", custom, "value")
        expect(designer).to_have_value("upper")
        first.evaluate("showCastPreview('debate')")
        cast_options = first.locator(".session-cast-select").first.locator("option")
        expect(cast_options).to_have_count(len(custom) + 1)
        assert cast_options.evaluate_all("options => options.map(option => option.value)") == [*custom, "user"]

        token = second.evaluate("window.SESSION_TOKEN")
        renamed = post(url, "/api/label/lower", {"label": "Zulu"}, {"X-Session-Token": token})
        assert renamed["new_name"] == "zulu"
        heartbeat(url, agents["lower"], "zulu")
        expected = ["zulu", *custom[1:]]
        expect_order(second, "#agent-status .status-pill", expected)
        second.reload()
        expect_order(second, "#agent-status .status-pill", expected)
        expect_order(second, "#sound-settings select", ["default", *expected])
        second.locator("#schedules-toggle").click()
        expect(second.locator(".schedule-targets")).to_have_text("@num-ten @all @num-two")
        save_order(second, [agents[name]["identity_id"] for name in ("num-two", "num-ten")])
        expect(second.locator(".schedule-targets")).to_have_text("@num-two @all @num-ten")

        second.evaluate("""applyAgentConfig({...agentConfig,
            pending: {identity_id: 'f'.repeat(32), state: 'pending', label: 'Pending'},
        })""")
        expect(second.locator("#status-pending")).to_have_count(1)
        expect(second.locator('#sound-settings select[data-agent="pending"]')).to_have_count(1)
        second.locator("#input").fill("@")
        expect(second.locator('#mention-menu [data-name="pending"]')).to_have_count(0)
        expect(second.locator('#mention-menu [data-name="all"]')).to_be_visible()

        people = ["a1", "a2", "a3", "a4", "a5", "a6", "a7", "a8",
                  "fischer", "karpov", "kasparov", "magnus", "vishy"]
        second.evaluate("""names => applyAgentConfig(Object.fromEntries(names.map((name, index) =>
            [name, { label: name[0].toUpperCase() + name.slice(1),
                identity_id: index.toString(16).padStart(32, '0'), state: 'active' }])))""", list(reversed(people)))
        main_input = second.locator("#input")
        main_input.fill("")
        main_input.fill("@")
        expect_order(second, "#mention-menu .mention-item", ["all", *people], "name")
        main_input.press("ArrowDown")
        main_input.press("Enter")
        expect(main_input).to_have_value("@a1 ")
        assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--screenshot", type=Path)
    parser.add_argument("--fallback-screenshot", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="agent-list-order-", dir=args.work_dir) as scratch, sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("DCHATROOM_TEST_BROWSER"))
        check_lists(browser, Path(scratch), args.screenshot, args.fallback_screenshot)
        browser.close()
    print("PASS: filtered agent ordering, focused menus, fallback, identity rename, reload, and cross-profile sync")


if __name__ == "__main__":
    main()
