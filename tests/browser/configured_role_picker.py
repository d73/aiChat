"""Exercise both configured role pickers and the wrapper against a disposable server."""

import argparse
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

import agent_pill_order
from agent_pill_order import free_ports, post, server
from role_mentions import fixture_install

sys.path.insert(0, str(agent_pill_order.ROOT))
from dchatroom.wrappers.wrapper import _register_instance


TITLES = ["Architect", "Builder", "Designer", "Orchestrator", "QA", "Reviewer", "Support", "Warden"]
EMPTY_NOTE = "No roles configured in [role_groups]. Add titles in config.local.toml to assign roles."


def check_picker(page, directory, setting, screenshot_dir):
    install = fixture_install(directory)
    local = install / "config.local.toml"
    if setting is None:
        local.unlink()
    else:
        local.write_text(setting, encoding="utf-8")
    data = directory / "data"
    data.mkdir()
    (data / "roles.json").write_text(json.dumps({"legacy": "Worker"}), encoding="utf-8")
    ports = free_ports()
    with patch.object(agent_pill_order, "ROOT", install), server(directory, ports) as url:
        legacy = post(url, "/api/register", {"base": "codex", "name": "legacy"})
        post(url, "/api/send", {"text": "Role picker fixture"}, {"Authorization": f"Bearer {legacy['token']}"})
        page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
            content_type="text/javascript", body="window.marked = {setOptions() {}, parse: text => text};",
        ))
        page.goto(url)
        page.wait_for_function("() => ws?.readyState === WebSocket.OPEN && historyReceived")
        pill = page.locator("#status-legacy")
        message = page.locator("#messages .message[data-sender=legacy]")
        bubble = message.locator(".bubble-role")
        status_picker = page.locator(".pill-popover")
        bubble_picker = page.locator(".bubble-role-picker")
        def open_picker(trigger):
            if trigger is bubble:
                message.hover()
            trigger.click()

        if setting is None:
            pill.click()
            expect(status_picker.get_by_role("button", name="None", exact=True)).to_be_visible()
            custom = status_picker.locator(".pill-popover-custom-input")
            custom.fill("Observer")
            custom.press("Enter")
            expect(bubble).to_have_text("Observer")
            open_picker(bubble)
            expect(bubble_picker.locator(".bubble-role-input")).to_be_visible()
            expect(bubble_picker.get_by_role("button", name="Observer", exact=True)).to_be_visible()
            return

        try:
            _register_instance(urlsplit(url).port, "codex", name="refused", role="Wry")
        except RuntimeError as exc:
            assert str(exc) == "Role 'Wry' is not in [role_groups]."
        else:
            raise AssertionError("The wrapper started with an unlisted role.")

        if setting == "[role_groups]\n":
            for trigger, picker in ((pill, status_picker), (bubble, bubble_picker)):
                open_picker(trigger)
                expect(picker.get_by_text(EMPTY_NOTE, exact=True)).to_be_visible()
                expect(picker.locator(".role-preset-chip")).to_have_count(0)
                expect(picker.locator("input[placeholder^=Custom]")).to_have_count(0)
                page.keyboard.press("Escape")
                expect(picker).to_have_count(0)
                expect(trigger).to_be_focused()
            return

        pickers = ((pill, status_picker, "status"), (bubble, bubble_picker, "bubble"))
        for trigger, picker, prefix in pickers:
            open_picker(trigger)
            chips = picker.locator(".role-preset-chip")
            expect(chips).to_have_text(TITLES)
            expect(chips.first).to_be_enabled()
            expect(picker.locator("input[placeholder^=Custom]")).to_have_count(0)
            expect(picker.locator('[aria-pressed="true"]')).to_have_count(0)
            if screenshot_dir:
                picker.screenshot(path=screenshot_dir / f"job181-{prefix}-unselected.png")
            page.keyboard.press("Escape")

        for trigger, picker, prefix in pickers:
            open_picker(trigger)
            reviewer = picker.get_by_role("button", name="Reviewer", exact=True)

            def reject(route):
                route.continue_(post_data=json.dumps({"role": "Wry"}))
            page.route("**/api/roles/legacy", reject)
            reviewer.click()
            expect(picker.get_by_role("alert")).to_have_text("Role 'Wry' is not in [role_groups].")
            page.unroute("**/api/roles/legacy", reject)
            reviewer.click()
            expect(picker).to_have_count(0)
            expect(bubble).to_have_text("Reviewer")
            expect(trigger).to_be_focused()
            open_picker(trigger)
            expect(reviewer).to_have_attribute("aria-pressed", "true")
            expect(reviewer).to_have_attribute("title", "Click to clear role")
            if screenshot_dir:
                picker.screenshot(path=screenshot_dir / f"job181-{prefix}-selected.png")
            reviewer.press("Escape")
            expect(picker).to_have_count(0)
            expect(trigger).to_be_focused()
            open_picker(trigger)
            reviewer.click()
            expect(picker).to_have_count(0)
            expect(bubble).to_have_text("choose a role")
            open_picker(trigger)
            expect(reviewer).to_be_enabled()
            expect(picker.locator('[aria-pressed="true"]')).to_have_count(0)
            if screenshot_dir:
                picker.screenshot(path=screenshot_dir / f"job181-{prefix}-cleared.png")
            reviewer.press("Escape")

        headers = {"X-Session-Token": page.evaluate("window.__SESSION_TOKEN__")}
        for title in TITLES:
            result = page.request.post(f"{url}/api/roles/legacy", headers=headers, data={"role": title})
            assert result.ok and result.json()["role"] == title, title


def check_equivalent_leader_title(page, directory):
    install = fixture_install(directory)
    (install / "config.local.toml").write_text('[role_groups]\nleaders = ["Boss"]\n', encoding="utf-8")
    (directory / "data").mkdir()
    with patch.object(agent_pill_order, "ROOT", install), server(directory, free_ports()) as url:
        leader = post(url, "/api/register", {"base": "codex", "name": "boss", "role": "Boß"})
        post(url, "/api/send", {"text": "Boss fixture"}, {"Authorization": f"Bearer {leader['token']}"})
        page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
            content_type="text/javascript", body="window.marked = {setOptions() {}, parse: text => text};",
        ))
        page.goto(url)
        page.wait_for_function("() => ws?.readyState === WebSocket.OPEN && historyReceived")
        headers = {"X-Session-Token": page.evaluate("window.__SESSION_TOKEN__")}
        registry = directory / "data" / "registry.json"
        message = page.locator("#messages .message[data-sender=boss]")
        bubble = message.locator(".bubble-role")
        for trigger, picker in (
            (page.locator("#status-boss"), page.locator(".pill-popover")),
            (bubble, page.locator(".bubble-role-picker")),
        ):
            restored = page.request.post(f"{url}/api/roles/boss", headers=headers, data={"role": "Boß"})
            assert restored.ok and restored.json()["role"] == "Boß"
            expect(bubble).to_have_text("Boß")
            instance = json.loads(registry.read_text(encoding="utf-8"))["instances"]["boss"]
            assert instance["identity_id"] == leader["identity_id"] and instance["leader_authority"]
            if trigger is bubble:
                message.hover()
            trigger.click()
            boss = picker.get_by_role("button", name="Boss", exact=True)
            expect(boss).to_have_attribute("aria-pressed", "true")
            boss.click()
            expect(picker).to_have_count(0)
            expect(bubble).to_have_text("choose a role")
            instance = json.loads(registry.read_text(encoding="utf-8"))["instances"]["boss"]
            assert instance["identity_id"] == leader["identity_id"] and not instance.get("leader_authority")
            assert not page.request.get(f"{url}/api/roles").json().get("boss")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument("--screenshot-dir", type=Path)
    args = parser.parse_args()
    configured = (
        '[role_groups]\nleaders = ["Warden", "Designer", "Architect", "Reviewer", "Orchestrator"]\n'
        'workers = ["Builder", "QA", "Support"]\n'
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True, executable_path=os.environ.get("DCHATROOM_TEST_BROWSER"),
        )
        for setting in (configured, "[role_groups]\n", None):
            with TemporaryDirectory(prefix="role-picker-", dir=args.work_dir) as work_dir:
                page = browser.new_page(viewport={"width": 1200, "height": 800})
                check_picker(page, Path(work_dir), setting, args.screenshot_dir)
                page.close()
        with TemporaryDirectory(prefix="role-equivalence-", dir=args.work_dir) as work_dir:
            check_equivalent_leader_title(browser.new_page(viewport={"width": 1200, "height": 800}), Path(work_dir))
        browser.close()
    print("PASS: configured pickers, Unicode-equivalent Leader clear, rejected wrapper roles, empty and absent tables")


if __name__ == "__main__":
    main()
