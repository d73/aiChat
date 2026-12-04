"""Exercise the Decision email reply-check setting in a disposable room."""

import argparse
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from agent_pill_order import free_ports, server
from away_ui import open_room
from decision_template_check import cache_marked, open_away


LABEL = "Decision email reply-check interval"
KEY = "decision_email_reply_check"
SAVE = "**/api/settings/decision-email-reply-check"
CONTRAST = """element => {
    const context = document.createElement('canvas').getContext('2d');
    const lineage = [];
    for (let node = element; node; node = node.parentElement) lineage.unshift(node);
    context.fillStyle = 'white';
    context.fillRect(0, 0, 1, 1);
    for (const node of lineage) {
        context.fillStyle = getComputedStyle(node).backgroundColor;
        context.fillRect(0, 0, 1, 1);
    }
    const luminance = () => {
        const rgb = [...context.getImageData(0, 0, 1, 1).data].slice(0, 3).map(value => {
            const srgb = value / 255;
            return srgb <= 0.04045 ? srgb / 12.92 : ((srgb + 0.055) / 1.055) ** 2.4;
        });
        return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2];
    };
    const background = luminance();
    context.fillStyle = getComputedStyle(element).color;
    context.fillRect(0, 0, 1, 1);
    const foreground = luminance();
    return (Math.max(background, foreground) + 0.05) / (Math.min(background, foreground) + 0.05);
}"""


def room_control(page, url):
    cache_marked(page)
    open_room(page, url)
    page.get_by_role("button", name="Settings", exact=True).press("Enter")
    open_away(page)
    field = page.locator("#decision-email-check")
    return field, field.get_by_role("textbox", name=LABEL)


def browser_contract(browser, url, screenshots):
    state = {"effective_seconds": 900, "saved_minutes": None, "can_edit": True}
    requests = []
    failure = None

    def settings(route, projection):
        response = route.fetch()
        route.fulfill(response=response, json={**response.json(), KEY: projection})

    def save(route):
        request = route.request
        assert request.method == "POST"
        assert request.headers["x-session-token"]
        minutes = request.post_data_json["minutes"]
        assert type(minutes) is int
        requests.append(minutes)
        if failure:
            code, status = failure
            route.fulfill(status=status, json={"code": code})
        else:
            state.update(saved_minutes=minutes, effective_seconds=60 * minutes)
            route.fulfill(json={KEY: state})

    page = browser.new_page(viewport={"width": 1280, "height": 840})
    page.route("**/api/settings", lambda route: settings(route, state))
    page.route(SAVE, save)
    faults = []
    page.on("pageerror", lambda fault: faults.append(str(fault)))
    field, control = room_control(page, url)
    active = field.get_by_role("status")
    error = field.get_by_role("alert")
    expect(control).to_be_editable()
    expect(control).to_have_value("15")
    expect(control).to_have_attribute("type", "text")
    expect(control).to_have_attribute("inputmode", "numeric")
    expect(control).to_have_accessible_description("Enter a positive whole number of minutes (default 15). "
                                                   "This interval applies while a decision email is pending. "
                                                   "Saves on Enter or when you leave the field.")
    expect(field.get_by_text("minutes", exact=True)).to_be_visible()
    assert field.evaluate("node => node.nextElementSibling.id === 'decision-template-check'")
    expect(active).to_have_text("Every 15 min")
    for theme, width in (("dark", 1280), ("light", 360)):
        page.set_viewport_size({"width": width, "height": 840})
        page.evaluate("theme => saveAppearanceSettings({theme_mode: theme})", theme)
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        for element in (field.locator("label"), control, active, field.locator("#decision-email-check-help")):
            assert element.evaluate(CONTRAST) >= 4.5, (theme, element, element.evaluate(CONTRAST))
        for invalid in ("abc", "", " ", "0", "-5", "1.5", "2e1", "150119987579017"):
            control.fill(invalid)
            control.press("Enter")
            expect(control).to_be_focused()
            expect(control).to_have_attribute("aria-invalid", "true")
            expect(error).to_contain_text("Previous setting (15 min) stays active until fixed.")
            expect(control).to_have_accessible_description(
                re.compile(r"Enter a positive whole number of minutes \(1 or more\)"),
            )
            expect(active).to_have_text("Active: 15 min")
        assert error.evaluate(CONTRAST) >= 4.5
        assert error.evaluate("el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= innerWidth")
        assert not requests
        if screenshots:
            field.screenshot(path=screenshots / f"job97-invalid-{theme}.png")
        if theme == "dark":
            control.fill("1")  # Clear the error before measuring the normal light state.

    control.fill("  024  ")
    control.press("Enter")
    expect(active).to_have_text("Every 24 min")
    expect(control).to_have_value("24")
    expect(control).to_be_focused()
    expect(error).to_have_count(0)
    if screenshots:
        field.screenshot(path=screenshots / "job97-active-light.png")

    failure = ("state_unavailable", 503)
    control.fill("21")
    control.press("Enter")
    expect(error).to_contain_text("Could not save the interval.")
    expect(active).to_have_text("Active: 24 min")
    expect(control).to_be_focused()
    expect(control).to_have_value("21")
    assert state["saved_minutes"] == 24
    failure = ("invalid_minutes", 400)
    control.press("Enter")
    expect(control).to_have_attribute("aria-invalid", "true")
    expect(active).to_have_text("Active: 24 min")
    failure = None
    control.press("Tab")
    expect(active).to_have_text("Every 21 min")
    expect(control).not_to_be_focused()

    failure = ("operator_required", 403)
    control.fill("22")
    control.press("Enter")
    expect(error).to_contain_text("Only the room operator can save")
    expect(control).to_have_js_property("readOnly", True)
    expect(control).to_have_value("21")
    expect(control).to_be_focused()
    assert requests == [24, 21, 21, 21, 22]
    page.close()

    viewer = browser.new_page()
    viewer.route("**/api/settings", lambda route: settings(route, {**state, "can_edit": False}))
    viewer.route(SAVE, save)
    viewer_field, viewer_control = room_control(viewer, url)
    expect(viewer_field.get_by_role("status")).to_have_text("Every 21 min")
    expect(viewer_control).to_have_js_property("readOnly", True)
    viewer_control.press("2")
    viewer_control.press("Enter")
    expect(viewer_control).to_have_value("21")
    assert requests == [24, 21, 21, 21, 22]
    viewer.close()

    legacy = browser.new_page()
    state.update(effective_seconds=90, saved_minutes=None)
    failure = None
    legacy.route("**/api/settings", lambda route: settings(route, state))
    legacy.route(SAVE, save)
    legacy_field, legacy_control = room_control(legacy, url)
    expect(legacy_field.get_by_role("status")).to_have_text("Every 90 sec")
    expect(legacy_control).to_have_value("")
    legacy_control.fill("15")
    legacy_control.press("Enter")
    expect(legacy_field.get_by_role("status")).to_have_text("Every 15 min")
    expect(legacy_control).to_have_value("15")
    legacy.close()
    assert not faults, faults


def persistence(browser, directory):
    with server(directory, free_ports()) as url:
        page = browser.new_page()
        field, control = room_control(page, url)
        expect(field.get_by_role("status")).to_have_text("Every 15 min")
        control.fill("19")
        control.press("Enter")
        expect(field.get_by_role("status")).to_have_text("Every 19 min")
        page.close()
    with server(directory, free_ports()) as url:
        page = browser.new_page()
        field, control = room_control(page, url)
        expect(control).to_have_value("19")
        expect(field.get_by_role("status")).to_have_text("Every 19 min")
        page.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--fixture-only", action="store_true", help="Run before the companion server branch is present.")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="decision-email-check-", dir=args.work_dir) as temporary, sync_playwright() as playwright:
        root = Path(temporary)
        browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("DCHATROOM_TEST_BROWSER"))
        with server(root, free_ports()) as url:
            browser_contract(browser, url, args.screenshots)
        if not args.fixture_only:
            persistence(browser, root)
        browser.close()
    print("PASS: Decision email interval browser behavior, permission, errors, focus, contrast and narrow layout"
          + ("" if args.fixture_only else ", and persistence across server restart"))


if __name__ == "__main__":
    main()
