"""Hidden Windows controller and headless browser test for the startup tab."""

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
from contextlib import closing
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from playwright.sync_api import expect, sync_playwright

PROJECT = Path(__file__).resolve().parents[2]
HIDDEN = subprocess.CREATE_NO_WINDOW
HTTP = build_opener(ProxyHandler({}))
CONTROLLER = r"""
param($Root, $Action, $Activations, [switch]$Quiet)
function global:Start-Process {
    param($FilePath, $ArgumentList, $WorkingDirectory, $WindowStyle, [switch]$PassThru)
    if ($FilePath -like 'http://127.0.0.1:*') {
        [IO.File]::AppendAllLines($Activations, [string[]]@($FilePath))
        return
    }
    Microsoft.PowerShell.Management\Start-Process -FilePath $FilePath -ArgumentList $ArgumentList `
        -WorkingDirectory $WorkingDirectory -WindowStyle $WindowStyle -PassThru:$PassThru
}
if ($Action -eq 'start' -and -not $Quiet) {
    & (Join-Path $Root 'windows\server_ctl.ps1') $Action -Interactive
} else {
    & (Join-Path $Root 'windows\server_ctl.ps1') $Action
}
exit $LASTEXITCODE
"""


def wait_for(predicate, description, timeout=35):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.025)
    raise AssertionError(description)


def free_ports():
    with closing(socket.socket()) as first, closing(socket.socket()) as second:
        for listener in (first, second):
            listener.bind(("127.0.0.1", 0))
        return first.getsockname()[1], second.getsockname()[1]


class LaunchFixture:
    def __init__(self, scratch, name, *, fail=False):
        self.root = scratch / name
        self.root.mkdir()
        self.activations = self.root / "activations.txt"
        self.helper = self.root / "record-activations.ps1"
        self.helper.write_text(CONTROLLER, encoding="ascii")
        for name in ("aichat", "windows", "static", "config", "patterns", "session_templates"):
            shutil.copytree(PROJECT / name, self.root / name, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(PROJECT / "scripts", self.root / "scripts")
        (self.root / "tools").mkdir()
        shutil.copy2(PROJECT / "tools/requirements.txt", self.root / "tools")
        if fail:
            startup = self.root / "aichat" / "server" / "run.py"
            source = startup.read_text("utf-8")
            source = source.replace(
                "        startup.bind()\n    try:",
                "        startup.bind()\n    try:\n        if args.interactive_start:\n"
                "            time.sleep(4)\n            raise RuntimeError('FIXTURE sensitive diagnostic')",
            )
            startup.write_text(source, "utf-8")
        shutil.copytree(sys.prefix, self.root / ".venv", ignore=shutil.ignore_patterns("__pycache__"))
        self.web, self.mcp = free_ports()
        self.origin = f"http://127.0.0.1:{self.web}"
        self.env = {
            key: value for key, value in os.environ.items() if not key.startswith("AICHAT_") and key != "PYTHONPATH"
        }
        self.env.update(
            AICHAT_PORT=str(self.web), AICHAT_MCP_HTTP_PORT=str(self.mcp),
            AICHAT_DATA_DIR=str(self.root / "data"), AICHAT_UPLOAD_DIR=str(self.root / "uploads"),
            PYTHONDONTWRITEBYTECODE="1",
        )

    def control(self, action="start", *, quiet=False):
        args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", str(self.helper), str(self.root), action, str(self.activations)]
        if quiet:
            args.append("-Quiet")
        return subprocess.Popen(
            args, cwd=self.root, env=self.env, creationflags=HIDDEN, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
        )

    @staticmethod
    def finish(process, *, success=True):
        output, _ = process.communicate(timeout=45)
        assert (process.returncode == 0) == success, (process.returncode, output)
        return output

    def activation_urls(self):
        return self.activations.read_text("ascii").splitlines() if self.activations.exists() else []

    def request_status(self):
        try:
            with HTTP.open(self.origin + "/startup/status", timeout=0.5) as response:
                return json.load(response)
        except OSError:
            return {}

    @staticmethod
    def port_is_closed(port):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return False
        except OSError:
            return True

    def stop(self):
        process = self.control("stop")
        process.communicate(timeout=45)
        wait_for(lambda: self.port_is_closed(self.web), "fixture web listener stayed open")
        wait_for(lambda: self.port_is_closed(self.mcp), "fixture MCP listener stayed open")


def test_launch(browser, scratch):
    fixture = LaunchFixture(scratch, "success")
    page = browser.new_page()
    paint = []
    page.expose_binding("startupPaint", lambda _: paint.append(time.monotonic()))
    page.add_init_script("""
        if (location.pathname === '/startup') {
          const observer = new PerformanceObserver(entries => {
            if (entries.getEntries().some(e => e.name === 'first-contentful-paint')) startupPaint();
          });
          observer.observe({type: 'paint', buffered: true});
        }
    """)
    started = time.monotonic()
    cold = fixture.control()
    try:
        wait_for(fixture.activation_urls, "no cold browser activation")
        page.goto(fixture.activation_urls()[0], wait_until="commit")
        page.wait_for_url(fixture.origin + "/", timeout=35000)
        ready = time.monotonic()
        page.wait_for_timeout(150)
        print(f"Cold first paint: {(paint[0] - started):.3f}s. Same-tab ready: {(ready - started):.3f}s.")
        fixture.finish(cold)
        pid = fixture.request_status()["pid"]
        with page.expect_websocket(lambda socket: "/startup/client" in socket.url):
            page.reload(wait_until="domcontentloaded")
        # The lease must outlive the server's disconnect grace, proving that
        # this tab reconnected rather than just waiting out the grace period.
        page.wait_for_timeout(3250)
        assert fixture.request_status().get("tab") is True, "room reload lost the launcher tab lease"
        fixture.finish(fixture.control())
        for launch in (fixture.control(), fixture.control()):
            fixture.finish(launch)
        assert len(fixture.activation_urls()) == 1, fixture.activation_urls()
        assert fixture.activation_urls()[0].startswith(fixture.origin + "/startup#")
        assert fixture.request_status()["pid"] == pid
        page.close()
        reopen = fixture.control()
        wait_for(lambda: len(fixture.activation_urls()) == 2, "closed tab was not reopened")
        next_page = browser.new_page()
        next_page.goto(fixture.activation_urls()[1])
        next_page.wait_for_url(fixture.origin + "/")
        fixture.finish(reopen)
        next_page.close()
    finally:
        fixture.stop()


def test_failure(browser, scratch):
    fixture = LaunchFixture(scratch, "failure", fail=True)
    launch = fixture.control()
    page = browser.new_page(reduced_motion="reduce")
    try:
        wait_for(fixture.activation_urls, "no failure browser activation")
        page.goto(fixture.activation_urls()[0], wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name="Starting aiChat…")).to_be_visible()
        page.screenshot(path=scratch / "job251-loading.png")
        for route in ("/", "/api/ready", "/api/settings", "/static/index.html", "/mcp"):
            try:
                with HTTP.open(fixture.origin + route, timeout=1) as response:
                    raise AssertionError((route, response.status))
            except HTTPError as error:
                assert error.code == 404, (route, error.code)
        wrong_host = Request(fixture.origin + "/startup/status", headers={"Host": "localhost"})
        try:
            with HTTP.open(wrong_host, timeout=1) as response:
                raise AssertionError(("unexpected Host accepted", response.status))
        except HTTPError as error:
            assert error.code == 403, error.code
        assert fixture.port_is_closed(fixture.mcp), "MCP listened during the forced early initialization failure"
        expect(page.get_by_role("alert")).to_contain_text("Couldn't start aiChat")
        expect(page.get_by_role("alert")).not_to_contain_text("FIXTURE sensitive diagnostic")
        page.screenshot(path=scratch / "job251-failure.png")
        requests = []
        page.on("request", lambda request: requests.append((request.method, request.url)))
        page.get_by_role("button", name="Check again").click()
        page.wait_for_timeout(50)
        assert requests == [("GET", fixture.origin + "/startup/status")], requests
        fixture.finish(launch, success=False)
        wait_for(lambda: fixture.port_is_closed(fixture.web), "failed startup left the web listener")
        wait_for(lambda: fixture.port_is_closed(fixture.mcp), "failed startup left the MCP listener")
    finally:
        page.close()
        fixture.stop()


def test_quiet_and_foreign(scratch):
    fixture = LaunchFixture(scratch, "quiet")
    try:
        fixture.finish(fixture.control(quiet=True))
        wait_for(lambda: fixture.request_status().get("state") == "ready", "quiet server did not start")
        assert not fixture.activation_urls()
    finally:
        fixture.stop()
    with closing(socket.socket()) as listener:
        fixture = LaunchFixture(scratch, "foreign")
        listener.bind(("127.0.0.1", fixture.web))
        listener.listen()
        diagnostic = fixture.finish(fixture.control(), success=False)
        assert "Another service is using the configured port." in diagnostic, diagnostic
        assert str(fixture.root) not in diagnostic, diagnostic
        assert not fixture.activation_urls()
        assert listener.getsockname()[1] == fixture.web


def test_regex_repair(browser, scratch, wheels, *, quiet, success=True):
    name = "repair-quiet" if quiet else "repair-interactive" if success else "repair-unavailable"
    fixture = LaunchFixture(scratch, name)
    site = (fixture.root / ".venv" / "Lib" / "site-packages").resolve(strict=True)
    assert site.is_relative_to(fixture.root.resolve(strict=True)), site
    for package in (site / "regex", *site.glob("regex-*.dist-info")):
        assert package.resolve(strict=True).parent == site, package
        shutil.rmtree(package)
    fixture.env.update(PIP_NO_INDEX="1", PIP_FIND_LINKS=str(wheels), PIP_NO_INPUT="1")
    if not quiet:
        ready_to_check = fixture.root / "allow-dependency-check"
        runner = fixture.root / "aichat" / "server" / "run.py"
        source = runner.read_text("utf-8")
        before_check = "            check_interactive_dependencies(data_dir)"
        assert source.count(before_check) == 1, "Interactive dependency check is missing"
        runner.write_text(source.replace(before_check, '''            until = time.monotonic() + 20
            while not (ROOT / "allow-dependency-check").exists():
                if time.monotonic() >= until:
                    raise TimeoutError("Startup tab did not paint before dependency verification")
                time.sleep(0.025)
            check_interactive_dependencies(data_dir)'''), "utf-8")
    python = fixture.root / ".venv" / "Scripts" / "python.exe"

    def import_regex():
        return subprocess.run(
            [str(python), "-B", "-c", "import regex"], cwd=fixture.root, env=fixture.env, timeout=10,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=HIDDEN,
        )

    assert python.is_file() and import_regex().returncode != 0
    try:
        if quiet:
            child = subprocess.Popen(
                ["cmd.exe", "/d", "/c", r"windows\start.bat", "--no-pause"], cwd=fixture.root, env=fixture.env,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                creationflags=HIDDEN, text=True, errors="replace",
            )
            fixture.finish(child)
            assert not fixture.activation_urls()
        else:
            child = fixture.control()
            wait_for(fixture.activation_urls, "interactive start with missing regex did not activate")
            page = browser.new_page()
            try:
                page.goto(fixture.activation_urls()[0])
                expect(page.get_by_role("heading", name="Starting aiChat")).to_be_visible()
                assert import_regex().returncode != 0
                assert fixture.request_status().get("state") == "starting"
                ready_to_check.touch()
                if not success:
                    try:
                        with HTTP.open(fixture.origin + "/api/ready", timeout=1) as response:
                            raise AssertionError(("room admitted during repair", response.status))
                    except HTTPError as error:
                        assert error.code == 404, error.code
                    assert fixture.port_is_closed(fixture.mcp), "MCP listened during failed repair"
                if success:
                    page.wait_for_url(fixture.origin + "/")
                    fixture.finish(child)
                else:
                    expect(page.get_by_role("alert")).to_contain_text(
                        "The local server stopped during startup.", timeout=25000,
                    )
                    expect(page.get_by_role("alert")).not_to_contain_text("regex")
                    assert page.url == fixture.origin + "/startup"
                    fixture.finish(child, success=False)
                    assert fixture.port_is_closed(fixture.web) and fixture.port_is_closed(fixture.mcp)
                    diagnostic = (fixture.root / "logs" / "server-startup.stderr.log").read_text("utf-8")
                    assert "Dependency repair exited with code 1" in diagnostic
                    assert import_regex().returncode != 0
                    print("Failed regex repair passed: sanitized page, local log, and closed listeners.")
                    return
            finally:
                page.close()
        assert import_regex().returncode == 0
        wait_for(lambda: fixture.request_status().get("state") == "ready", "repaired server did not start")
        print(f"Regex repair passed for {'quiet' if quiet else 'interactive'} startup.")
    finally:
        fixture.stop()


if __name__ == "__main__":
    scratch = Path(sys.argv[1]).resolve()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"))
        try:
            test_launch(browser, scratch)
            test_failure(browser, scratch)
            test_quiet_and_foreign(scratch)
            if len(sys.argv) > 2:
                wheels = Path(sys.argv[2]).resolve(strict=True)
                for quiet in (False, True):
                    test_regex_repair(browser, scratch, wheels, quiet=quiet)
                empty = scratch / "no-wheels"
                empty.mkdir()
                test_regex_repair(browser, scratch, empty, quiet=False, success=False)
        finally:
            browser.close()
