import io
import json
from pathlib import Path
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

from dchatroom.wrappers import wrapper_api


class TranscriptTests(unittest.TestCase):
    def test_preserves_history_and_online_order_and_omits_system_history(self):
        history = [
            {"sender": "alice", "text": "first"},
            {"sender": "system", "text": "ignore"},
            {"sender": "local-agent", "text": "second"},
            {"sender": "bob", "text": "third"},
            {"text": "legacy"},
        ]
        messages = wrapper_api._format_transcript(
            history, my_name="local-agent", online=["zed", "local-agent", "amy", "tess", "bob"],
            my_role="Worker", system_prompt="Custom prompt.",
        )
        self.assertEqual(messages, [
            {"role": "system", "content": (
                "Custom prompt. role: Worker Currently online: zed, amy, tess, bob. "
                "To mention another agent and trigger them to respond, use @name (e.g. @zed, @amy, @tess). "
                "Your name in this chat is local-agent. Do not prefix your messages with your own name."
            )},
            {"role": "user", "content": "alice: first"},
            {"role": "assistant", "content": "local-agent: second"},
            {"role": "user", "content": "bob: third"},
            {"role": "user", "content": ": legacy"},
        ])


class TransportTests(unittest.TestCase):
    def run_wrapper(self, history, reply="  api-agent: Pong.  ", *, retirement_statuses=(200,)):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        agent = {
            "type": "api", "base_url": "https://example.invalid/v1/", "model": "fixture-model",
            "label": "Fixture Label", "temperature": "0.4", "context_messages": 5,
        }
        config = {"server": {"port": 18400}, "agents": {"fixture": agent}}
        registration = {"name": "api-agent", "token": "fixture-token", "base": "fixture",
                        "slot": 1, "identity_id": "agent-identity"}
        calls = []
        statuses = iter([
            {"api-agent": {"available": True}, "peer": {"available": True}, "offline": {"available": False}},
            {"api-agent": {"role": "Worker"}},
        ])
        retirements = iter(retirement_statuses)
        responses = {
            "/api/messages?limit=5&channel=ops": history,
            "/v1/chat/completions": {"choices": [{"message": {"content": reply}}]},
            "/api/send": {},
            "/api/deregister/api-agent": {},
        }

        def urlopen(request, timeout):
            body = json.loads(request.data) if request.data else None
            calls.append((request.full_url, request.get_method(), timeout, body))
            if request.selector == "/api/deregister/api-agent":
                status = next(retirements)
                if status != 200:
                    raise urllib.error.HTTPError(request.full_url, status, "fixture", {}, io.BytesIO())
            response = next(statuses) if request.selector == "/api/status" else responses[request.selector]
            return io.BytesIO(json.dumps(response).encode())

        with (
            patch("dchatroom.wrappers.wrapper_api.ROOT", root),
            patch("dchatroom.wrappers.wrapper_api.sys.argv", ["wrapper_api.py", "fixture", "--label", "Run Label"]),
            patch("dchatroom.common.config_loader.load_config", return_value=config),
            patch("dchatroom.wrappers.wrapper._register_instance", return_value=registration) as register,
            patch("dchatroom.wrappers.wrapper_api.threading.Thread"),
            patch("dchatroom.wrappers.wrapper_api.take_trigger", return_value={"channel": "ops"}) as take_trigger,
            patch("dchatroom.wrappers.wrapper_api.urllib.request.urlopen", side_effect=urlopen),
            patch("dchatroom.wrappers.wrapper_api.time.sleep", side_effect=KeyboardInterrupt),
            patch("builtins.print"),
        ):
            wrapper_api.main()

        register.assert_called_once_with(18400, "fixture", "Run Label", None)
        take_trigger.assert_called_once_with(root / "data" / "api-agent_queue.jsonl", "agent-identity")
        return calls

    def test_trigger_sends_the_same_ordered_model_request_and_stripped_reply(self):
        calls = self.run_wrapper([
            {"sender": "operator", "text": "@api-agent Ping."},
            {"sender": "api-agent", "text": "Previous answer."},
        ])
        chat = "http://127.0.0.1:18400"
        self.assertEqual(calls, [
            (chat + "/api/messages?limit=5&channel=ops", "GET", 10, None),
            (chat + "/api/status", "GET", 5, None),
            (chat + "/api/status", "GET", 5, None),
            ("https://example.invalid/v1/chat/completions", "POST", 120, {
                "model": "fixture-model",
                "temperature": 0.4,
                "messages": [
                    {"role": "system", "content": (
                        "You are Fixture Label, a helpful AI assistant participating in a developer chat room. "
                        "Keep responses concise and relevant. You can see recent messages for context. role: Worker "
                        "Currently online: peer. To mention another agent and trigger them to respond, use @name "
                        "(e.g. @peer). Your name in this chat is api-agent. Do not prefix your messages with your own name."
                    )},
                    {"role": "user", "content": "operator: @api-agent Ping."},
                    {"role": "assistant", "content": "api-agent: Previous answer."},
                ],
            }),
            (chat + "/api/send", "POST", 10, {"text": "Pong.", "channel": "ops"}),
            (chat + "/api/deregister/api-agent", "POST", 2.5, None),
        ])

    def test_empty_history_skips_status_and_model_requests(self):
        self.assertEqual(self.run_wrapper([]), [
            ("http://127.0.0.1:18400/api/messages?limit=5&channel=ops", "GET", 10, None),
            ("http://127.0.0.1:18400/api/deregister/api-agent", "POST", 2.5, None),
        ])

    def test_api_shutdown_retries_503_at_the_existing_transport_boundary(self):
        calls = self.run_wrapper([], retirement_statuses=(503, 200))
        retirements = [call for call in calls if "/api/deregister/" in call[0]]
        self.assertEqual(retirements, [
            ("http://127.0.0.1:18400/api/deregister/api-agent", "POST", 2.5, None),
            ("http://127.0.0.1:18400/api/deregister/api-agent", "POST", 2.5, None),
        ])

    def test_blank_reply_is_not_sent(self):
        calls = self.run_wrapper([{"sender": "operator", "text": "Ping."}], reply="   ")
        self.assertEqual([url for url, *_ in calls[-2:]], [
            "https://example.invalid/v1/chat/completions",
            "http://127.0.0.1:18400/api/deregister/api-agent",
        ])
