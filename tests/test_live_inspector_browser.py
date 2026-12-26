"""Run the checkout's normal HTTP and MCP servers against a disposable profile."""
import unittest
from contextlib import ExitStack

from aichat.jobs.jobs import JobStore
from tests.test_readiness import LocalServerTestCase, base_url, reserve_ports

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright, "requires Playwright")
class LiveInspectorBrowser(LocalServerTestCase):
    def test_profile(self):
        name = "Fixture/aiChat/data"
        data = self.temp / name
        data.mkdir(parents=True)
        store = JobStore(data / "jobs.json")
        job = store.create("Inspect this job", "job", "general", "author", assignee="tester")
        store.update_status(job["id"], "core.active")
        with ExitStack() as stack:
            web, mcp = [s.getsockname()[1] for s in reserve_ports(stack, 2)]
        process = self.start_server(name, web, mcp)
        self.wait_for_readiness(web, process, 200)
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            page.set_default_timeout(6000)
            page.on("dialog", lambda d: d.accept())
            page.goto(base_url(web))
            page.locator("#inspect-object").click()
            frame = page.frame_locator("#object-inspector iframe")
            frame.locator("nav button").filter(has_text="Inspect this job").click()
            frame.locator("h1").filter(has_text="Inspect this job").wait_for()

            def click(name):
                frame.get_by_role("button", name=name, exact=True).click()

            click("Definition")
            click("Enable channel Review")
            frame.locator("#rules").wait_for()
            click("Dry-run preview")
            click("Activate")
            frame.locator("#state").wait_for()
            click("Execute")
            frame.locator("#state code").filter(has_text="Review").wait_for()
            page.reload()
            page.locator("#inspect-object").click()
            frame.locator("nav button").filter(has_text="Inspect this job").click()
            frame.locator("#state code").filter(has_text="Review").wait_for()
            frame.locator("#action").select_option("approve")
            click("Execute")
            frame.locator("#state code").filter(has_text="Closed").wait_for()
            click("Customize with Agent")
            click("Add to chat draft")
            page.locator("#object-inspector").wait_for(state="hidden")
            self.assertIn("Object context: Job:", page.locator("#input").input_value())
            browser.close()
