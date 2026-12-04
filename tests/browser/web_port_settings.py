"""Exercise the Port number UI against the Job #81 browser contract."""

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from agent_pill_order import free_ports, server
from side_panel_restore import mock_markdown


class PortContract:
    """Add typed port settings to a disposable room without rebinding its listeners."""

    def __init__(self, active_port):
        self.state = {"active_port": active_port, "pending_port": None, "error": None}
        self.connectors = []
        self.requests = []

    def broadcast(self):
        for _, frame, old in self.connectors:
            frame.send(json.dumps({"type": "settings", "data": {**old, "web_port": self.state}}))

    def connect(self, page, operator):
        def settings(route):
            response = route.fetch()
            route.fulfill(response=response, json={
                **response.json(), "web_port": {**self.state, "editable": operator},
            })

        def update(route):
            request = route.request
            assert request.method == "PATCH"
            assert request.headers["x-session-token"]
            port = request.post_data_json["port"]
            self.requests.append(port)
            if not operator or port == 57777:
                route.fulfill(status=403, json={"code": "forbidden", "error": "Only the operator can edit the port."})
                return
            if port == 56666:
                route.fulfill(status=409, json={"code": "port_in_use", "error": "That port is in use."})
                return
            pending = None if port == self.state["active_port"] else port
            self.state.update(pending_port=pending, error=None)
            self.broadcast()
            route.fulfill(json={"web_port": {**self.state, "editable": operator}})

        def socket(client):
            upstream = client.connect_to_server()
            self.connectors[:] = [record for record in self.connectors if record[0] is not page]
            record = [page, client, {}]
            self.connectors.append(record)

            def inbound(message):
                event = json.loads(message)
                if event["type"] == "settings":
                    record[2] = event["data"]
                    event["data"]["web_port"] = self.state.copy()
                    message = json.dumps(event)
                client.send(message)

            upstream.on_message(inbound)

        page.route("**/api/settings", settings)
        page.route("**/api/settings/web-port", update)
        page.route_web_socket("**/ws*", socket)


def open_port_settings(page):
    panel = page.locator("#settings-bar")
    if panel.evaluate("element => element.inert"):
        page.get_by_role("button", name="Settings", exact=True).press("Enter")
    server_section = panel.locator('details[data-section="server"]')
    if server_section.get_attribute("open") is None:
        server_section.locator("summary").click()
    return server_section, server_section.get_by_role("spinbutton", name="Port number")


def check(browser, root, screenshots):
    ports = free_ports()
    active = ports[0]
    fixture = PortContract(active)
    wide = browser.new_context(viewport={"width": 1280, "height": 800}, permissions=["clipboard-read", "clipboard-write"])
    first = wide.new_page()
    second = browser.new_page(viewport={"width": 360, "height": 760})
    viewer = browser.new_page(viewport={"width": 820, "height": 780})
    faults = []
    for page in (first, second, viewer):
        mock_markdown(page)
        page.on("pageerror", lambda fault: faults.append(str(fault)))
        fixture.connect(page, operator=page is not viewer)

    with server(root, ports) as url:
        for page in (first, second, viewer):
            page.goto(url)
        server_section, field = open_port_settings(first)
        small_server, small_field = open_port_settings(second)
        view_server, view_field = open_port_settings(viewer)
        def expect_running(control):
            expect(control).to_have_value(str(active))

        for control in (field, small_field, view_field):
            expect_running(control)
        expect(field).to_be_editable()
        expect(view_field).to_have_js_property("readOnly", True)
        expect(server_section.locator("label")).to_have_text([
            "Server name", "Port number", "Loop guard", "Rule refresh", "History load count", "Chat history",
        ])
        expect(server_section.locator("#web-port-pending")).to_be_hidden()
        expect(server_section.locator("#web-port-help")).to_contain_text(f"Running on {active}.")

        for invalid in ("", "80", "-1", "1024.5", "9e3", "65536"):
            field.fill(invalid)
            field.press("Enter")
            expect(field).to_have_attribute("aria-invalid", "true")
            expect(server_section.get_by_role("alert")).to_contain_text(f"Keeping {active}.")
            assert not fixture.requests
        if screenshots:
            server_section.screenshot(path=screenshots / "job82-port-invalid-dark.png")

        next_port = 9000 if active != 9000 else 9001
        field.fill(str(next_port))
        field.press("Enter")
        expect(server_section.locator("#web-port-pending-title")).to_have_text(
            f"Port {next_port} takes effect at the next restart.",
        )
        expect(small_field).to_have_value(str(next_port))
        expect(view_field).to_have_value(str(next_port))
        expect(view_server.get_by_role("button", name="Undo", exact=False)).to_be_hidden()
        expect(server_section.locator("#web-port-active")).to_contain_text(f"running on {active}")
        new_url = f"http://127.0.0.1:{next_port}/"
        expect(server_section.locator("#web-port-new-url")).to_have_text(new_url)
        server_section.get_by_role("button", name="Copy new URL").press("Enter")
        expect(server_section.get_by_role("status")).to_have_text("Copied")
        assert first.evaluate("navigator.clipboard.readText()") == new_url

        second.locator('[data-section="appearance"] summary').click()
        second.locator('[data-section="appearance"]').get_by_text("Light", exact=True).click()
        expect(second.locator("html")).to_have_attribute("data-theme", "light")
        small_server.locator("summary").click()
        assert small_server.locator("#web-port-settings").evaluate("el => el.scrollWidth <= el.clientWidth")
        if screenshots:
            small_server.screenshot(path=screenshots / "job82-port-pending-light.png")

        small_server.get_by_role("button", name=f"Undo (keep {active})").press("Enter")
        expect_running(field)
        expect_running(small_field)
        expect(small_field).to_be_focused()
        expect(server_section.locator("#web-port-pending")).to_be_hidden()
        assert fixture.requests[-1] is None

        field.fill(str(next_port))
        field.press("Tab")
        expect(small_field).to_have_value(str(next_port))
        field.fill(str(active))
        field.press("Enter")
        expect_running(small_field)
        assert fixture.requests[-1] == active

        field.fill("56666")
        field.press("Enter")
        expect(server_section.get_by_role("alert")).to_have_text("That port is in use.")
        expect_running(field)
        expect_running(small_field)

        field.fill("57777")
        field.press("Enter")
        expect(server_section.get_by_role("alert")).to_have_text("Only the operator can edit the port.")
        expect(field).to_have_js_property("readOnly", True)
        expect_running(small_field)

        small_field.fill(str(next_port))
        small_field.press("Enter")
        expect(view_field).to_have_value(str(next_port))
        fixture.state.update(pending_port=None, error={"code": "port_in_use", "attempted_port": next_port})
        fixture.broadcast()
        expect(small_server.get_by_role("alert")).to_have_text(
            f"Port {next_port} couldn’t start (in use). Still running on {active}. The pending change was cleared.",
        )
        expect_running(small_field)
        expect(small_server.locator("#web-port-pending")).to_be_hidden()
        if screenshots:
            small_server.screenshot(path=screenshots / "job82-port-rollback-light.png")
        viewer.reload()
        view_server, view_field = open_port_settings(viewer)
        expect_running(view_field)
        expect(view_server.get_by_role("alert")).to_contain_text(f"Still running on {active}.")
        assert first.url == second.url == viewer.url == url + "/"
        assert not faults, faults


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="port-settings-", dir=args.work_dir) as scratch, sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("DCHATROOM_TEST_BROWSER"))
        check(browser, Path(scratch), args.screenshots)
        browser.close()
    print("PASS: web-port settings, two-browser sync, read-only access, failed writes and restart rollback display")


if __name__ == "__main__":
    main()
