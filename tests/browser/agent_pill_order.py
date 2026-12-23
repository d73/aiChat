"""Exercise the agent-pill order in Chromium against a disposable aiChat server."""

import argparse
from contextlib import closing, contextmanager, ExitStack
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[2]


def free_ports():
    with ExitStack() as stack:
        listeners = [stack.enter_context(closing(socket.socket())) for _ in range(2)]
        for listener in listeners:
            listener.bind(("127.0.0.1", 0))
        return [listener.getsockname()[1] for listener in listeners]


@contextmanager
def server(directory, ports, *, root=None):
    root = ROOT if root is None else root
    web, http = ports
    url = f"http://127.0.0.1:{web}"
    log_path = directory / "server.log"
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen([
            sys.executable, str(root / "scripts/run.py"), "--port", str(web),
            "--mcp-http-port", str(http),
            "--data-dir", str(directory / "data"), "--upload-dir", str(directory / "uploads"),
        ], cwd=root, stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and process.poll() is None:
                try:
                    with urlopen(url, timeout=1):
                        break
                except (URLError, TimeoutError):
                    time.sleep(0.1)
            else:
                raise RuntimeError(log_path.read_text(encoding="utf-8"))
            yield url
        finally:
            if process.poll() is None:
                if os.name == "nt":
                    # The venv launcher owns a child interpreter on Windows.
                    subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=subprocess.CREATE_NO_WINDOW, check=False)
                else:
                    process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=8)


def post(url, route, payload, headers=None):
    headers = {"Content-Type": "application/json", **(headers or {})}
    with urlopen(Request(url + route, data=json.dumps(payload).encode(), headers=headers), timeout=5) as response:
        return json.load(response)


def register(url, name, label):
    return post(url, "/api/register", {"base": "codex", "name": name, "label": label})


def heartbeat(url, agent, name=None):
    post(url, f"/api/heartbeat/{name or agent['name']}", {},
         {"Authorization": f"Bearer {agent['token']}"})


def check_order(page, lower, upper=None):
    page.wait_for_function("""([lower, upper]) => {
        const ids = selector => [...document.querySelectorAll(selector)].map(pill => pill.dataset.agent);
        const all = document.getElementById('mention-all-toggle');
        const names = all?.textContent === 'All' ?
            all.dataset.hint.slice(5).split(', ').map(handle => handle.slice(1)) : ids('#mention-toggles .mention-toggle');
        return JSON.stringify(names) === JSON.stringify(lower)
            && JSON.stringify(ids('#agent-status .status-pill')) === JSON.stringify(upper);
    }""", arg=[lower, lower if upper is None else upper])
    if lower:
        expect(page.locator("#mention-toggles > :first-child")).to_have_text(re.compile(r"^(?:@all|All)$"))


def wait_for_preview_grip(page, source_box, down, pointer):
    page.wait_for_function("""([source, down, pointer]) => {
        const preview = document.querySelector('.reorder-preview')?.getBoundingClientRect();
        if (!preview) return false;
        return Math.abs(preview.left - (source.x + pointer[0] - down[0])) < 1.1
            && Math.abs(preview.top - (source.y + pointer[1] - down[1])) < 1.1
            && Math.abs(preview.width - source.width) < 1.1
            && Math.abs(preview.height - source.height) < 1.1;
    }""", arg=[source_box, down, pointer])


def drag_before(page, source, target, screenshot=None, cancel=False, row="#agent-status"):
    pill = lambda agent: page.locator(f"{row} [data-agent='{agent}']")
    start = pill(source).bounding_box()
    end = pill(target).bounding_box()
    assert start and end
    # Exercise a corner grab on the cancellation path and a center grab on a drop.
    x = start["x"] + (5 if cancel else start["width"] / 2)
    y = start["y"] + (3 if cancel else start["height"] / 2)
    target_x = end["x"] + 4
    threshold_x = x + (8 if target_x > x else -8)
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(threshold_x, y)
    wait_for_preview_grip(page, start, (x, y), (threshold_x, y))
    page.mouse.move(target_x, y, steps=12)
    wait_for_preview_grip(page, start, (x, y), (target_x, y))
    expect(page.locator(".reorder-origin")).to_have_count(1)
    expect(page.locator(".reorder-preview")).to_be_visible()
    marker = page.locator(".reorder-drop-indicator")
    expect(marker).to_be_visible()
    marker_box = marker.bounding_box()
    target_box = pill(target).bounding_box()
    assert marker_box and target_box
    assert abs(marker_box["y"] - target_box["y"]) < 1
    assert abs(marker_box["height"] - target_box["height"]) < 1
    if screenshot:
        left = max(0, min(start["x"], end["x"]) - 105)
        top = max(0, y - 60)
        page.screenshot(path=screenshot, clip={
            "x": left, "y": top,
            "width": min(560, page.viewport_size["width"] - left),
            "height": min(126, page.viewport_size["height"] - top),
        })
    if cancel:
        page.keyboard.press("Escape")
    page.mouse.up()
    expect(page.locator(".reorder-preview")).to_have_count(0)


def check_browser(page, directory, screenshot):
    errors = []
    sockets = []
    held = []
    roster = {}
    discard_save = False
    delay_ack = False

    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
        body="window.marked = {setOptions() {}, parse: text => text};",
    ))

    def connect(client):
        upstream = client.connect_to_server()
        sockets.append((client, upstream))
        order_requests = set()

        def send(frame):
            event = json.loads(frame)
            if "agent_pill_order" in event.get("data", {}):
                order_requests.add(event["typography_request_id"])
                if discard_save:
                    return
            upstream.send(frame)

        def receive(frame):
            nonlocal roster
            event = json.loads(frame)
            if event["type"] == "agents":
                roster = event["data"]
            request_id = event.get("typography_request_id")
            if request_id in order_requests:
                order_requests.remove(request_id)
                if delay_ack:
                    held.append(frame)
                    return
            client.send(frame)

        client.on_message(send)
        upstream.on_message(receive)

    page.route_web_socket(re.compile(r"/ws[?]"), connect)
    ports = free_ports()
    names = ["alpha", "bravo", "charlie", "delta", "echo"]
    pill = lambda name: page.locator(f"#agent-status [data-agent='{name}']")
    settings_path = directory / "config" / "settings.json"

    with server(directory, ports) as url:
        agents = {name: register(url, name, name.capitalize()) for name in reversed(names)}
        page.goto(url)
        check_order(page, names)
        poll = lambda condition: page.wait_for_function(condition)

        page.locator("#mention-all-toggle").click()
        page.locator('#recipient-picker [data-agent="bravo"]').click()
        page.keyboard.press("Escape")
        expect(page.locator("#input")).to_have_value("@bravo ")
        expect(page.locator("#mention-all-toggle")).to_have_attribute("aria-pressed", "mixed")
        top_bravo = page.locator("#status-bravo")
        top_bravo.press("Enter")
        expect(page.locator('.pill-popover[data-agent="bravo"]')).to_be_visible()
        top_bravo.click()

        drag_before(page, "echo", "bravo", row="#agent-status", screenshot=screenshot)
        check_order(page, ["alpha", "echo", "bravo", "charlie", "delta"])
        expect(page.locator(".pill-popover")).to_have_count(0)
        top_echo = page.locator("#status-echo")
        top_echo.press("Alt+Shift+ArrowRight")
        top_echo.press("Alt+Shift+ArrowRight")
        top_echo.press("Alt+Shift+ArrowRight")
        check_order(page, names)
        expect(top_echo).to_be_focused()
        expect(page.locator("#agent-pill-order-status")).to_contain_text("position 5 of 5")
        poll("!pendingAppearanceSettings.has('agent_pill_order')")

        drag_before(page, "echo", "bravo", cancel=True)
        check_order(page, names)
        expect(page.locator("#mention-all-toggle")).to_have_attribute("aria-pressed", "mixed")

        delay_ack = True
        drag_before(page, "echo", "bravo")
        check_order(page, ["alpha", "echo", "bravo", "charlie", "delta"])
        expect(page.locator("#input")).to_have_value("@bravo ")
        expect(page.locator("#mention-all-toggle")).to_have_attribute("aria-pressed", "mixed")
        pill("echo").press("Alt+Shift+ArrowRight")
        check_order(page, ["alpha", "bravo", "echo", "charlie", "delta"])
        expect(pill("echo")).to_be_focused()
        expect(page.locator("#agent-pill-order-status")).to_contain_text("position 3 of 5")
        deadline = time.monotonic() + 5
        while len(held) < 2 and time.monotonic() < deadline:
            page.wait_for_timeout(30)
        assert len(held) == 2
        page.evaluate("""() => {
            ws.addEventListener('message', ({data}) => {
                const frame = JSON.parse(data);
                if (frame.typography_request_id) window.orderReply = frame.typography_request_id;
            });
        }""")
        first, last = held
        sockets[-1][0].send(first)
        page.wait_for_function("id => window.orderReply === id", arg=json.loads(first)["typography_request_id"])
        check_order(page, ["alpha", "bravo", "echo", "charlie", "delta"])
        sockets[-1][0].send(last)
        poll("!pendingAppearanceSettings.has('agent_pill_order')")
        delay_ack = False

        for agent in agents.values():
            heartbeat(url, agent)
        # A pending instance is visible in the top row only, and a missing identity stays saved.
        simulated = {name: cfg for name, cfg in roster.items() if name != "bravo"}
        simulated["pending"] = {"identity_id": "0" * 32, "label": "Pending", "state": "pending"}
        sockets[-1][0].send(json.dumps({"type": "agents", "data": simulated}))
        check_order(page, ["alpha", "echo", "charlie", "delta"], ["alpha", "echo", "charlie", "delta", "pending"])
        sockets[-1][0].send(json.dumps({"type": "agents", "data": roster}))
        check_order(page, ["alpha", "bravo", "echo", "charlie", "delta"])

        token = page.evaluate("window.__SESSION_TOKEN__")
        result = post(url, "/api/label/echo", {"label": "Zulu"}, {"X-Session-Token": token})
        assert result["new_name"] == "zulu"
        agents["zulu"] = agents.pop("echo")
        agents["new"] = register(url, "new", "A New Agent")
        check_order(page, ["alpha", "bravo", "zulu", "charlie", "delta", "new"])

        # Drop a local save before closing the socket to exercise retransmission.
        discard_save = True
        page.locator("#status-delta").press("Alt+Shift+ArrowLeft")
        order = ["alpha", "bravo", "zulu", "delta", "charlie", "new"]
        check_order(page, order)
        current_client, current_upstream = sockets[-1]
        current_client.close(code=1011)
        current_upstream.close(code=1011)
        discard_save = False
        poll("ws.readyState === WebSocket.OPEN && !pendingAppearanceSettings.has('agent_pill_order')")
        check_order(page, order)
        # A lost send would leave the old order on disk and after reload.
        assert json.loads(settings_path.read_text("utf-8"))["agent_pill_order"] == [
            agents[name]["identity_id"] for name in order
        ]
        page.reload()
        check_order(page, order)

        page.set_viewport_size({"width": 380, "height": 800})
        row = page.locator("#agent-status")
        assert row.evaluate("el => el.scrollWidth > el.clientWidth")
        row.hover()
        page.mouse.wheel(200, 0)
        poll("document.getElementById('agent-status').scrollLeft > 0")
        row.evaluate("el => { el.scrollLeft = 0; }")
        start = pill("alpha").bounding_box()
        bounds = row.bounding_box()
        page.mouse.move(start["x"] + start["width"] / 2, start["y"] + start["height"] / 2)
        page.mouse.down()
        page.mouse.move(bounds["x"] + bounds["width"] - 3, start["y"] + start["height"] / 2, steps=8)
        poll("""() => {
            const row = document.getElementById('agent-status');
            return row.scrollLeft + row.clientWidth >= row.scrollWidth - 1;
        }""")
        page.mouse.up()
        order = ["bravo", "zulu", "delta", "charlie", "new", "alpha"]
        check_order(page, order)
        page.locator("#status-alpha").press("Alt+Shift+ArrowLeft")
        order = ["bravo", "zulu", "delta", "charlie", "alpha", "new"]
        check_order(page, order)
        poll("!pendingAppearanceSettings.has('agent_pill_order')")
        assert json.loads(settings_path.read_text("utf-8"))["agent_pill_order"] == [
            agents[name]["identity_id"] for name in order
        ]
        page.goto("about:blank")

    # Restart the actual server. Reclaim by token, returning agents in reverse order.
    with server(directory, ports) as url:
        for name in reversed(order):
            if name != "bravo":
                heartbeat(url, agents[name], name)
        page.goto(url)
        check_order(page, [name for name in order if name != "bravo"])
        heartbeat(url, agents["bravo"])
        check_order(page, order)

    assert not errors, errors



def check_fresh_registrations(page, directory, screenshot):
    ports = free_ports()
    saved_order = ["charlie", "alpha", "delta", "bravo"]
    late = "alpha"
    settings_path = directory / "config" / "settings.json"
    registry_path = directory / "data" / "registry.json"
    journal_path = directory / "data" / "messages.jsonl"

    with server(directory, ports) as url:
        old = {name: register(url, name, name.capitalize())["identity_id"] for name in saved_order}
    # Reproduce an older settings file after those registration records have been retired.
    registry_path.unlink()
    legacy_order = [old[name] for name in saved_order]
    settings_path.write_text(json.dumps({"agent_pill_order": legacy_order}), "utf-8")

    with server(directory, ports) as url:
        fresh = {name: register(url, name, name.capitalize())["identity_id"]
                 for name in reversed(saved_order) if name != late}
        assert set(old.values()).isdisjoint(fresh.values())
        page.goto(url)
        check_order(page, [name for name in saved_order if name != late])
        focused = page.locator("#agent-status [data-agent='charlie']")
        focused.focus()
        fresh[late] = register(url, late, late.capitalize())["identity_id"]
        assert set(old.values()).isdisjoint(fresh.values())
        check_order(page, saved_order)
        expect(focused).to_be_focused()
        expect(page.locator("#agent-pill-order-status")).to_be_empty()
        assert json.loads(settings_path.read_text("utf-8"))["agent_pill_order"] == legacy_order
        if screenshot:
            page.screenshot(path=screenshot.with_stem(screenshot.stem + "-legacy-restored"))

        focused.press("Alt+Shift+ArrowRight")
        new_order = ["alpha", "charlie", "delta", "bravo"]
        check_order(page, new_order)
        page.wait_for_function("!pendingAppearanceSettings.has('agent_pill_order')")
        saved = json.loads(settings_path.read_text("utf-8"))
        assert saved["agent_pill_order"] == [fresh[name] for name in new_order]
        assert saved["agent_pill_order_names"] == {identity: name for name, identity in fresh.items()}
        page.goto("about:blank")

    # A later restart can rely on the saved hints even without the journal.
    registry_path.unlink()
    journal_path.unlink()
    with server(directory, ports) as url:
        replacement = {name: register(url, name, name.capitalize())["identity_id"]
                       for name in reversed(new_order) if name != "delta"}
        page.goto(url)
        check_order(page, [name for name in new_order if name != "delta"])
        if screenshot:
            page.screenshot(path=screenshot.with_stem(screenshot.stem + "-late-pane-absent"))
        replacement["delta"] = register(url, "delta", "Delta")["identity_id"]
        assert set(fresh.values()).isdisjoint(replacement.values())
        check_order(page, new_order)
        expect(page.locator("#agent-pill-order-status")).to_be_empty()
        if screenshot:
            page.screenshot(path=screenshot.with_stem(screenshot.stem + "-late-pane-restored"))
        drag_before(page, "bravo", "charlie")
        check_order(page, ["alpha", "bravo", "charlie", "delta"])


def check_mixed_generations(page, directory, screenshot):
    ports = free_ports()
    old_order = ["alpha", "bravo", "charlie"]
    saved_order = ["charlie", "alpha", "bravo"]
    late = "alpha"
    settings_path = directory / "config" / "settings.json"
    registry_path = directory / "data" / "registry.json"

    with server(directory, ports) as url:
        old = {name: register(url, name, name.capitalize()) for name in old_order}
    registry_path.unlink()

    with server(directory, ports) as url:
        current = {name: register(url, name, name.capitalize()) for name in old_order}
    assert all(old[name]["identity_id"] != current[name]["identity_id"] for name in old_order)
    saved_ids = [old[name]["identity_id"] for name in old_order]
    saved_ids.extend(current[name]["identity_id"] for name in saved_order)
    settings_path.write_text(json.dumps({"agent_pill_order": saved_ids}), "utf-8")

    with server(directory, ports) as url:
        for name in reversed(saved_order):
            if name != late:
                heartbeat(url, current[name])
        page.goto(url)
        check_order(page, [name for name in saved_order if name != late])
        heartbeat(url, current[late])
        check_order(page, saved_order)
        # A valid hint saved when the newer registration was absent can
        # coexist with the exact ID that has now returned.
        page.evaluate("data => applySettings(data)", {
            "agent_pill_order": saved_ids,
            "agent_pill_order_names": {old[name]["identity_id"]: name for name in old_order},
        })
        check_order(page, saved_order)
        if screenshot:
            page.screenshot(path=screenshot.with_stem(screenshot.stem + "-mixed-current"))
        page.goto("about:blank")

    # Both saved generations are gone. The newer journal event must still select
    # the position the user saved most recently for each returning pane.
    registry_path.unlink()
    with server(directory, ports) as url:
        newest = {name: register(url, name, name.capitalize())
                  for name in reversed(saved_order) if name != late}
        page.goto(url)
        check_order(page, [name for name in saved_order if name != late])
        newest[late] = register(url, late, late.capitalize())
        assert all(newest[name]["identity_id"] not in saved_ids for name in old_order)
        check_order(page, saved_order)
        expect(page.locator("#agent-pill-order-status")).to_be_empty()
        assert json.loads(settings_path.read_text("utf-8"))["agent_pill_order"] == saved_ids
        if screenshot:
            page.screenshot(path=screenshot.with_stem(screenshot.stem + "-mixed-replaced"))


def check_previous_release_save(page, directory, previous_release, screenshot):
    ports = free_ports()
    names = ["alpha", "bravo", "charlie"]
    latest_order = ["alpha", "charlie", "bravo"]
    settings_path = directory / "config" / "settings.json"

    with server(directory, ports) as url:
        first = {name: register(url, name, name.capitalize())["identity_id"] for name in names}
        page.goto(url)
        check_order(page, names)
        page.locator("#status-bravo").press("Alt+Shift+ArrowLeft")
        check_order(page, ["bravo", "alpha", "charlie"])
        page.wait_for_function("!pendingAppearanceSettings.has('agent_pill_order')")
        first_hints = json.loads(settings_path.read_text("utf-8"))["agent_pill_order_names"]
        assert first_hints == {identity: name for name, identity in first.items()}
        page.goto("about:blank")

    with server(directory, ports, root=previous_release) as url:
        second = {name: register(url, name, name.capitalize())["identity_id"] for name in names}
        assert set(first.values()).isdisjoint(second.values())
        page.goto(url)
        check_order(page, names)
        page.locator("#status-charlie").press("Alt+Shift+ArrowLeft")
        check_order(page, latest_order)
        page.wait_for_function("!pendingAppearanceSettings.has('agent_pill_order')")
        saved = json.loads(settings_path.read_text("utf-8"))
        assert saved["agent_pill_order_names"] == first_hints
        assert saved["agent_pill_order"] == [
            first["bravo"], first["alpha"], first["charlie"], *(second[name] for name in latest_order),
        ]
        before_restart = settings_path.read_bytes()
        page.goto("about:blank")

    with server(directory, ports) as url:
        third = {name: register(url, name, name.capitalize())["identity_id"]
                 for name in reversed(latest_order) if name != "alpha"}
        page.goto(url)
        check_order(page, ["charlie", "bravo"])
        third["alpha"] = register(url, "alpha", "Alpha")["identity_id"]
        assert set(third.values()).isdisjoint(set(saved["agent_pill_order"]))
        check_order(page, latest_order)
        expect(page.locator("#agent-pill-order-status")).to_be_empty()
        assert settings_path.read_bytes() == before_restart
        if screenshot:
            page.screenshot(path=screenshot.with_stem(screenshot.stem + "-previous-release"))

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--screenshot", type=Path)
    parser.add_argument("--previous-release", type=Path,
                        help="Source tree of the release without saved pane-name hints")
    args = parser.parse_args()
    if args.previous_release:
        args.previous_release = args.previous_release.resolve()
        if not (args.previous_release / "scripts/run.py").is_file():
            parser.error("--previous-release must contain run.py")
    with TemporaryDirectory(prefix="agent-pill-order-", dir=args.work_dir) as temporary, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True, executable_path=os.environ.get("AICHAT_TEST_BROWSER"),
        )
        page = browser.new_page(viewport={"width": 1400, "height": 900})
        check_browser(page, Path(temporary), args.screenshot)
        page.close()
        for scenario, check in (("fresh", check_fresh_registrations), ("mixed", check_mixed_generations)):
            directory = Path(temporary) / scenario
            directory.mkdir()
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
                body="window.marked = {setOptions() {}, parse: text => text};",
            ))
            check(page, directory, args.screenshot)
            page.close()
        if args.previous_release:
            directory = Path(temporary) / "previous-release"
            directory.mkdir()
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
                body="window.marked = {setOptions() {}, parse: text => text};",
            ))
            check_previous_release_save(page, directory, args.previous_release, args.screenshot)
            print("PASS: the previous release's newer save survives fresh registrations after upgrading")
        browser.close()
    print("PASS: shared pill order, drag and keyboard controls, token reconnect, legacy recovery, fresh restart, and mixed generations")


if __name__ == "__main__":
    main()
