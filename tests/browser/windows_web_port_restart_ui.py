"""Opt-in browser and Windows controller check on disposable loopback listeners."""

import json
import os
from pathlib import Path
import socket
import sys
import unittest

from playwright.sync_api import expect, sync_playwright

from side_panel_restore import mock_markdown
from web_port_settings import open_port_settings

TESTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(TESTS.parent), str(TESTS)]

from aichat.common.web_ports import read_runtime
from test_windows_web_port_restart import WindowsWebPortRestartTests


class BrowserPortRestart(WindowsWebPortRestartTests):
    def test_server_controls(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"))
            page = browser.new_page(viewport={"width": 360, "height": 800})
            mock_markdown(page)
            page.goto(f"http://127.0.0.1:{self.old}/")
            page.wait_for_function("ws?.readyState === WebSocket.OPEN")
            panel, _ = open_port_settings(page)
            restart = panel.get_by_role("button", name="Restart", exact=True)
            shutdown = panel.get_by_role("button", name="Shutdown", exact=True)
            expect(panel.locator("#server-controls")).not_to_contain_text("Server controls")
            expect(restart).to_be_visible()
            expect(shutdown).to_be_visible()
            self.assertTrue(panel.evaluate("el => el.scrollWidth <= el.clientWidth"))
            self.assertAlmostEqual(restart.bounding_box()["y"], shutdown.bounding_box()["y"], delta=1)
            if os.environ.get("AICHAT_SERVER_SCREENSHOT"):
                panel.locator("summary").scroll_into_view_if_needed()
                box = panel.bounding_box()
                box["height"] = shutdown.bounding_box()["y"] + shutdown.bounding_box()["height"] - box["y"] + 18
                page.screenshot(path=os.environ["AICHAT_SERVER_SCREENSHOT"], clip=box)
            requests = []
            page.on("request", lambda req: requests.append(req.url) if req.url.endswith("/api/settings/server") else None)
            for button in (shutdown, restart):
                page.once("dialog", lambda dialog: dialog.dismiss())
                button.press("Enter")
            self.assertEqual(requests, [])
            page.route("**/api/settings/server", lambda route: route.fulfill(
                status=409, json={"error": "Server busy."}), times=1)
            page.once("dialog", lambda dialog: dialog.accept())
            restart.press("Enter")
            expect(panel.locator("#server-action-status")).to_have_text("Server busy.")
            expect(restart).to_be_enabled()
            expect(restart).to_be_focused()
            self.prove_running(self.old)
            previous = read_runtime(self.data_dir)["pid"]
            page.once("dialog", lambda dialog: dialog.accept())
            with page.expect_response("**/api/settings/server", timeout=30000) as result:
                restart.click()
            self.assertEqual(result.value.status, 202)
            page.wait_for_event("load", timeout=60000)
            page.wait_for_function("ws?.readyState === WebSocket.OPEN")
            self.assertNotEqual(previous, read_runtime(self.data_dir)["pid"])
            self.prove_running(self.old)
            browser.close()

    def test_browser_stage_switch_and_rollback(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"),
            )
            first = browser.new_page(viewport={"width": 1240, "height": 850})
            second = browser.new_page(viewport={"width": 360, "height": 800})
            problems = []
            frames = []

            def incoming(message):
                event = json.loads(message)
                if event.get("type") == "settings" and event["data"].get("web_port"):
                    frames.append(event["data"]["web_port"])

            second.on("websocket", lambda websocket: websocket.on("framereceived", incoming))
            for page in (first, second):
                mock_markdown(page)
                page.on("pageerror", lambda error: problems.append(str(error)))

            def open_at(page, port):
                page.goto(f"http://127.0.0.1:{port}/")
                page.wait_for_function("ws?.readyState === WebSocket.OPEN")
                panel, field = open_port_settings(page)
                expect(field).to_be_editable()
                expect(field).to_have_value(str(port))
                expect(panel.locator("#web-port-help")).to_contain_text(f"Running on {port}.")
                return panel, field

            def stage(field, requested):
                field.fill(str(requested))
                field.press("Enter")

            first_panel, first_field = open_at(first, self.old)
            second_panel, second_field = open_at(second, self.old)
            stage(first_field, self.new)
            expect(second_field).to_have_value(str(self.new))
            expect(second_panel.locator("#web-port-active")).to_contain_text(f"running on {self.old}")
            self.assertTrue(any(item["pending_port"] == self.new for item in frames), frames)
            pending_url = first_panel.locator("#web-port-new-url").text_content()
            self.assertEqual(pending_url, f"http://127.0.0.1:{self.new}/")
            self.prove_running(self.old)

            self.control("restart")
            self.prove_running(self.new)
            with self.assertRaises(OSError):
                socket.create_connection(("127.0.0.1", self.old), timeout=1)
            first_panel, first_field = open_at(first, self.new)
            _, second_field = open_at(second, self.new)
            expect(first_panel.locator("#web-port-pending")).to_be_hidden()
            self.assertIsNone(self.settings(self.new)["pending_port"])
            self.assertEqual(first.url, pending_url)

            stage(first_field, self.other)
            expect(second_field).to_have_value(str(self.other))
            old_pid = read_runtime(self.data_dir)["pid"]
            launcher = self.root / "scripts/run.py"
            launcher.write_text(
                'import sys as _test_sys\n'
                'if "--web-port-candidate" in _test_sys.argv:\n'
                '    raise SystemExit("fixture candidate startup failure")\n'
                + launcher.read_text("utf-8"), "utf-8",
            )
            self.control("restart", 1)
            self.prove_running(self.new)
            self.assertNotEqual(read_runtime(self.data_dir)["pid"], old_pid)
            self.assertEqual(self.settings(self.new)["error"], {
                "code": "startup_failed", "attempted_port": self.other,
            })
            for page in (first, second):
                panel, _ = open_at(page, self.new)
                expect(panel.locator("#web-port-pending")).to_be_hidden()
                expect(panel.get_by_role("alert")).to_have_text(
                    f"Port {self.other} couldn’t start. Still running on {self.new}. The pending change was cleared.",
                )
            self.assertEqual(self.store.read()["active_port"], self.new)
            self.assertFalse(problems, problems)
            browser.close()


if __name__ == "__main__":
    suite = unittest.TestSuite([BrowserPortRestart("test_server_controls"),
                                BrowserPortRestart("test_browser_stage_switch_and_rollback")])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful() or bool(result.skipped))
