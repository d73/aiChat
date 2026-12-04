"""Verify the synced Away sound setting in Chromium against a disposable room."""

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright
from websockets.sync.client import connect

from agent_pill_order import free_ports, server
from away_ui import open_room


AUDIO_PROBE = """
window.playedSounds = [];
window.stoppedSounds = [];
window.Audio = class {
    constructor(src) { this.src = src; this.playing = false; }
    play() { this.playing = true; playedSounds.push(this.src); return Promise.resolve(); }
    pause() { if (this.playing) stoppedSounds.push(this.src); this.playing = false; }
};
"""


def settings(page):
    page.locator("#settings-toggle").evaluate("button => { if (button.ariaExpanded !== 'true') button.click(); }")
    page.locator('details[data-section="alerts"]').evaluate("section => section.open = true")


def check_non_operator_write(page):
    request_id = "non-operator-mute"
    with connect(page.evaluate("ws.url"), additional_headers={"X-Agent-Token": "fixture"}) as socket:
        socket.send(json.dumps({
            "type": "update_settings", "typography_request_id": request_id,
            "data": {"ui_prefs": {"mute_sounds_while_away": False}},
        }))
        for _ in range(30):
            reply = json.loads(socket.recv(timeout=5))
            if reply.get("typography_request_id") == request_id:
                assert reply["data"]["ui_prefs"]["mute_sounds_while_away"] is True
                return
    raise AssertionError("The non-operator preference write received no acknowledgement")


def check_away_mute(browser, directory):
    path = directory / "data" / "settings.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"ui_prefs": {"sounds": {"default": "warm-bell"}}}), encoding="utf-8")
    ports = free_ports()
    contexts = [browser.new_context(viewport={"width": width, "height": 900}, color_scheme="dark")
                for width in (360, 1400)]
    first, second = (context.new_page() for context in contexts)
    errors = []
    for page in (first, second):
        page.add_init_script(AUDIO_PROBE)
        page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
            body="window.marked = {setOptions() {}, parse: text => text};",
        ))
        page.on("pageerror", lambda error: errors.append(str(error)))

    label = "Mute sounds while Away"
    checkbox = first.get_by_role("checkbox", name=label, exact=True)
    other_checkbox = second.get_by_role("checkbox", name=label, exact=True)
    moon = first.get_by_role("button", name="Away", exact=True)
    chip = first.get_by_text("Muted now (Away)")
    suffix = first.locator("#away-banner-muted")
    error_message = first.locator("#away-mute-error")
    agent_preview = first.get_by_role("combobox", name="Default sound")
    attention_preview = first.get_by_role("combobox", name="Needs attention sound")

    with server(directory, ports) as url:
        for page in (first, second):
            open_room(page, url)
            settings(page)
        expect(checkbox).to_be_enabled()
        expect(checkbox).not_to_be_checked()
        expect(other_checkbox).not_to_be_checked()
        expect(checkbox).to_have_accessible_description(
            "No dChatroom sounds play while Away is on, including previews. Visual alerts and decision email continue."
        )
        expect(agent_preview).to_have_value("warm-bell")
        expect(chip).to_be_hidden()
        field = first.locator(".away-mute-setting")
        assert field.evaluate("el => el.getBoundingClientRect().right <= innerWidth && el.scrollWidth <= el.clientWidth")

        moon.click()
        expect(moon).to_have_attribute("aria-pressed", "true")
        expect(suffix).to_be_hidden()
        first.evaluate("alertControls.playNotificationSound('default')")
        assert first.evaluate("playedSounds") == ["/static/sounds/warm-bell.mp3"]
        moon.click()
        expect(moon).to_have_attribute("aria-pressed", "false")

        checkbox.press("Space")
        expect(checkbox).to_be_checked()
        expect(other_checkbox).to_be_checked()
        expect(checkbox).to_be_focused()
        expect(chip).to_be_hidden()
        assert json.loads(path.read_text(encoding="utf-8"))["ui_prefs"] == {
            "sounds": {"default": "warm-bell"}, "mute_sounds_while_away": True,
        }
        check_non_operator_write(first)

        # Refuse a real disk write while keeping the prior preference in memory.
        backup = path.with_suffix(".backup")
        path.rename(backup)
        path.mkdir()
        try:
            checkbox.press("Space")
            expect(error_message).to_have_text("The room did not save the change.")
            expect(error_message).to_have_attribute("role", "alert")
            expect(checkbox).to_be_checked()
            expect(other_checkbox).to_be_checked()
        finally:
            path.rmdir()
            backup.rename(path)

        moon.click()
        expect(suffix).to_have_text("· Muted")
        expect(suffix).to_be_visible()
        expect(chip).to_be_visible()
        expect(second.locator("#away-banner-muted")).to_be_visible()
        assert first.evaluate("stoppedSounds") == ["/static/sounds/warm-bell.mp3"]
        dark = chip.evaluate("el => getComputedStyle(el).backgroundColor")
        first.evaluate("saveAppearanceSettings({theme_mode: 'light'})")
        expect(first.locator("html")).to_have_attribute("data-theme", "light")
        assert chip.evaluate("el => getComputedStyle(el).backgroundColor") != dark
        expect(agent_preview).to_have_attribute("title", "Muted while Away")
        expect(attention_preview).to_have_attribute("title", "Muted while Away")
        first.evaluate("""() => {
            alertControls.playNotificationSound('default');
            alertControls.playAttentionSound('default', 'alert-tone');
            for (const [id, value] of [['.sound-select', 'gentle-pop'], ['#setting-attention-sound', 'pluck']]) {
                const select = document.querySelector(id);
                select.value = value;
                select.dispatchEvent(new Event('change'));
            }
        }""")
        expect(second.locator(".sound-select").first).to_have_value("gentle-pop")
        expect(other_checkbox).to_be_checked()
        assert len(first.evaluate("playedSounds")) == 1

        first.reload()
        expect(first.locator("#mute-sounds-while-away")).to_be_checked()
        expect(suffix).to_be_visible()
        first.goto("about:blank")
        second.goto("about:blank")

    with server(directory, ports) as url:
        open_room(first, url)
        expect(first.locator("#mute-sounds-while-away")).to_be_checked()
        expect(suffix).to_be_visible()
        moon.click()
        expect(suffix).to_be_hidden()
        first.evaluate("alertControls.playNotificationSound('default')")
        assert first.evaluate("playedSounds") == ["/static/sounds/gentle-pop.mp3"]
        first.evaluate("saveAppearanceSettings({idle_away_minutes: 1})")
        expect(first.locator("#idle-away-minutes")).to_have_value("1")

        # Let the real idle timer advance without synthetic Away events.
        expect(suffix).to_be_visible(timeout=75_000)
        assert first.evaluate("stoppedSounds") == ["/static/sounds/gentle-pop.mp3"]
        moon.press("Space")
        expect(moon).to_have_attribute("aria-pressed", "false")
        first.evaluate("alertControls.playAttentionSound('default', 'pluck')")
        assert first.evaluate("playedSounds")[-1] == "/static/sounds/pluck.mp3"
        settings(first)
        checkbox.press("Space")
        expect(checkbox).not_to_be_checked()
        expect(checkbox).to_have_attribute("aria-busy", "false")
        assert json.loads(path.read_text(encoding="utf-8"))["ui_prefs"]["mute_sounds_while_away"] is False

    for context in contexts:
        context.close()
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="away-mute-", dir=args.work_dir) as temporary, sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("DCHATROOM_TEST_BROWSER"))
        check_away_mute(browser, Path(temporary))
        browser.close()
    print("PASS: synced Away mute, audio and previews, settings rollback, reload, restart, and auto-Away")


if __name__ == "__main__":
    main()
