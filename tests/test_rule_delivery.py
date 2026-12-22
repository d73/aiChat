import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from aichat.common.role_labels import configure_role_groups
from aichat.server import mcp_bridge
from aichat.server.registry import RuntimeRegistry
from aichat.server.rules import RuleStore
from aichat.server.web_routes.rules import add_routes

from aichat.server.agents import AgentTrigger
from aichat.common.config_loader import load_config
from aichat.wrappers import wrapper


class StopWatcher(BaseException):
    pass


class RuleDeliveryTests(unittest.TestCase):
    def test_authenticated_reads_and_next_prompt_follow_role_without_new_epoch(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        configure_role_groups({
            "leaders": ["Orchestrator", "Architect", "Reviewer", "Security Lead", "UX Lead"],
            "workers": ["Builder", "QA"],
        })
        self.addCleanup(configure_role_groups, None)
        self.enterContext(patch("aichat.server.rules.active_groups", return_value={"fixture": "Delivery"}))
        rules = RuleStore(str(Path(directory) / "rules.json"))
        for text, roles in (
            ("global rule", []), ("title rule", ["Reviewer"]), ("group rule", ["Leader", "Reviewer"]),
            ("group rule", ["Leaders"]), ("new audience rule", ["QA"]), ("profile rule", ["Delivery"]), ("orchestrator rule", ["Orchestrator"]),
        ):
            rules.propose(text, "operator", initial_status="active", roles=roles)
        registry = RuntimeRegistry(directory)
        registry.seed({"codex": {}})
        agent = registry.register("codex", requested_name="fixture")
        registration = registry, agent["identity_id"]
        headers = {"authorization": f"Bearer {agent['token']}"}
        context = Mock()
        context.request_context.request.headers = headers
        for key, value in dict(registry=registry, rules=rules).items():
            self.enterContext(patch.object(mcp_bridge, key, value))
        self.enterContext(patch.multiple(mcp_bridge.roles, _roles={}, _path=None))
        self.enterContext(patch.object(mcp_bridge.presence, "touch_presence"))
        mcp_bridge.roles.set("fixture", "Reviewer", registration=registration)

        web = FastAPI()
        web.state.rule_store = rules
        web.state.resolve_rule_agent = lambda request: registry.resolve_token(
            request.headers.get("authorization", "").removeprefix("Bearer "),
        )
        router = APIRouter()
        add_routes(router, missing_message=Mock(), broadcast=AsyncMock(), refresh_interval=lambda: 10,
                   operator_for=lambda request: request.headers.get("fixture-operator"))
        web.include_router(router)
        client = self.enterContext(TestClient(web))

        def active():
            response = client.get("/api/rules/active", headers=headers)
            self.assertEqual(response.status_code, 200)
            return response.json()

        initial = active()
        self.assertEqual(initial["rules"], ["global rule", "title rule", "group rule", "profile rule"])
        self.assertEqual(mcp_bridge.chat_rules("list", "another-name", ctx=context).count("group rule"), 1)
        self.assertNotIn("title rule", mcp_bridge.chat_rules("list", "fixture"))
        self.assertIn("orchestrator rule", client.get("/api/rules").text)

        queue = Path(directory) / "fixture_queue.jsonl"
        enqueue = AgentTrigger(None, directory)
        enqueue.trigger_sync("fixture", channel="ops")
        inject = Mock(return_value=True)

        def next_wake(seconds):
            if seconds != 1:
                return
            if inject.call_count == 1:
                mcp_bridge.roles.set("fixture", "QA", registration=registration)
                enqueue.trigger_sync("fixture", channel="ops")
            else:
                raise StopWatcher()

        with (
            patch.object(wrapper, "_fetch_role", side_effect=lambda _, name: mcp_bridge.roles.get(name)),
            patch.object(wrapper, "_fetch_active_rules", side_effect=lambda *_: active()),
            patch.object(wrapper, "_report_rule_sync"),
            patch.object(wrapper.time, "sleep", side_effect=next_wake),
            self.assertRaises(StopWatcher),
        ):
            wrapper._queue_watcher(lambda: ("fixture", queue), inject)
        first, second = [call.args[0] for call in inject.call_args_list]
        self.assertIn("title rule", first)
        self.assertIn("new audience rule", second)
        self.assertNotIn("title rule", second)
        updated = active()
        self.assertEqual(updated["epoch"], initial["epoch"])
        self.assertEqual(updated["rules"], ["global rule", "new audience rule", "profile rule"])
        self.assertIn("new audience rule", mcp_bridge.chat_rules("list", "fixture", ctx=context))
        self.assertNotIn("title rule", mcp_bridge.chat_rules("list", "fixture", ctx=context))

    def test_unconfirmed_delivery_keeps_rules_pending_until_success(self):
        for failure in (False, OSError("prompt delivery failed")):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                queue = Path(directory) / "worker_queue.jsonl"
                enqueue = AgentTrigger(None, directory)
                enqueue.trigger_sync("worker", channel="ops")
                inject = Mock(side_effect=[failure, True, True])
                remaining_wakes = iter(("ops", "ops"))

                def next_wake(seconds):
                    if seconds != 1:
                        return
                    channel = next(remaining_wakes, None)
                    if channel is None:
                        raise StopWatcher()
                    enqueue.trigger_sync("worker", channel=channel)

                with (
                    patch.object(wrapper, "_fetch_role", return_value=""),
                    patch.object(wrapper, "_fetch_active_rules", return_value={"epoch": 4, "rules": ["fixture rule"]}),
                    patch.object(wrapper, "_report_rule_sync") as report,
                    patch.object(wrapper.time, "sleep", side_effect=next_wake),
                    self.assertRaises(StopWatcher),
                ):
                    wrapper._queue_watcher(lambda: ("worker", queue), inject)

                prompts = [call.args[0] for call in inject.call_args_list]
                self.assertIn("fixture rule", prompts[0])
                self.assertIn("fixture rule", prompts[1])
                self.assertNotIn("fixture rule", prompts[2])
                report.assert_called_once_with(load_config()["server"]["port"], "worker", 4, "")

    @unittest.skipUnless(sys.platform == "win32", "Windows console injector")
    def test_windows_injector_surfaces_an_incomplete_enter_write(self):
        from aichat.wrappers import wrapper_windows

        def write_input(handle, records, count, written):
            if count > 1:
                written._obj.value = count
            return True

        with (
            patch.object(wrapper_windows, "_wait_for_input_drain"),
            patch.object(wrapper_windows.time, "sleep"),
            patch.object(wrapper_windows.kernel32, "GetStdHandle", return_value=1),
            patch.object(wrapper_windows.kernel32, "WriteConsoleInputW", side_effect=write_input),
            self.assertRaisesRegex(OSError, "Console Enter delivery incomplete"),
        ):
            wrapper_windows.inject("test prompt")
