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
    for name in ("dchatroom", "static", "patterns", "session_templates"):
        copytree(root / name, install / name, ignore=ignore_patterns("__pycache__"))
    for name in ("run.py", "config.toml"):
        copy2(root / name, install)
    (install / "config.local.toml").write_text(
        '[role_groups]\n'
        'leaders = ["Architect", "Reviewer", "Orchestrator", "Security Lead", "UX Lead"]\n'
        'workers = ["Builder", "QA"]\n',
        encoding="utf-8",
    )
    return install


def check_browser(page, directory, screenshot):
    install = fixture_install(directory)
    saved_roles = {"custom-lead": "-Leaders-", "custom-work": "-Workers-"}
    data = directory / "data"
    data.mkdir()
    (data / "roles.json").write_text(json.dumps(saved_roles), encoding="utf-8")
    with patch.object(agent_pill_order, "ROOT", install), server(directory, free_ports()) as url:
        agents = {
            name: post(url, "/api/register", {"base": "codex", "name": name, "role": role})
            for name, role in (
                ("arch-a", "Architect"), ("rev-a", "Reviewer"), ("orch-a", "Orchestrator"),
                ("sec-a", "Security Lead"), ("ux-a", "UX Lead"), ("builder-a", "Builder"),
                ("watch-a", "Observer"),
            )
        }
        for name in saved_roles:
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
        for name, role in saved_roles.items():
            assert status[name]["role"] == role
            assert {"leaders", "workers"}.isdisjoint(alias for alias, _ in status[name]["mention_roles"])

        row = page.locator("#mention-toggles")
        all_agents = row.get_by_role("button", name="@all", exact=True)
        leaders = row.get_by_role("button", name="Leaders", exact=True)
        workers = row.get_by_role("button", name="Workers", exact=True)
        reviewer = row.get_by_role("button", name="Reviewer", exact=True)
        architect = row.get_by_role("button", name="Architect", exact=True)
        observer = row.get_by_role("button", name="Observer", exact=True)
        qa = row.get_by_role("button", name="QA", exact=True)
        expect(row.locator(":scope > button").nth(0)).to_have_text("@all")
        expect(row.locator(".mention-role-toggle")).to_have_text(
            ["Leaders", "Workers", "Architect", "Builder", "Observer",
             "Orchestrator", "Reviewer", "Security Lead", "UX Lead"]
        )
        expect(reviewer).to_have_attribute("title", "Reviewer: @rev-a")
        expect(leaders).to_have_attribute("title", "Leaders: @arch-a, @orch-a, @rev-a, @sec-a, @ux-a")
        expect(workers).to_have_attribute("title", "Workers: @builder-a")
        ordered_names = [name for name in reversed(agents) if name not in saved_roles]
        page.evaluate("order => applySettings({agent_pill_order: order})",
                      [agents[name]["identity_id"] for name in ordered_names])
        expect(row.locator(".mention-toggle").first).to_have_attribute("data-agent", "watch-a")

        observer.click()
        reviewer.focus()
        reviewer.press("Space")
        expect(reviewer).to_have_attribute("aria-pressed", "true")
        expect(leaders).to_have_attribute("aria-pressed", "false")
        if screenshot:
            row.screenshot(path=str(screenshot.with_stem(screenshot.stem + "-partial")))
        leaders.click()
        expect(leaders).to_have_attribute("aria-pressed", "true")
        expect(reviewer).to_have_attribute("aria-pressed", "true")
        expect(architect).to_have_attribute("aria-pressed", "true")
        expect(workers).to_have_attribute("aria-pressed", "false")
        if screenshot:
            row.screenshot(path=str(screenshot))
        reviewer.click()
        expect(leaders).to_have_attribute("aria-pressed", "false")
        expect(reviewer).to_have_attribute("aria-pressed", "false")
        expect(architect).to_have_attribute("aria-pressed", "true")
        expect(observer).to_have_attribute("aria-pressed", "true")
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

        leaders_before = {"arch-a", "rev-a", "orch-a", "sec-a", "ux-a"}
        send_and_check("@reviewer reviewer only", {"rev-a"})
        send_and_check("@Reviewer @LeAdErS overlapping test", leaders_before)
        send_and_check("@workers saved alias collision", {"builder-a"})
        send_and_check("@Orchestrator @SECURITY-LEAD @ux lead multi-word roles", {"orch-a", "sec-a", "ux-a"})
        send_and_check("@observer ungrouped role", {"watch-a"})

        def set_role(name, role):
            response = page.request.post(f"{url}/api/roles/{name}", data={"role": role},
                                         headers=headers)
            assert response.ok

        reviewer.focus()
        set_role("rev-a", "QA")
        expect(reviewer).to_have_count(0)
        expect(qa).to_be_visible()
        expect(all_agents).to_be_focused()
        expect(workers).to_have_attribute("title", "Workers: @builder-a, @rev-a")
        send_and_check("@leaders after reassignment", leaders_before - {"rev-a"})
        send_and_check("@QA @workers after reassignment", {"builder-a", "rev-a"})
        if screenshot:
            row.screenshot(path=str(screenshot.with_stem(screenshot.stem + "-reassigned")))

        leaders.focus()
        set_role("rev-a", "")
        expect(qa).to_have_count(0)
        expect(workers).to_have_attribute("title", "Workers: @builder-a")
        expect(leaders).to_be_focused()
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
            for name, role in ((ordinary, ordinary_label), (fullwidth, wide_label)):
                agents[name] = post(url, "/api/register", {"base": "codex", "name": name, "role": role})
            expect(row.get_by_role("button", name=wide_label, exact=True)).to_be_visible()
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
            headless=True, executable_path=os.environ.get("DCHATROOM_TEST_BROWSER"),
        )
        check_browser(browser.new_page(viewport={"width": 1200, "height": 800}), Path(work_dir), args.screenshot)
        browser.close()
    print("PASS: grouped role pills, focus, reassignment, full-width parity, and reserved-alias isolation")


if __name__ == "__main__":
    main()
