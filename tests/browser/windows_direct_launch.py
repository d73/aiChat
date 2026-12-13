"""Measure actual interactive start.bat launches without a visible test console."""

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import windows_fast_launch as common
from playwright.sync_api import sync_playwright

HIDDEN = subprocess.CREATE_NO_WINDOW
PAINT_TARGET_MS = 1000
COLD_RUNS = 5
CONSOLE_SHIM = """
import os
from pathlib import Path
import sys
import time

def record(url):
    Path(os.environ["DCHATROOM_TEST_DISPATCH"]).write_text(str(time.time_ns()), "ascii")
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


def now_ms():
    return time.time_ns() / 1_000_000


def measure_launch(browser, fixture):
    fixture.activations.unlink(missing_ok=True)
    fixture.dispatch.unlink(missing_ok=True)
    page = browser.new_page()
    browser_timing = []
    page.expose_binding("startupTiming", lambda _, timing: browser_timing.append(timing))
    page.add_init_script("""
        if (location.pathname === '/startup') {
            new PerformanceObserver(entries => {
                const paint = entries.getEntries().find(entry => entry.name === 'first-contentful-paint');
                const navigation = performance.getEntriesByType('navigation')[0];
                if (!paint || !navigation) return;
                const origin = performance.timeOrigin;
                startupTiming({
                    navigation_start_ms: origin + navigation.startTime,
                    response_start_ms: origin + navigation.responseStart,
                    first_paint_ms: origin + paint.startTime,
                });
            }).observe({type: 'paint', buffered: true});
        }
    """)
    started = now_ms()
    child = fixture.control()
    try:
        def activation_or_error():
            if child.poll() not in (None, 0):
                fixture.finish(child)
            urls = fixture.activation_urls()
            if urls:
                return urls[0], now_ms()
            return None

        url, received = common.wait_for(activation_or_error, "no direct browser activation")
        dispatch = int(fixture.dispatch.read_text("ascii")) / 1_000_000
        requested = now_ms()
        page.goto(url, wait_until="commit")
        page.wait_for_url(fixture.origin + "/", timeout=35000)
        ready = now_ms()
        page.wait_for_timeout(150)
        assert len(browser_timing) == 1 and len(fixture.activation_urls()) == 1
        fixture.finish(child)
        checkpoints = {
            "dispatch_ms": dispatch,
            "receipt_ms": received,
            "navigation_requested_ms": requested,
            **browser_timing[0],
            "room_ready_ms": ready,
        }
        return {name: timestamp - started for name, timestamp in checkpoints.items()}
    finally:
        page.close()
        fixture.stop()


def summarize(label, samples):
    paint = [sample["first_paint_ms"] for sample in samples]
    ready = [sample["room_ready_ms"] for sample in samples]
    print(f"{label} ({len(samples)}): first paint median {statistics.median(paint):.1f} ms,"
          f" max {max(paint):.1f} ms. Room ready median {statistics.median(ready):.1f} ms,"
          f" max {max(ready):.1f} ms.")


def benchmark(browser, scratch, runs, *, warm_document):
    if warm_document:
        warm_loopback_renderer(browser)
    fixture = DirectFixture(scratch, "benchmark")
    browser_state = "prewarmed loopback renderer" if warm_document else "fresh browser before first navigation"
    samples = []
    for index in range(runs):
        sample = measure_launch(browser, fixture)
        samples.append(sample)
        print(f"Cold server {index + 1} (ms from batch start): "
              + ", ".join(f"{name.removesuffix('_ms')}={value:.1f}" for name, value in sample.items()))
    maximum = max(sample["first_paint_ms"] for sample in samples)
    output = scratch / "startup-timing.json"
    output.write_text(json.dumps({
        "browser": browser_state,
        "target_ms": PAINT_TARGET_MS,
        "maximum_first_paint_ms": maximum,
        "samples": samples,
    }, indent=2) + "\n", encoding="utf-8")
    print(f"Headless Chrome ({browser_state}). All samples: {output}")
    summarize("First cold run", samples[:1])
    if len(samples) > 1:
        summarize("Subsequent cold runs", samples[1:])
    summarize("All cold runs", samples)
    return maximum


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scratch", type=Path)
    parser.add_argument("--runs", type=int, default=COLD_RUNS)
    parser.add_argument("--acceptance", action="store_true", help="Fail unless all five cold runs paint in under 1 s")
    parser.add_argument("--skip-functional", action="store_true")
    parser.add_argument("--blank-browser", action="store_true")
    parser.add_argument("--wheels", type=Path)
    args = parser.parse_args()
    if args.acceptance and args.runs != COLD_RUNS:
        parser.error(f"--acceptance requires {COLD_RUNS} cold runs")
    maximum = None
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("DCHATROOM_TEST_BROWSER"))
        try:
            if args.runs:
                maximum = benchmark(browser, args.scratch, args.runs, warm_document=not args.blank_browser)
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

    if args.acceptance and maximum >= PAINT_TARGET_MS:
        print(f"FAIL: first-paint maximum {maximum:.1f} ms requires under {PAINT_TARGET_MS} ms.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
