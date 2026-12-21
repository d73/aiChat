import asyncio
from datetime import datetime, timezone
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from contextlib import closing
import unittest
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfoNotFoundError

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aichat.server import ai_usage_probes as probes
from aichat.server.ai_usage import PROVIDER_IDS, UsageCoordinator
from aichat.server.ai_usage_probes import parse_antigravity, parse_claude, parse_codex
from aichat.server.operator_auth import verify_operator
from aichat.server.security import SecurityMiddleware, is_local_client
from aichat.server.web_routes.ai_usage import build_router

_EPOCH = 1767225600


def _quota(used, reset=None):
    return {"usedPercent": used, "resetsAt": reset}


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.base)))

    def cached(self):
        with closing(sqlite3.connect(self.base / "aiChat" / "usage-models.sqlite3")) as db:
            return db.execute("SELECT provider, model FROM models ORDER BY rowid").fetchall()

    async def test_codex_uses_display_name_and_default_effort_without_returning_config(self):
        process = Mock()
        process.stdin.drain = AsyncMock()
        process.stdout = asyncio.StreamReader()
        results = [
            {}, {"rateLimits": {"primary": {"windowDurationMins": 10080, "usedPercent": 8}}},
            {"config": {"other": "private"}},
            {"data": [{"isDefault": True, "model": "first", "displayName": "Fixture", "defaultReasoningEffort": "medium"},
                      {"id": "second"}, {"model": "private", "hidden": True}]},
        ]
        for index, result in enumerate(results, 1):
            process.stdout.feed_data((json.dumps({"id": index, "result": result}) + "\n").encode())
        process.stdout.feed_eof()
        self.assertEqual(await probes._codex_read(process),
                         {"weekly": _quota(8), "model": "Fixture", "effort": "medium"})

        probes._remember_models("codex", ["second", "third", "-invalid", None])
        self.assertEqual(self.cached(), [("codex", "first"), ("codex", "second"), ("codex", "third")])

    async def test_optional_lookups_and_settings_fallback(self):
        usage = "Current session: 10% used"
        model = json.dumps({"result": "Current model: \x60Sonnet\x60 (effort: high)"})
        with (patch.object(probes, "_settings", return_value={"model": "alias"}),
              patch.object(probes, "_run", side_effect=[usage, model, usage, OSError()])):
            self.assertEqual(await probes.claude(), {"model": "Sonnet", "effort": "high", "fiveHour": _quota(10)})
            self.assertEqual(await probes.claude(), {"model": "alias", "fiveHour": _quota(10)})
        buckets = [{"window": "5h", "remaining_fraction": 0.75, "model_ids": ["gemini-new"]}]
        data = {"groups": [{"name": "Gemini Models", "buckets": buckets}]}
        output = json.dumps({"command": {"data": data}})
        with (patch.object(probes, "_settings", return_value={"model": "Gemini (Medium)"}),
              patch.object(probes, "_run", side_effect=[output, "Reasoning effort high"])):
            self.assertEqual(await probes.antigravity(), {"model": "Gemini", "effort": "high", "fiveHour": _quota(25)})
        self.assertEqual(self.cached(), [("claude", "Sonnet"), ("claude", "alias"),
                                         ("agy", "gemini-new"), ("agy", "Gemini (Medium)")])


class CoordinatorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = _EPOCH
        self.calls = []
        self.failures = set()
        self.readings = {
            "claude": {"fiveHour": _quota(25)},
            "codex": {"weekly": _quota(50)},
            "antigravity": {"weekly": _quota(40)},
        }
        self.wait = None
        self.started = asyncio.Event()

        def probe(provider):
            async def collect():
                self.calls.append(provider)
                self.started.set()
                if self.wait is not None:
                    await self.wait.wait()
                if provider in self.failures:
                    raise OSError("synthetic output must not escape")
                return self.readings[provider]
            return collect

        self.probes = {provider: probe(provider) for provider in PROVIDER_IDS}
        self.coordinator = UsageCoordinator(self.probes, lambda: self.clock)
        self.addAsyncCleanup(self.coordinator.close)

    async def test_shared_cache_cutoff_and_reporting(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from aichat.server.ai_usage_dlbd import UsageStore

        with TemporaryDirectory() as folder, patch("aichat.server.ai_usage_dlbd.subprocess.run") as run:
            root = Path(folder)
            run.return_value.returncode = 0
            run.return_value.stdout = b'{"ok":true}'
            for name, age in (("Codex", 299), ("Claude", 300), ("Gemini", 0)):
                record = {"AI": name, "time": self.clock - age, "CurrentModel": "demo",
                          "CurrentEffort": None, "5hUsed": None, "5hResets": None,
                          "WeeklyUsed": 12, "WeeklyResets": None}
                (root / f"{name}.json").write_text(json.dumps(record))
            self.readings["claude"]["model"] = "test"
            coordinator = UsageCoordinator(self.probes, lambda: self.clock, store=UsageStore(root))
            self.addAsyncCleanup(coordinator.close)
            self.assertEqual("refreshed", await coordinator.check())
            self.assertEqual(["claude"], self.calls)
            run.assert_called_once()
            self.assertEqual("set-ai-usage", run.call_args.args[0][1])
            payload, = json.loads(run.call_args.kwargs["input"])
            self.assertEqual(("Claude", 25, None), (payload["AI"], payload["5hUsed"], payload["WeeklyUsed"]))
            self.assertEqual("up_to_date", await coordinator.check())
            self.clock += 1
            self.failures.add("codex")
            self.assertEqual("partial", await coordinator.check())
            self.assertEqual(["claude", "codex"], self.calls)
            self.assertEqual("stale", (await coordinator.snapshot())["providers"]["codex"]["state"])
            run.assert_called_once()
            (root / "Gemini.json").write_text("{")
            (root / "Claude.json").unlink()
            self.assertEqual({"codex"}, set(UsageStore(root).read(self.clock)))

    async def test_initial_checks_are_coalesced_and_future_requests_reuse_the_local_cache(self):
        empty = await self.coordinator.snapshot()
        self.assertIsNone(empty["attemptedAt"])
        self.assertTrue(all(provider["state"] == "unknown" for provider in empty["providers"].values()))
        self.wait = asyncio.Event()
        left = asyncio.create_task(self.coordinator.check())
        right = asyncio.create_task(self.coordinator.check())
        await asyncio.wait_for(self.started.wait(), 1)
        self.assertIsNone((await self.coordinator.snapshot())["attemptedAt"])
        self.wait.set()
        self.assertEqual(["refreshed", "refreshed"], await asyncio.gather(left, right))
        self.assertCountEqual(PROVIDER_IDS, self.calls)
        view = (await self.coordinator.snapshot())["providers"]
        self.assertEqual((75, 50, 60), (100 - view["claude"]["fiveHour"]["usedPercent"],
                                       100 - view["codex"]["weekly"]["usedPercent"],
                                       100 - view["antigravity"]["weekly"]["usedPercent"]))
        self.clock += 299
        self.assertEqual("up_to_date", await self.coordinator.check())
        self.assertEqual(3, len(self.calls))
        self.clock += 1
        self.readings["codex"]["weekly"] = _quota(60)
        self.assertEqual("refreshed", await self.coordinator.check())
        self.assertEqual(6, len(self.calls))
        self.assertEqual(_quota(60), (await self.coordinator.snapshot())["providers"]["codex"]["weekly"])

    async def test_operator_refresh_bypasses_cache_and_sanitizes_labels(self):
        await self.coordinator.check()
        self.readings["claude"].update(model="Sonnet", effort="high")
        self.readings["codex"].update(model={"raw": "private"}, effort="bad\nlabel")
        self.assertEqual("refreshed", await self.coordinator.check(manual=True))
        self.assertEqual(6, len(self.calls))
        view = (await self.coordinator.snapshot())["providers"]
        self.assertEqual("Sonnet", view["claude"]["model"])
        self.assertEqual("high", view["claude"]["effort"])
        self.assertNotIn("model", view["codex"])
        self.assertNotIn("effort", view["codex"])

    async def test_earlier_reset_and_failure_backoff_retain_only_current_windows(self):
        self.readings["codex"]["fiveHour"] = _quota(55, _EPOCH + 10)
        self.assertEqual("refreshed", await self.coordinator.check())
        self.clock += 9
        self.assertEqual("up_to_date", await self.coordinator.check())
        self.clock += 1
        self.failures.add("codex")
        self.assertEqual("partial", await self.coordinator.check())
        provider = (await self.coordinator.snapshot())["providers"]["codex"]
        self.assertEqual("stale", provider["state"])
        self.assertEqual(_EPOCH, provider["observedAt"])
        self.assertEqual(_quota(50), provider["weekly"])
        self.assertIsNone(provider["fiveHour"])
        self.assertNotIn("noFiveHourLimit", provider)
        self.clock += 59
        self.assertEqual("backoff", await self.coordinator.check())
        self.assertEqual(4, len(self.calls))
        self.clock += 1
        self.failures.update(PROVIDER_IDS)
        self.assertEqual("partial", await self.coordinator.check())
        self.assertEqual(5, len(self.calls))
        self.assertEqual(self.clock, (await self.coordinator.snapshot())["attemptedAt"])
        self.assertEqual(_EPOCH, (await self.coordinator.snapshot())["providers"]["codex"]["observedAt"])

    async def test_codex_no_limit_distinguishes_absent_valid_and_expired_five_hour(self):
        await self.coordinator.check()
        view = (await self.coordinator.snapshot())["providers"]
        self.assertTrue(view["codex"]["noFiveHourLimit"])
        self.assertNotIn("noFiveHourLimit", view["antigravity"])
        self.clock += 300
        self.readings["codex"]["fiveHour"] = _quota(0, self.clock + 1)
        await self.coordinator.check()
        provider = (await self.coordinator.snapshot())["providers"]["codex"]
        self.assertEqual(_quota(0, self.clock + 1), provider["fiveHour"])
        self.assertNotIn("noFiveHourLimit", provider)
        self.clock += 1
        provider = (await self.coordinator.snapshot())["providers"]["codex"]
        self.assertIsNone(provider["fiveHour"])
        self.assertNotIn("noFiveHourLimit", provider)

    async def test_incomplete_codex_probe_does_not_infer_unlimited_five_hour(self):
        self.readings["codex"] = parse_codex({"rateLimits": {
            "primary": {"usedPercent": 90},
            "secondary": {"windowDurationMins": 10080, "usedPercent": 50, "resetsAt": None},
        }})
        self.assertEqual("partial", await self.coordinator.check())
        reading = (await self.coordinator.snapshot())["providers"]["codex"]
        self.assertIsNone(reading["fiveHour"])
        self.assertEqual(_quota(50), reading["weekly"])
        self.assertNotIn("noFiveHourLimit", reading)

    async def test_probe_repeating_an_expired_window_gets_backoff_after_one_reset_check(self):
        self.readings["codex"]["fiveHour"] = _quota(90, _EPOCH + 10)
        self.assertEqual("refreshed", await self.coordinator.check())
        self.clock += 10
        self.assertEqual("partial", await self.coordinator.check())
        self.assertEqual(4, len(self.calls))
        reading = (await self.coordinator.snapshot())["providers"]["codex"]
        self.assertIsNone(reading["fiveHour"])
        self.assertEqual(_quota(50), reading["weekly"])
        self.assertNotIn("noFiveHourLimit", reading)
        self.assertEqual("backoff", await self.coordinator.check())
        self.clock += 59
        self.assertEqual("backoff", await self.coordinator.check())
        self.assertEqual(4, len(self.calls))
        self.clock += 1
        self.readings["codex"]["fiveHour"] = _quota(35, self.clock + 300)
        self.assertEqual("refreshed", await self.coordinator.check())
        self.assertEqual(5, len(self.calls))

    async def test_partial_refresh_retains_the_other_window_with_its_original_observation(self):
        for failed, used in (("weekly", None), ("weekly", 120), ("fiveHour", None), ("fiveHour", 120)):
            with self.subTest(failed=failed, used=used):
                coordinator = UsageCoordinator(self.probes, lambda: self.clock)
                self.addAsyncCleanup(coordinator.close)
                self.clock = _EPOCH
                self.calls.clear()
                renewed = "fiveHour" if failed == "weekly" else "weekly"
                self.readings["codex"] = {renewed: _quota(25, _EPOCH + 10), failed: _quota(50, _EPOCH + 1000)}
                self.assertEqual("refreshed", await coordinator.check())
                self.clock += 10
                self.readings["codex"] = {renewed: _quota(35, _EPOCH + 310), failed: _quota(used)}
                self.assertEqual("partial", await coordinator.check())
                reading = (await coordinator.snapshot())["providers"]["codex"]
                self.assertEqual("stale", reading["state"])
                self.assertEqual(_EPOCH + 10, reading["observedAt"])
                self.assertEqual(_quota(35, _EPOCH + 310), reading[renewed])
                self.assertEqual(dict(_quota(50, _EPOCH + 1000), observedAt=_EPOCH), reading[failed])
                self.assertNotIn("noFiveHourLimit", reading)
                for offset in (11, 69):
                    self.clock = _EPOCH + offset
                    self.assertEqual("backoff", await coordinator.check())
                    self.assertEqual(reading, (await coordinator.snapshot())["providers"]["codex"])
                self.assertEqual(4, len(self.calls))
                self.clock = _EPOCH + 70
                self.readings["codex"][failed] = _quota(55, _EPOCH + 1000)
                self.assertEqual("refreshed", await coordinator.check())
                recovered = (await coordinator.snapshot())["providers"]["codex"]
                self.assertEqual("fresh", recovered["state"])
                self.assertEqual(_quota(55, _EPOCH + 1000), recovered[failed])
                self.assertEqual(5, len(self.calls))

    async def test_retained_weekly_window_expires_independently(self):
        self.readings["codex"] = {"fiveHour": _quota(25, _EPOCH + 10), "weekly": _quota(50, _EPOCH + 12)}
        await self.coordinator.check()
        self.clock += 10
        self.readings["codex"] = {"fiveHour": _quota(35, _EPOCH + 310), "weekly": _quota(None)}
        self.assertEqual("partial", await self.coordinator.check())
        self.assertEqual(dict(_quota(50, _EPOCH + 12), observedAt=_EPOCH),
                         (await self.coordinator.snapshot())["providers"]["codex"]["weekly"])
        self.clock += 2
        expired = (await self.coordinator.snapshot())["providers"]["codex"]
        self.assertIsNone(expired["weekly"])
        self.assertEqual(_quota(35, _EPOCH + 310), expired["fiveHour"])
        self.assertEqual("backoff", await self.coordinator.check())

    async def test_genuinely_absent_codex_short_window_drops_prior_short_reading(self):
        self.readings["codex"]["fiveHour"] = _quota(35, _EPOCH + 10)
        await self.coordinator.check()
        self.clock += 10
        self.readings["codex"] = {"weekly": _quota(50)}
        self.assertEqual("refreshed", await self.coordinator.check())
        updated = (await self.coordinator.snapshot())["providers"]["codex"]
        self.assertIsNone(updated["fiveHour"])
        self.assertTrue(updated["noFiveHourLimit"])

    async def test_malformed_provider_readings_remain_unavailable_and_never_escape(self):
        self.readings["codex"] = {"weekly": _quota(float("nan")), "raw": "sensitive fixture"}
        self.readings["claude"] = {"fiveHour": _quota(101)}
        self.readings["antigravity"] = {"weekly": _quota(40, -1)}
        self.assertEqual("unavailable", await self.coordinator.check())
        self.clock += 59
        self.assertEqual("backoff", await self.coordinator.check())
        self.assertEqual(3, len(self.calls))
        view = await self.coordinator.snapshot()
        self.assertTrue(all(provider["state"] == "error" for provider in view["providers"].values()))
        self.assertNotIn("sensitive fixture", json.dumps(view))
        self.clock += 1
        self.readings["codex"] = {"weekly": _quota(50)}
        self.assertEqual("partial", await self.coordinator.check())
        self.assertEqual(6, len(self.calls))

    async def test_new_coordinator_starts_empty_and_canceled_caller_does_not_cancel_shared_check(self):
        self.wait = asyncio.Event()
        first = asyncio.create_task(self.coordinator.check())
        await asyncio.wait_for(self.started.wait(), 1)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(self.coordinator.check())
        self.wait.set()
        self.assertEqual("refreshed", await second)
        self.assertEqual(3, len(self.calls))
        another = UsageCoordinator(self.probes, lambda: self.clock)
        self.addAsyncCleanup(another.close)
        self.assertIsNone((await another.snapshot())["attemptedAt"])
        self.assertEqual("unknown", (await another.snapshot())["providers"]["codex"]["state"])

    async def test_shutdown_cancels_inflight_checks(self):
        self.wait = asyncio.Event()
        task = asyncio.create_task(self.coordinator.check())
        await asyncio.wait_for(self.started.wait(), 1)
        await self.coordinator.close()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual("unavailable", await self.coordinator.check())


class ProbeParserTests(unittest.TestCase):
    def test_optional_reset_formats_do_not_drop_valid_quota(self):
        self.assertEqual({"fiveHour": _quota(11.5)}, parse_claude("Current session: 11.5% used (resets later)"))
        buckets = [{"window": "weekly", "remaining_fraction": 0.065, "reset_time": "1970-01-01T00:00:00Z"},
                   {"window": "weekly", "remaining_fraction": 0.8}]
        data = {"groups": [{"name": "Gemini Models", "buckets": buckets}]}
        self.assertEqual({"weekly": _quota(93.5)}, parse_antigravity(json.dumps({"command": {"data": data}})))

    def test_provider_parser_fixtures(self):
        now = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        try:
            parsed = parse_claude("Current session: 25% used · 2h elapsed · resets Dec 31, 7:00 pm (America/Los_Angeles)", now)
        except ZoneInfoNotFoundError:
            self.fail("IANA time zone data is missing")
        self.assertEqual({"fiveHour": _quota(25, _EPOCH + 3 * 3600)}, parsed)
        self.assertEqual({"weekly": _quota(50)}, parse_codex({"rateLimits": {
            "primary": {"windowDurationMins": 10080, "usedPercent": 50, "resetsAt": None},
            "secondary": None,
        }}))
        self.assertEqual({"weekly": _quota(40)}, parse_antigravity(json.dumps({
            "status": "SUCCESS", "command": {"data": {"groups": [
                {"name": "Other", "buckets": [{"window": "weekly", "remaining_fraction": 0.01}]},
                {"name": "Gemini Models", "buckets": [{"window": "weekly", "remaining_fraction": 0.6}]},
            ]}},
        })))


class MiddlewareTests(unittest.TestCase):
    def test_only_authenticated_callers_can_trigger_and_only_operator_can_read(self):
        from unittest.mock import AsyncMock

        coordinator = Mock()
        coordinator.check = AsyncMock(return_value="up_to_date")
        coordinator.snapshot = AsyncMock(return_value={"attemptedAt": None, "providers": {}})
        app = FastAPI()
        session = "fixture-browser-session"
        agents = {"registered": {"name": "fixture"}}
        app.add_middleware(SecurityMiddleware, port=8300, session_token=session, resolve_agent=agents.get,
                           ready_path="/api/ready", plugin_asset_prefix="/api/plugins/assets/")

        def operator(request):
            return verify_operator(request, {}, session, room_username="fixture", is_host_interface=is_local_client)

        def agent(request):
            bearer = request.headers.get("authorization", "")
            return agents.get(bearer.removeprefix("Bearer "))

        app.include_router(build_router(coordinator, operator, agent))
        browser = {"X-Session-Token": session}
        registered = {"Authorization": "Bearer registered"}
        client = TestClient(app, base_url="http://127.0.0.1:8300", client=("127.0.0.1", 10200))
        base = "/api/ai-usage"
        refresh = base + "/refresh"
        for method, url, headers in [
            ("GET", base, {}), ("GET", base, registered), ("GET", base, {**registered, **browser}),
            ("POST", refresh, {}), ("POST", refresh, {"Authorization": "Bearer revoked"}),
            ("POST", refresh, {**registered, "Origin": "http://outside.example"}),
            ("POST", refresh, {**browser, "Origin": "http://outside.example"}),
            ("GET", refresh, registered), ("POST", refresh + "/", registered),
            ("POST", refresh + "-other", registered),
        ]:
            with self.subTest(method=method, url=url, headers=headers):
                self.assertEqual(403, client.request(method, url, headers=headers).status_code)
        self.assertEqual(400, client.post(refresh, headers=browser, json={"force": True}).status_code)
        self.assertEqual(400, client.post(refresh, headers=registered, json={"manual": False}).status_code)
        self.assertEqual(400, client.post(refresh + "?path=option", headers=registered).status_code)
        coordinator.check.assert_not_awaited()
        coordinator.snapshot.assert_not_awaited()
        response = client.get(base, headers=browser)
        self.assertEqual((200, "no-store"), (response.status_code, response.headers["cache-control"]))
        coordinator.snapshot.assert_awaited_once()
        for headers in (browser, registered):
            response = client.post(refresh, headers=headers, json={})
            self.assertEqual({"status": "up_to_date"}, response.json())
            self.assertEqual("no-store", response.headers["cache-control"])
        self.assertEqual(2, coordinator.check.await_count)
        for headers, manual in ((browser, True), (registered, False)):
            response = client.post(refresh, headers={**headers, "X-Usage-Refresh": "manual"})
            self.assertEqual(200, response.status_code)
            coordinator.check.assert_awaited_with(manual=manual)
        del agents["registered"]
        self.assertEqual(403, client.post(refresh, headers=registered).status_code)
        self.assertEqual(4, coordinator.check.await_count)
