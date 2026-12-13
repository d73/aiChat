"""Measure actual interactive start.bat launches without a visible test console."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import statistics
import subprocess
from threading import Thread
import time

from playwright.sync_api import sync_playwright

import windows_fast_launch as common

HIDDEN = subprocess.CREATE_NO_WINDOW
CONSOLE_SHIM = """
import os
from pathlib import Path
import sys
import time

def record(url):
    Path(os.environ["DCHATROOM_TEST_DISPATCH"]).write_text(str(time.monotonic()), "ascii")
    with Path(os.environ["DCHATROOM_TEST_ACTIVATIONS"]).open("a", encoding="ascii") as stream:
        stream.write(url + "\\n")

class ErrorRecorder:
    def __init__(self, original):
        self.original = original
    def __getattr__(self, attr):
        return getattr(self.original, attr)
    def write(self, text):
        with Path(os.environ["DCHATROOM_TEST_CONSOLE"]).open("a", encoding="utf-8") as stream:
            stream.write(text)
        return self.original.write(text)

os.startfile = record
sys.stderr = ErrorRecorder(sys.stderr)
"""


class DirectFixture(common.LaunchFixture):
    def __init__(self, scratch, name, **kwargs):
        super().__init__(scratch, name, **kwargs)
        # Failed interactive launches still pause on a real console. The
        # isolated copy has no operator at its hidden console to press a key.
        (self.root / "windows" / "pause_if_interactive.bat").write_text("@exit /b 0\n", "ascii")
        self.instrumentation = self.root / "instrumentation"
        self.instrumentation.mkdir()
        (self.instrumentation / "sitecustomize.py").write_text(CONSOLE_SHIM, "utf-8")
        self.launches = 0
        self.dispatch = self.root / "dispatch.txt"

    def control(self, action="start", *, quiet=False):
        if action != "start":
            return super().control(action, quiet=quiet)
        arguments = [os.environ["ComSpec"], "/d", "/c", r"windows\start.bat"]
        if quiet:
            return subprocess.Popen(
                [*arguments, "--no-pause"], cwd=self.root, env=self.env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=HIDDEN,
                text=True, errors="replace",
            )
        self.launches += 1
        diagnostic = self.root / f"console-{self.launches}.txt"
        env = self.env | {
            "PYTHONPATH": str(self.instrumentation),
            "DCHATROOM_TEST_ACTIVATIONS": str(self.activations),
            "DCHATROOM_TEST_CONSOLE": str(diagnostic),
            "DCHATROOM_TEST_DISPATCH": str(self.dispatch),
        }
        info = subprocess.STARTUPINFO()
        info.dwFlags = subprocess.STARTF_USESHOWWINDOW
        info.wShowWindow = subprocess.SW_HIDE
        # A real console preserves start.bat's interactive detection. It stays
        # hidden, and the shim records only the intended shell activation.
        child = subprocess.Popen(
            arguments, cwd=self.root, env=env, startupinfo=info, creationflags=subprocess.CREATE_NEW_CONSOLE,
        )
        child.diagnostic = diagnostic
        return child

    @staticmethod
    def finish(process, *, success=True):
        try:
            output, _ = process.communicate(timeout=45)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=5)
            raise
        if hasattr(process, "diagnostic"):
            output = process.diagnostic.read_text("utf-8") if process.diagnostic.exists() else ""
        assert (process.returncode == 0) == success, (process.returncode, output)
        return output


def warm_loopback_renderer(browser):
    class PaintFixture(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"<!doctype html><p>Browser paint fixture</p>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), PaintFixture) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True)
        thread.start()
        page = browser.new_page()
        try:
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            page.wait_for_function("performance.getEntriesByName('first-contentful-paint').length > 0")
        finally:
            page.close()
            server.shutdown()
            thread.join()


def benchmark(browser, scratch, runs, *, warm_document):
    if warm_document:
        warm_loopback_renderer(browser)
    fixture = DirectFixture(scratch, "benchmark")
    paint_times = []
    ready_times = []
    for index in range(runs):
        fixture.activations.unlink(missing_ok=True)
        page = browser.new_page()
        paint = []
        page.expose_binding("startupPaint", lambda _, timestamp: paint.append(timestamp / 1000))
        page.add_init_script("""
            if (location.pathname === '/startup') {
                new PerformanceObserver(entries => {
                    const paint = entries.getEntries().find(entry => entry.name === 'first-contentful-paint');
                    if (paint) startupPaint(performance.timeOrigin + paint.startTime);
                }).observe({type: 'paint', buffered: true});
            }
        """)
        started = time.monotonic()
        started_wall = time.time()
        child = fixture.control()
        try:
            def activation_or_error():
                if child.poll() not in (None, 0):
                    fixture.finish(child)
                return fixture.activation_urls()
            common.wait_for(activation_or_error, "no direct browser activation")
            page.goto(fixture.activation_urls()[0], wait_until="commit")
            page.wait_for_url(fixture.origin + "/", timeout=35000)
            ready = time.monotonic()
            page.wait_for_timeout(150)
            assert paint and len(fixture.activation_urls()) == 1
            fixture.finish(child)
            paint_times.append(paint[0] - started_wall)
            ready_times.append(ready - started)
            dispatch = float(fixture.dispatch.read_text("ascii")) - started
            print(f"Cold server {index + 1}: activation {dispatch:.3f} s,"
                  f" paint {paint_times[-1]:.3f} s, ready {ready_times[-1]:.3f} s")
        finally:
            page.close()
            fixture.stop()
    browser_state = "prewarmed loopback renderer" if warm_document else "fresh browser before first navigation"
    print(f"Headless Chrome ({browser_state}), {runs} cold servers.")
    print(f"First paint median {statistics.median(paint_times):.3f} s, max {max(paint_times):.3f} s")
    print(f"Room ready median {statistics.median(ready_times):.3f} s, max {max(ready_times):.3f} s")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scratch", type=Path)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--skip-functional", action="store_true")
    parser.add_argument("--blank-browser", action="store_true")
    parser.add_argument("--wheels", type=Path)
    args = parser.parse_args()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("DCHATROOM_TEST_BROWSER"))
        try:
            if args.runs:
                benchmark(browser, args.scratch, args.runs, warm_document=not args.blank_browser)
            if not args.skip_functional:
                common.LaunchFixture = DirectFixture
                common.test_launch(browser, args.scratch)
                common.test_failure(browser, args.scratch)
                common.test_quiet_and_foreign(args.scratch)
                if args.wheels:
                    for quiet in (False, True):
                        common.test_regex_repair(browser, args.scratch, args.wheels, quiet=quiet)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
