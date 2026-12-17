"""Operator-only room mutations use verified WebSocket connection authority."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aichat.server import app, mcp_bridge
from aichat.server.registry import RuntimeRegistry
from aichat.server.store import MessageStore


class WebSocketAuthorityTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = MessageStore(folder / "messages.jsonl")
        self.registry = RuntimeRegistry(str(folder))
        self.registry.seed({"claude": {"label": "Claude"}})
        self.agent = self.registry.register("claude", requested_name="fixture-worker")
        self.settings = {
            "username": "Derek", "title": "Original",
            "channels": ["general", "system", "review"], "archived_channels": [],
        }
        self.save_settings = Mock()
        self.channel_transition = Mock()
        self.enterContext(patch.multiple(
            app, session_token="browser-fixture", config={}, room_settings=self.settings,
            ws_clients=set(), store=self.store, registry=self.registry, agents=None,
            _initialize_websocket=AsyncMock(), _save_settings=self.save_settings,
            _record_channel_transition=self.channel_transition,
            _rename_channel_references=Mock(), _migrate_agent_last_channel=Mock(),
        ))
        self.enterContext(patch.multiple(
            mcp_bridge, migrate_identity=Mock(), migrate_cursors_rename=Mock(), migrate_cursors_delete=Mock(),
        ))
        api = FastAPI()
        api.include_router(app.identity_router)
        api.add_api_websocket_route("/ws", app.websocket_endpoint)
        self.client = self.enterContext(TestClient(api, client=("127.0.0.1", 50000)))

    def connect(self, headers=None):
        return self.client.websocket_connect(
            "ws://127.0.0.1:8338/ws?token=browser-fixture", headers=headers or {},
        )

    def assert_action_error(self, socket, action, error):
        self.assertEqual(socket.receive_json(), {"type": "error", "action": action, "error": error})

    def test_registered_and_unverified_connections_cannot_mutate_room(self):
        kept = self.store.add("Derek", "Keep this")["id"]
        todo = self.store.add("Derek", "Existing todo")["id"]
        self.store.add_todo(todo)
        initial = copy.deepcopy(self.settings)
        events = (
            {"type": "delete", "ids": [kept]},
            {"type": "todo_add", "id": kept},
            {"type": "todo_toggle", "id": todo},
            {"type": "todo_remove", "id": todo},
            {"type": "rename_agent", "name": self.agent["name"], "label": "Worker Two"},
            {"type": "channel_create", "name": "another"},
            {"type": "channel_rename", "old_name": "review", "new_name": "renamed"},
            {"type": "channel_delete", "name": "review"},
            {"type": "channel_archive", "name": "review"},
            {"type": "channel_hide", "name": "review"},
            {"type": "channel_reorder", "order": ["general", "system", "review"]},
            {"type": "update_settings", "data": {"title": "Changed", "ui_prefs": {"mention_alerts": "off"}}},
        )
        for headers in (
            {"Authorization": f"Bearer {self.agent['token']}"},
            {"X-Agent-Token": "unregistered-fixture"},
        ):
            with self.connect(headers) as socket:
                for event in events:
                    with self.subTest(action=event["type"], credential=next(iter(headers))):
                        socket.send_json(event)
                        self.assert_action_error(socket, event["type"], "Operator authorization required.")

        self.assertIsNotNone(self.store.get_by_id(kept))
        self.assertEqual(self.store.get_todos(), {todo: "todo"})
        self.assertEqual(self.settings, initial)
        self.assertEqual(self.registry.resolve_token(self.agent["token"])["name"], self.agent["name"])
        self.save_settings.assert_not_called()
        self.channel_transition.assert_not_called()

    def test_registered_and_unverified_connections_cannot_name_agents_or_change_colors(self):
        name = self.agent["name"]
        self.registry._instances[name].state = "pending"
        initial_settings = copy.deepcopy(self.settings)
        broadcast = self.enterContext(patch.object(app, "_broadcast", wraps=app._broadcast))
        color = {"type": "agent_color_changes", "request_id": 1, "changes": {name: "#336699"}}

        for headers in (
            {"Authorization": f"Bearer {self.agent['token']}"},
            {"X-Agent-Token": "unregistered-fixture"},
        ):
            with self.subTest(credential=next(iter(headers))), self.connect(headers) as socket:
                actions = (
                    color,
                    {"type": "name_pending", "name": name, "label": "Operator Label"},
                    {"type": "name_pending", "name": name, "label": ""},
                    color,  # A later reply detects a missing response to accepting the default.
                )
                for action in actions:
                    socket.send_json(action)
                for action in actions:
                    self.assert_action_error(socket, action["type"], "Operator authorization required.")

        agent = self.registry.resolve_token(self.agent["token"])
        self.assertEqual((agent["name"], agent["label"]), (name, self.agent["label"]))
        self.assertTrue(self.registry.is_pending(name))
        self.assertEqual(self.settings, initial_settings)
        self.save_settings.assert_not_called()
        broadcast.assert_not_awaited()

    def test_verified_operator_can_name_pending_agents_and_accept_the_default(self):
        name = self.agent["name"]
        default = self.registry.register("claude", requested_name="default-worker")
        for agent_name in (name, default["name"]):
            self.registry._instances[agent_name].state = "pending"

        with self.connect() as socket:
            socket.send_json({"type": "name_pending", "name": name, "label": "Operator Label"})
            renamed = socket.receive_json()
            self.assertEqual(renamed["type"], "agent_renamed")
            self.assertEqual(renamed["old_name"], name)
            self.assertEqual(renamed["new_name"], "operator-label")
            agent = self.registry.resolve_token(self.agent["token"])
            self.assertEqual((agent["name"], agent["label"]), ("operator-label", "Operator Label"))
            self.assertFalse(self.registry.is_pending(agent["name"]))

            socket.send_json({"type": "name_pending", "name": default["name"], "label": ""})
            # The default-name path sends no acknowledgement. Synchronize with a later reply.
            socket.send_json({"type": "channel_hide", "name": "system"})
            self.assertEqual(socket.receive_json()["type"], "channel_error")
            self.assertFalse(self.registry.is_pending(default["name"]))
            confirmed = self.registry.resolve_token(default["token"])
            self.assertEqual((confirmed["name"], confirmed["label"]), (default["name"], default["label"]))

    def test_verified_operator_can_seed_set_and_clear_agent_colors(self):
        with self.connect() as socket:
            for request_id, changes, seed, expected in (
                (4, {}, {"claude": "#112233"}, {"claude": "#112233"}),
                (9, {"fixture-worker": "#336699"}, {"claude": "#ffffff"},
                 {"claude": "#112233", "fixture-worker": "#336699"}),
                (12, {"fixture-worker": None}, None, {"claude": "#112233"}),
            ):
                socket.send_json({
                    "type": "agent_color_changes", "request_id": request_id, "changes": changes, "seed": seed,
                })
                self.assertEqual(socket.receive_json(), {
                    "type": "agent_colors_saved", "request_id": request_id, "data": expected,
                    "revision": self.save_settings.call_count,
                })
                settings = socket.receive_json()
                self.assertEqual(settings["type"], "settings")
                self.assertEqual(settings["data"]["agent_colors"], expected)
        self.assertEqual(self.settings["agent_colors"], {"claude": "#112233"})
        self.assertEqual(self.settings["agent_colors_revision"], 3)
        self.assertEqual(self.save_settings.call_count, 3)

    def test_verified_operator_can_update_messages_todos_and_settings(self):
        msg_id = self.store.add("Derek", "Message")["id"]
        with self.connect() as socket:
            for action, status in (
                ("todo_add", "todo"), ("todo_toggle", "done"), ("todo_toggle", "todo"), ("todo_remove", None),
            ):
                socket.send_json({"type": action, "id": str(msg_id)})
                response = socket.receive_json()
                self.assertEqual((response["type"], response["data"]), (
                    "todo_update", {"id": msg_id, "status": status},
                ))
                self.assertEqual(self.store.get_todo_status(msg_id), status)

            socket.send_json({"type": "delete", "ids": [msg_id]})
            self.assertEqual(socket.receive_json(), {"type": "delete", "ids": [msg_id]})
            self.assertIsNone(self.store.get_by_id(msg_id))

            socket.send_json({"type": "update_settings", "data": {"title": "Changed"}})
            self.assertEqual(socket.receive_json()["data"]["title"], "Changed")
            self.save_settings.assert_called_once()

    def test_http_rename_checks_operator_before_changing_identity(self):
        url = "/api/label/" + self.agent["name"]
        token = {"X-Session-Token": "browser-fixture"}
        for headers in ({}, {**token, "Authorization": "Bearer fixture"},
                        {**token, "X-Forwarded-For": "127.0.0.1"}):
            response = self.client.post(url, headers=headers, json={"label": "Worker Two"})
            self.assertEqual(response.status_code, 403)
        self.assertEqual(self.registry.resolve_token(self.agent["token"])["name"], self.agent["name"])
        mcp_bridge.migrate_identity.assert_not_called()

    def test_http_rename_rejects_malformed_labels(self):
        for body in ([], {"label": 42}, {"label": None}, {"label": "  "}):
            response = self.client.post("/api/label/" + self.agent["name"], json=body,
                                        headers={"X-Session-Token": "browser-fixture"})
            self.assertEqual(response.status_code, 400)
        mcp_bridge.migrate_identity.assert_not_called()

    def test_http_rename_migrates_and_notifies_once_like_socket(self):
        old = self.agent["name"]
        with patch.object(app, "_broadcast", new_callable=AsyncMock) as broadcast, \
                patch.object(self.store, "rename_sender", wraps=self.store.rename_sender) as history:
            response = self.client.post("/api/label/" + old, json={"label": " Worker Two "},
                                        headers={"X-Session-Token": "browser-fixture"})
            self.assertEqual(response.json(), {"ok": True, "new_name": "worker-two"})
            history.assert_called_once_with(old, "worker-two", self.agent["identity_id"])
            mcp_bridge.migrate_identity.assert_called_once_with(old, "worker-two")
            app._migrate_agent_last_channel.assert_called_once_with(old, "worker-two")
            broadcast.assert_awaited_once()
            self.assertEqual(json.loads(broadcast.await_args.args[0]), {
                "type": "agent_renamed", "old_name": old, "new_name": "worker-two",
            })

    def test_http_reserved_id_only_updates_label(self):
        old = self.agent["name"]
        with patch.object(app, "_broadcast", new_callable=AsyncMock) as broadcast:
            response = self.client.post("/api/label/" + old, json={"label": "System"},
                                        headers={"X-Session-Token": "browser-fixture"})
            self.assertEqual(response.status_code, 200)
            self.assertIn("warning", response.json())
            current = self.registry.resolve_token(self.agent["token"])
            self.assertEqual((current["name"], current["label"]), (old, "System"))
            broadcast.assert_not_awaited()
            mcp_bridge.migrate_identity.assert_not_called()

    def test_verified_operator_can_rename_agent_and_manage_channels(self):
        with self.connect() as socket:
            socket.send_json({"type": "rename_agent", "name": self.agent["name"], "label": "Worker Two"})
            renamed = socket.receive_json()
            self.assertEqual(renamed["type"], "agent_renamed")
            self.assertEqual(self.registry.resolve_token(self.agent["token"])["name"], renamed["new_name"])

            changes = (
                ({"type": "channel_create", "name": "new"}, "settings", ["general", "system", "review", "new"], []),
                ({"type": "channel_rename", "old_name": "new", "new_name": "renamed"},
                 "channel_renamed", ["general", "system", "review", "renamed"], []),
                ({"type": "channel_archive", "name": "renamed"},
                 "settings", ["general", "system", "review", "renamed"], ["renamed"]),
                ({"type": "channel_delete", "name": "renamed"}, "settings", ["general", "system", "review"], []),
            )
            for request, kind, channels, archived in changes:
                socket.send_json(request)
                response = socket.receive_json()
                self.assertEqual(response["type"], kind)
                self.assertEqual(response["data"]["channels"], channels)
                self.assertEqual(response["data"]["archived_channels"], archived)
            self.channel_transition.assert_called_once_with("renamed", "archived", "operator")

            before = copy.deepcopy(self.settings)
            writes_before = self.save_settings.call_count
            socket.send_json({"type": "channel_hide", "name": "review"})
            socket.send_json({"type": "channel_reorder", "order": ["general", "system", "review"]})
            for request in (
                {"type": "channel_hide", "name": "system"},
                {"type": "channel_reorder", "order": ["system", "general", "review"]},
            ):
                socket.send_json(request)
                self.assertEqual(socket.receive_json()["type"], "channel_error")
            self.assertEqual(self.settings, before)
            self.assertEqual(self.save_settings.call_count, writes_before)

    def test_bad_ids_return_errors_without_partial_delete_or_disconnect(self):
        kept = self.store.add("Derek", "Keep this")["id"]
        with self.connect() as socket:
            for invalid in (None, True, 1.5, -1, 2**63, {}, [], "bad"):
                for action in ("delete", "todo_add", "todo_toggle", "todo_remove"):
                    with self.subTest(action=action, invalid=invalid):
                        payload = {"ids": [kept, invalid]} if action == "delete" else {"id": invalid}
                        socket.send_json({"type": action, **payload})
                        self.assert_action_error(socket, action, "Invalid message ID.")
            for ids in (None, kept, str(kept), {"id": kept}):
                socket.send_json({"type": "delete", "ids": ids})
                self.assert_action_error(socket, "delete", "Expected a list of message IDs.")
            socket.send_json({"type": "rename_agent", "name": {}, "label": "Worker"})
            self.assert_action_error(socket, "rename_agent", "Expected an agent name and label.")

            self.assertIsNotNone(self.store.get_by_id(kept))
            self.assertEqual(self.store.get_todos(), {})
            socket.send_json({"type": "delete", "ids": [str(kept)]})
            self.assertEqual(socket.receive_json(), {"type": "delete", "ids": [kept]})
