"""Exercise role selection and message routing in an isolated browser session."""

import argparse
import json
import os
from pathlib import Path
from shutil import copy2, copytree, ignore_patterns
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

import agent_pill_order
from agent_pill_order import free_ports, post, server


def fixture_install(directory):
    install = directory / "install"
    root = agent_pill_order.ROOT
    for name in ("aichat", "static", "patterns", "session_templates"):
        copytree(root / name, install / name, ignore=ignore_patterns("__pycache__"))
    copytree(root / "scripts", install / "scripts")
    copy2(root / "config" / "config.toml", install)
    (install / "config.local.toml").write_text(
        '[role_groups]\n'
        'leaders = ["Architect", "Reviewer", "Orchestrator", "Security Lead", "UX Lead"]\n'
        'workers = ["Builder", "QA"]\n',
        encoding="utf-8",
    )
    return install


def check_browser(page, directory, screenshot):
    install = fixture_install(directory)
    saved_roles = {
        "watch-a": "Observer",
        "custom-lead": "-Leaders-", "custom-work": "-Workers-",
        "legacy-lead": "Leader", "wide-lead": "Ｌｅａｄｅｒ",
        "legacy-work": "Worker", "wide-work": "Ｗｏｒｋｅｒ",
    }
    data = directory / "data"
    data.mkdir()
    (data / "roles.json").write_text(json.dumps(saved_roles), encoding="utf-8")
    with patch.object(agent_pill_order, "ROOT", install), server(directory, free_ports()) as url:
        agents = {
            name: post(url, "/api/register", {"base": "codex", "name": name, "role": role})
            for name, role in (
                ("fischer", "Architect"), ("rev-a", "Reviewer"), ("orch-a", "Orchestrator"),
                ("sec-a", "Security Lead"), ("ux-a", "UX Lead"), ("builder-a", "Builder"),
            )
        }
        for name in ("watch-a", "custom-lead", "custom-work"):
            agents[name] = post(url, "/api/register", {"base": "codex", "name": name})
        page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
            content_type="text/javascript",
            body="window.marked = {setOptions() {}, parse: text => text};",
        ))
        page.goto(url)
        page.wait_for_function("() => ws?.readyState === WebSocket.OPEN && historyReceived")

        headers = {"X-Session-Token": page.evaluate("window.__SESSION_TOKEN__")}

        def read_status():
            response = page.request.get(f"{url}/api/status", headers=headers)
            assert response.ok, response.status
            return response.json()

        status = read_status()
        assert status["rev-a"]["role"] == "Reviewer"
        assert status["rev-a"]["mention_role"] == ["reviewer", "Reviewer"]
        assert status["rev-a"]["mention_roles"] == [["reviewer", "Reviewer"], ["leaders", "Leaders"]]
        assert status["watch-a"]["mention_roles"] == [["observer", "Observer"]]
        for name in ("custom-lead", "custom-work"):
            role = saved_roles[name]
            assert status[name]["role"] == role
            assert {"leaders", "workers"}.isdisjoint(alias for alias, _ in status[name]["mention_roles"])

        row = page.locator("#mention-toggles")
        all_agents = row.get_by_role("button", name="@all", exact=True)
        leaders = row.get_by_role("button", name="Leaders", exact=True)
        workers = row.get_by_role("button", name="Workers", exact=True)
        reviewer = row.locator('[data-agent="rev-a"]')
        architect = row.locator('[data-agent="fischer"]')
        observer = row.locator('[data-agent="watch-a"]')
        buttons = row.locator(":scope > button")
        expect(buttons.nth(0)).to_have_text("@all")
        expect(buttons.nth(1)).to_have_text("Workers")
        expect(buttons.nth(2)).to_have_text("Leaders")
        expect(buttons).to_have_count(3 + len(agents))
        expect(row.locator(".mention-toggle")).to_have_count(len(agents))
        expect(row.locator(".mention-role-toggle")).to_have_text(["Workers", "Leaders"])
        expect(leaders).to_have_attribute("data-hint", "Leaders: @fischer, @orch-a, @rev-a, @sec-a, @ux-a")
        expect(workers).to_have_attribute("data-hint", "Workers: @builder-a")
        ordered_names = [name for name in reversed(agents) if name not in {"custom-lead", "custom-work"}]
        page.evaluate("order => applySettings({agent_pill_order: order})",
                      [agents[name]["identity_id"] for name in ordered_names])
        expect(row.locator(".mention-toggle").first).to_have_attribute("data-agent", "watch-a")

        observer.click()
        reviewer.click()
        leaders.focus()
        leaders.press("Space")
        expect(leaders).to_have_attribute("aria-pressed", "true")
        leaders.press("Space")
        reviewer.click()
        expect(leaders).to_have_attribute("aria-pressed", "false")
        if screenshot:
            row.screenshot(path=str(screenshot.with_stem(screenshot.stem + "-partial")))
        leaders.click()
        expect(leaders).to_have_attribute("aria-pressed", "true")
        expect(reviewer).to_have_class("mention-toggle active")
        expect(architect).to_have_class("mention-toggle active")
        expect(workers).to_have_attribute("aria-pressed", "false")
        if screenshot:
            row.screenshot(path=str(screenshot))
        reviewer.click()
        expect(leaders).to_have_attribute("aria-pressed", "false")
        expect(reviewer).to_have_class("mention-toggle")
        expect(architect).to_have_class("mention-toggle active")
        expect(observer).to_have_class("mention-toggle active")
        all_agents.click()
        all_agents.click()

        def wakes(name, text):
            queue = directory / "data" / "identity_triggers" / agents[name]["identity_id"]
            return [entry for path in queue.glob("*.json")
                    if text in (entry := json.loads(path.read_text(encoding="utf-8")))["text"]]

        def send_and_check(text, targets):
            input_box = page.locator("#input")
            input_box.fill(text)
            input_box.press("Enter")
            expect(input_box).to_have_value("")
            deadline = time.monotonic() + 4
            while not all(wakes(name, text) for name in targets):
                assert time.monotonic() < deadline, (text, targets)
                page.wait_for_timeout(50)
            assert {name for name in agents if wakes(name, text)} == targets
            assert all(len(wakes(name, text)) == 1 for name in targets)

        leaders_before = {"fischer", "rev-a", "orch-a", "sec-a", "ux-a"}
        send_and_check("@Architect exact title without a pill", {"fischer"})
        send_and_check("@reviewer reviewer only", {"rev-a"})
        send_and_check("@Reviewer @LeAdErS overlapping test", leaders_before)
        send_and_check("@workers saved alias collision", {"builder-a"})
        send_and_check("@Orchestrator @SECURITY-LEAD @ux lead multi-word roles", {"orch-a", "sec-a", "ux-a"})
        send_and_check("@observer ungrouped role", {"watch-a"})

        def set_role(name, role):
            response = page.request.post(f"{url}/api/roles/{name}", data={"role": role},
                                         headers=headers)
            assert response.ok

        leaders.focus()
        set_role("rev-a", "QA")
        expect(row.locator(".mention-role-toggle")).to_have_text(["Workers", "Leaders"])
        expect(leaders).to_be_focused()
        expect(workers).to_have_attribute("data-hint", "Workers: @builder-a, @rev-a")
        send_and_check("@leaders after reassignment", leaders_before - {"rev-a"})
        send_and_check("@QA @workers after reassignment", {"builder-a", "rev-a"})
        if screenshot:
            row.screenshot(path=str(screenshot.with_stem(screenshot.stem + "-reassigned")))

        set_role("rev-a", "")
        expect(workers).to_have_attribute("data-hint", "Workers: @builder-a")
        workers.focus()
        set_role("builder-a", "")
        expect(workers).to_have_count(0)
        expect(all_agents).to_be_focused()
        set_role("builder-a", "Builder")
        expect(workers).to_have_attribute("data-hint", "Workers: @builder-a")
        status = read_status()
        assert status["rev-a"]["role"] == ""
        assert status["rev-a"]["mention_role"] == ["", ""]
        assert status["rev-a"]["mention_roles"] == []

        for group, label, ordinary, fullwidth, wide_label, wide_alias, members in (
            ("leaders", "Leaders", "legacy-lead", "wide-lead", "Ｌｅａｄｅｒ", "ｌｅａｄｅｒ",
             leaders_before - {"rev-a"}),
            ("workers", "Workers", "legacy-work", "wide-work", "Ｗｏｒｋｅｒ", "ｗｏｒｋｅｒ",
             {"builder-a"}),
        ):
            ordinary_label = label[:-1]
            for name in (ordinary, fullwidth):
                agents[name] = post(url, "/api/register", {"base": "codex", "name": name})
            expect(row.locator(f'[data-agent="{fullwidth}"]')).to_be_visible()
            expect(row.locator(".mention-role-toggle")).to_have_text(["Workers", "Leaders"])
            status = read_status()
            assert status[ordinary]["role"] == ordinary_label
            assert status[fullwidth]["role"] == wide_label
            assert status[ordinary]["mention_role"] == [group, label]
            assert status[fullwidth]["mention_role"] == [wide_alias, wide_label]
            assert status[ordinary]["mention_roles"] == [[group, label]]
            assert status[fullwidth]["mention_roles"] == [[wide_alias, wide_label], [group, label]]
            send_and_check(f"@{wide_alias} exact full-width role", {fullwidth})
            send_and_check(f"@{group} built-in parity", members | {ordinary, fullwidth})
            send_and_check(f"@{wide_alias} @{group} built-in overlap", members | {ordinary, fullwidth})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="role-mentions-", dir=args.work_dir) as work_dir, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"),
        )
        check_browser(browser.new_page(viewport={"width": 1200, "height": 800}), Path(work_dir), args.screenshot)
        browser.close()
    print("PASS: grouped role pills, focus, reassignment, full-width parity, and reserved-alias isolation")


if __name__ == "__main__":
    main()
