"""Sync the filter across isolated profiles, an older writer and a server restart."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from agent_pill_order import free_ports, server
from side_panel_restore import mock_markdown
from mention_highlight import check_non_operator_writes


def check(browser, directory):
    path = directory / "data" / "settings.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"ui_prefs": {"sidebar_mode": "sidebar"}}), encoding="utf8")
    first, second = browser.new_page(), browser.new_page()
    for page in (first, second):
        mock_markdown(page)
        page.set_default_timeout(6000)

    def button(page):
        return page.locator("#channel-sidebar .job-filter-trigger")

    with server(directory, free_ports()) as url:
        first.goto(url)
        second.goto(url)
        expect(button(second)).to_be_visible()
        button(first).click()
        first.locator('#jobs-view-filter input[value="archived"]').check()
        first.locator('#jobs-view-filter input[value="attention"]').check()
        # A broadcast within the debounce window must not erase local edits.
        first.evaluate("applyUiPrefs({sidebar_mode: 'sidebar', job_filters: ['done']})")
        label = "Filter Jobs: Closed, Needs You (0)"
        expect(button(second)).to_have_accessible_name(label)
        check_non_operator_writes(second, [({"job_filters": ["done"]}, False)])
        second.reload()
        expect(button(second)).to_have_accessible_name(label)
        second.evaluate("""ws.send(JSON.stringify({type: 'update_settings',
            data: {ui_prefs: {sidebar_mode: 'sidebar', channel_attention: 'flash'}}}))""")
        first.wait_for_function("_serverUiPrefs.channel_attention === 'flash'")
        expect(button(first)).to_have_accessible_name(label)
        assert json.loads(path.read_text(encoding="utf8"))["ui_prefs"]["job_filters"] == ["archived", "attention"]
        # Keep changes made while the socket is down through the next settings frame.
        first.evaluate("""() => {
            const socket = ws;
            ws = null;
            document.querySelector('#jobs-view-filter input[value="open"]').click();
            window.restoreFilterSocket = () => { ws = socket; };
        }""")
        first.wait_for_timeout(350)
        first.evaluate("""() => {
            window.restoreFilterSocket();
            applyUiPrefs(_serverUiPrefs);
        }""")
        second.wait_for_function("_serverUiPrefs.job_filters?.includes('open')")
        expect(button(second)).to_have_accessible_name("Filter Jobs: To Do, Closed, Needs You (0)")
        first.evaluate("""document.querySelector('#jobs-view-filter input[value="open"]').click()""")
        expect(button(second)).to_have_accessible_name(label)
        first.close()
        second.close()

    with server(directory, free_ports()) as url:
        page = browser.new_page()
        mock_markdown(page)
        page.goto(url)
        expect(button(page)).to_have_accessible_name(label)
        button(page).click()
        page.locator('#jobs-view-filter input[value="all"]').check()
        page.wait_for_function("_serverUiPrefs.job_filters?.length === 0")
        page.reload()
        expect(button(page)).to_have_accessible_name("Filter Jobs: All")
        assert json.loads(path.read_text(encoding="utf8"))["ui_prefs"]["job_filters"] == []
        page.close()


if __name__ == "__main__":
    with TemporaryDirectory() as folder, sync_playwright() as playwright:
        chromium = playwright.chromium.launch(headless=True)
        check(chromium, Path(folder))
        chromium.close()
    print("PASS: synced OR selection, debounce, old client, independent reload, restart and All reset")
