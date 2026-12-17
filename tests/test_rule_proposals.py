"""Rules beyond the old caps persist, and proposal cards reflect actual results."""
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aichat.server import app
from aichat.server import mcp_bridge
from aichat.server.registry import RuntimeRegistry
from aichat.server.rules import RuleStore
from aichat.server.store import MessageStore
from aichat.server.web_routes import sessions


def proposal(stores):
    rules, messages = stores
    rule = rules.propose('Example rule', 'claude')
    return rule, messages.add('claude', 'Rule proposal', msg_type='rule_proposal',
        metadata={'rule_id': rule['id'], 'text': rule['text'], 'status': 'pending'})


class RuleProposalTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp_path = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        rules = RuleStore(str(self.tmp_path / 'rules.json'))
        messages = MessageStore(str(self.tmp_path / 'messages.jsonl'))
        self.stack.enter_context(patch.object(app, 'rules', rules))
        self.stack.enter_context(patch.object(app, 'store', messages))
        self.stack.enter_context(patch.object(app, 'ws_clients', set()))
        self.stores = rules, messages

    def proposal_client(self):
        api = FastAPI()
        api.state.rule_store, api.state.rule_message_store = self.stores
        self.broadcast_proposal_edit = AsyncMock()
        api.include_router(sessions.build_router(
            app.session_handlers, missing_message=app._missing_message,
            broadcast=self.broadcast_proposal_edit, refresh_interval=lambda: 10,
        ))
        return self.stack.enter_context(TestClient(api))

    def resolve(self, message, action):
        return self.proposal_client().post(
            f"/api/messages/{message['id']}/resolve_rule_proposal", json={"action": action},
        )

    def test_more_than_fifty_rules_activate_and_survive_reload(self):
        rules, messages = self.stores
        for i in range(55):
            rule = rules.propose(f'Rule {i}', 'Ben')
            assert rules.make_draft(rule['id'])['status'] == 'draft'
            assert rules.activate(rule['id'])['status'] == 'active'
        restored = RuleStore(str(self.tmp_path / 'rules.json'))
        assert len(restored.list_all()) == 55
        assert restored.active_list() == rules.active_list()
        assert restored.epoch == 55

    def test_proposal_activates_with_ten_already_active(self):
        rules, messages = self.stores
        for i in range(10):
            rules.activate(rules.propose(f'Rule {i}', 'Ben')['id'])
        rule, message = proposal(self.stores)
        result = self.resolve(message, 'activate')
        self.assertEqual(200, result.status_code)
        updated = result.json()
        assert updated['metadata']['status'] == 'activated'
        self.broadcast_proposal_edit.assert_awaited_once()
        self.assertEqual({"type": "edit", "message": updated},
                         json.loads(self.broadcast_proposal_edit.await_args.args[0]))
        assert rules.get(rule['id'])['status'] == 'active'
        assert len(rules.active_list()['rules']) == 11

    def test_missing_rule_cannot_be_marked_successful(self):
        rules, messages = self.stores
        for action in ('activate', 'draft'):
            with self.subTest(action=action):
                rule, message = proposal(self.stores)
                rules.delete(rule['id'])
                result = self.resolve(message, action)
                assert result.status_code == 409
                self.broadcast_proposal_edit.assert_not_awaited()
                assert messages.get_by_id(message['id'])['metadata']['status'] == 'pending'

    def test_obsolete_proposal_can_still_be_dismissed(self):
        rules, messages = self.stores
        for action in ('dismiss', 'demote'):
            with self.subTest(action=action):
                rule, message = proposal(self.stores)
                rules.delete(rule['id'])
                if action == 'dismiss':
                    assert self.resolve(message, action).json()['metadata']['status'] == 'dismissed'
                else:
                    result = self.proposal_client().post(f"/api/messages/{message['id']}/demote_rule_proposal").json()
                    assert result['type'] == 'chat'
                    assert result['metadata'] == {}

    def test_agent_proposal_can_be_drafted_then_activated(self):
        rules, messages = self.stores
        rule, message = proposal(self.stores)
        assert self.resolve(message, 'draft').json()['metadata']['status'] == 'drafted'
        assert rules.get(rule['id'])['status'] == 'draft'
        assert rules.activate(rule['id'])['status'] == 'active'

    def browser_client(self, host="127.0.0.1"):
        api = FastAPI()
        api.add_api_websocket_route("/ws", app.websocket_endpoint)
        self.stack.enter_context(patch.multiple(
            app, session_token="browser-fixture", config={},
            room_settings={"username": "Derek", "channels": ["general", "review"]},
            registry=None,
            _initialize_websocket=AsyncMock(),
        ))
        return self.stack.enter_context(TestClient(api, base_url="http://127.0.0.1:8338", client=(host, 50000)))

    def test_browser_creates_each_rule_once_in_its_final_state(self):
        rules, messages = self.stores
        on_change = Mock()
        rules.on_change(on_change)
        with self.browser_client().websocket_connect("ws://127.0.0.1:8338/ws?token=browser-fixture") as socket:
            for payload in (
                {"type": "rule_propose", "text": "  Immediate  ", "initial_status": "active",
                 "author": "claimed-author"},
                {"type": "rule_propose", "text": "Explicit draft", "initial_status": "draft"},
                {"type": "rule_propose", "text": "Default draft"},
                {"type": "decision_propose", "decision": "Legacy draft", "owner": "claimed-owner"},
            ):
                socket.send_json(payload)
            for invalid_status in (None, "pending", "", {}, []):
                socket.send_json({"type": "rule_propose", "text": "Invalid",
                                  "initial_status": invalid_status})
                self.assertEqual("rule_error", socket.receive_json()["type"])

        saved = RuleStore(str(self.tmp_path / "rules.json"))
        expected = [("Immediate", "active"), ("Explicit draft", "draft"),
                    ("Default draft", "draft"), ("Legacy draft", "draft")]
        self.assertEqual(expected, [(rule["text"], rule["status"]) for rule in saved.list_all()])
        self.assertEqual(["Derek"] * len(expected), [rule["author"] for rule in saved.list_all()])
        self.assertEqual({"epoch": 1, "rules": ["Immediate"]}, saved.active_list())
        self.assertEqual(saved.active_list(), rules.active_list())
        self.assertEqual(
            [("propose", text, status) for text, status in expected],
            [(action, rule["text"], rule["status"]) for (action, rule), _ in on_change.call_args_list],
        )
        self.assertEqual([], messages.get_recent(10, channel="general"))

    def test_registered_connection_uses_agent_identity_and_cannot_manage_rules(self):
        rules, messages = self.stores
        client = self.browser_client()
        registry = RuntimeRegistry(str(self.tmp_path))
        registry.seed({"claude": {"label": "Claude"}})
        agent = registry.register("claude", requested_name="fixture-worker")
        self.stack.enter_context(patch.object(app, "registry", registry))
        self.stack.enter_context(patch.object(app.message_dispatcher, "handle_browser_command", AsyncMock()))
        with client.websocket_connect(
            "ws://127.0.0.1:8338/ws?token=browser-fixture",
            headers={"Authorization": f"Bearer {agent['token']}"},
        ) as socket:
            socket.send_json({"type": "message", "text": "An agent message", "sender": "Derek"})
            socket.send_json({"type": "decision_propose", "decision": "Consider this", "owner": "Derek",
                              "channel": "review"})
            socket.send_json({"type": "rule_propose", "text": "Active request", "author": "Derek",
                              "initial_status": "active"})
            self.assertEqual("rule_error", socket.receive_json()["type"])
            rule, = rules.list_all()
            for kind in ("decision_approve", "rule_activate", "rule_edit", "rule_delete", "rule_remind"):
                socket.send_json({"type": kind, "id": rule["id"], "author": "Derek", "text": "Edited"})
                self.assertEqual("rule_error", socket.receive_json()["type"])

        self.assertEqual([rule], rules.list_all())
        self.assertEqual(("fixture-worker", "pending"), (rule["author"], rule["status"]))
        card, = messages.get_recent(10, channel="review")
        self.assertEqual("rule_proposal", card["type"])
        self.assertEqual({"rule_id": rule["id"], "text": "Consider this", "status": "pending"},
                         card["metadata"])
        message, = messages.get_recent(10, channel="general")
        for row in (message, card):
            self.assertEqual(("fixture-worker", "agent", agent["identity_id"], "claude"),
                             (row["sender"], row["sender_kind"], row["sender_identity"], row["sender_base"]))
        self.assertEqual(0, rules.epoch)
        app.message_dispatcher.handle_browser_command.assert_not_awaited()

    def test_connection_without_operator_or_registered_agent_cannot_write(self):
        rules, messages = self.stores
        client = self.browser_client()
        self.stack.enter_context(patch.object(app.message_dispatcher, "handle_browser_command", AsyncMock()))
        with client.websocket_connect(
            "ws://127.0.0.1:8338/ws?token=browser-fixture",
            headers={"X-Agent-Token": "unregistered-fixture"},
        ) as socket:
            socket.send_json({"type": "message", "text": "Unattributed message", "sender": "Derek"})
            self.assertEqual("message_error", socket.receive_json()["type"])
            socket.send_json({"type": "rule_propose", "text": "Unattributed rule", "author": "Derek"})
            self.assertEqual("rule_error", socket.receive_json()["type"])
        self.assertEqual([], rules.list_all())
        self.assertEqual([], messages.get_recent(10, channel="general"))
        app.message_dispatcher.handle_browser_command.assert_not_awaited()

    def test_operator_message_uses_room_username(self):
        _, messages = self.stores
        self.stack.enter_context(patch.object(
            app.message_dispatcher, "handle_browser_command", AsyncMock(return_value=False),
        ))
        self.stack.enter_context(patch.object(app, "_record_operator_activity", AsyncMock()))
        with self.browser_client().websocket_connect("ws://127.0.0.1:8338/ws?token=browser-fixture") as socket:
            socket.send_json({"type": "message", "text": "Browser message", "sender": "fixture-worker"})
            socket.send_json({"type": "rule_propose", "text": "Invalid", "initial_status": "invalid"})
            self.assertEqual("rule_error", socket.receive_json()["type"])
        message, = messages.get_recent(10, channel="general")
        self.assertEqual(("Derek", "human"), (message["sender"], message["sender_kind"]))
        app._record_operator_activity.assert_awaited_once()

    def test_failed_rule_changes_preserve_memory_and_epoch(self):
        rules, _ = self.stores
        rule = rules.propose("Original", "user", initial_status="active")
        before = rules.get(rule["id"]), rules.epoch
        with patch.object(rules, "_write_snapshot", side_effect=OSError):
            for change in (rules.activate, rules.deactivate, rules.make_draft, rules.delete):
                with self.assertRaises(OSError):
                    change(rule["id"])
                self.assertEqual(before, (rules.get(rule["id"]), rules.epoch))

    def test_malformed_rule_fields_never_apply_partial_changes(self):
        rules, _ = self.stores
        original = rules.propose("Original", "Derek", "Keep")
        path = self.tmp_path / "rules.json"
        before = path.read_bytes()
        with self.browser_client().websocket_connect("ws://127.0.0.1:8338/ws?token=browser-fixture") as socket:
            for kind in ("rule_edit", "decision_edit", "rule_propose", "decision_propose"):
                for bad in ({"text": []}, {"text": False}, {"text": None}, {"decision": {}}, {"reason": 0}):
                    socket.send_json({"type": kind, "id": original["id"], "text": "Changed",
                                      "decision": "Fallback", "reason": "New", **bad})
                    self.assertEqual(socket.receive_json()["type"], "rule_error")
                    self.assertEqual(path.read_bytes(), before)
                    self.assertEqual(rules.get(original["id"]), original)
            socket.send_json({"type": "rule_edit", "id": original["id"], "reason": "Valid"})
            socket.send_json({"type": "rule_delete", "id": False})
            self.assertEqual(socket.receive_json()["type"], "rule_error")
            self.assertEqual(rules.get(original["id"])["reason"], "Valid")

    def test_invalid_rule_ids_do_not_mutate_or_disconnect(self):
        rules = Mock()
        self.stack.enter_context(patch.object(app, "rules", rules))
        with self.browser_client().websocket_connect("ws://127.0.0.1:8338/ws?token=browser-fixture") as socket:
            for value in (True, 1.5, [], {}, None, "bad", 0):
                socket.send_json({"type": "rule_delete", "id": value})
                self.assertEqual("rule_error", socket.receive_json()["type"])
            rules.delete.assert_not_called()
            socket.send_json({"type": "decision_delete", "id": "2"})
            socket.send_json({"type": "rule_edit", "id": False})
            self.assertEqual("rule_error", socket.receive_json()["type"])
            rules.delete.assert_called_once_with(2)

    def test_browser_rule_roles_persist_and_follow_status_changes(self):
        rules_path = self.tmp_path / "rules.json"
        rules_path.write_text(json.dumps([
            {"id": 1, "decision": "Legacy rule", "status": "approved"},
        ]), encoding="utf-8")
        rules = RuleStore(str(rules_path))
        self.stack.enter_context(patch.object(app, "rules", rules))
        on_change = Mock()
        rules.on_change(on_change)

        with self.browser_client().websocket_connect("ws://127.0.0.1:8338/ws?token=browser-fixture") as socket:
            for event in (
                {"type": "rule_propose", "text": "Tagged rule",
                 "roles": [" Leader ", "leader", "Reviewer"]},
                {"type": "rule_activate", "id": 2},
                {"type": "rule_edit", "id": 2, "text": "Edited"},
                {"type": "rule_deactivate", "id": 2},
                {"type": "rule_make_draft", "id": 2},
            ):
                socket.send_json(event)
            for invalid in (
                None, "Leader", [1], [" "], [" all "], ["L" * 21],
                ["Lead\ner"], ["Leader\n"], [f"Role {n}" for n in range(21)],
            ):
                for event in ({"type": "rule_propose", "text": "Invalid"},
                              {"type": "rule_edit", "id": 2, "text": "Invalid"}):
                    socket.send_json({**event, "roles": invalid})
                    self.assertEqual("rule_error", socket.receive_json()["type"])

            legacy, saved = RuleStore(str(rules_path)).list_all()
            self.assertNotIn("roles", legacy)
            self.assertEqual("active", legacy["status"])
            self.assertEqual(("Edited", "draft", ["Leader", "Reviewer"]),
                             (saved["text"], saved["status"], saved["roles"]))

            socket.send_json({"type": "rule_edit", "id": 2, "roles": []})
            socket.send_json({"type": "rule_activate", "id": 2})
            socket.send_json({"type": "rule_edit", "id": 2, "roles": None})
            self.assertEqual("rule_error", socket.receive_json()["type"])

        restored = RuleStore(str(rules_path))
        self.assertEqual([], restored.get(2)["roles"])
        self.assertEqual(["Legacy rule", "Edited"], restored.active_list()["rules"])
        self.assertEqual(
            [("propose", ["Leader", "Reviewer"]), ("activate", ["Leader", "Reviewer"]),
             ("edit", ["Leader", "Reviewer"]), ("deactivate", ["Leader", "Reviewer"]),
             ("edit", ["Leader", "Reviewer"]), ("edit", []), ("activate", [])],
            [(action, rule["roles"]) for (action, rule), _ in on_change.call_args_list],
        )

    def test_role_limit_counts_distinct_normalized_labels(self):
        rules, _ = self.stores
        tags = ["L" * 20, *(f"Role {n}" for n in range(19))]
        rule = rules.propose("Tagged rule", "Derek", roles=[*tags, " role 0 "])
        self.assertEqual(tags, rule["roles"])

    def test_role_edit_can_retry_after_failed_save(self):
        rules, _ = self.stores
        rule = rules.propose("Active rule", "Derek", initial_status="active", roles=["Leader"])
        self.assertEqual(["Active rule"], rules.active_list()["rules"])
        on_change = Mock()
        rules.on_change(on_change)
        with patch.object(rules, "_save", side_effect=OSError), self.assertRaises(OSError):
            rules.edit(rule["id"], text="Edited", roles=["Reviewer"])
        self.assertEqual(rule, rules.get(rule["id"]))
        self.assertEqual(1, rules.epoch)
        on_change.assert_not_called()

        updated = rules.edit(rule["id"], text="Edited", roles=["Reviewer"])
        self.assertEqual(["Reviewer"], updated["roles"])
        self.assertEqual(2, rules.epoch)
        on_change.assert_called_once_with("edit", updated)

    def test_store_uses_first_eligible_record_and_saves_before_notifying(self):
        rules_path = self.tmp_path / "rules.json"
        rules_path.write_text(json.dumps({"epoch": 4, "rules": [
            {"id": 1, "text": "Archived copy", "status": "archived", "archived_at": 5},
            {"id": 1, "text": "Active copy", "status": "active", "roles": ["Leader"]},
        ]}), encoding="utf-8")
        rules = RuleStore(str(rules_path))
        notifications = []

        def record_change(action, rule):
            notifications.append((action, rule, json.loads(rules_path.read_text("utf-8"))))

        rules.on_change(record_change)
        self.assertEqual("Archived copy", rules.get(1)["text"])
        archived = rules.deactivate(1)
        self.assertEqual(("Active copy", "archived", ["Leader"]),
                         (archived["text"], archived["status"], archived["roles"]))
        self.assertIsNone(rules.deactivate(1))
        removed = rules.delete(1)
        self.assertEqual("Archived copy", removed["text"])
        self.assertEqual([
            ("deactivate", archived, {"epoch": 5, "rules": [removed, archived]}),
            ("delete", removed, {"epoch": 5, "rules": [archived]}),
        ], notifications)

    def test_remote_client_cannot_reach_rule_creation_with_browser_token(self):
        rules, _ = self.stores
        with self.assertRaises(WebSocketDisconnect) as rejected:
            with self.browser_client("192.0.2.20").websocket_connect("ws://127.0.0.1:8338/ws?token=browser-fixture") as socket:
                socket.receive_json()
        self.assertEqual(4003, rejected.exception.code)
        self.assertEqual([], rules.list_all())

    def test_mcp_agent_proposal_keeps_pending_card(self):
        rules, messages = self.stores
        actor = {"name": "claude", "identity_id": "writer", "base": "claude"}
        with patch.multiple(mcp_bridge, rules=rules, store=messages), patch.object(
            mcp_bridge, "_resolve_tool_actor", return_value=("claude", actor, None),
        ):
            result = mcp_bridge.chat_rules("propose", "claude", rule="MCP proposal", channel="review")
        self.assertTrue(result.startswith("Proposed rule #"), result)
        rule, = rules.list_all()
        card, = messages.get_recent(10, channel="review")
        self.assertEqual("pending", rule["status"])
        self.assertEqual("rule_proposal", card["type"])
        self.assertEqual(rule["id"], card["metadata"]["rule_id"])
        self.assertEqual("pending", card["metadata"]["status"])
        self.assertEqual(0, rules.epoch)

    def test_mcp_lists_only_active_rules_and_rejects_activation(self):
        rules, messages = self.stores
        rule, message = proposal(self.stores)
        rules.propose("Always verify", "user", initial_status="active")
        actor = {"name": "claude", "identity_id": "writer", "base": "claude"}
        with patch.multiple(mcp_bridge, rules=rules, store=messages), patch.object(
            mcp_bridge, "_resolve_tool_actor", return_value=("claude", actor, None),
        ):
            self.assertEqual("Active rules (epoch 1):\n  1. Always verify", mcp_bridge.chat_rules("list", "claude"))
            self.assertEqual(
                "Error: 'activate' is only available to humans via the web UI.",
                mcp_bridge.chat_rules("activate", "claude", rule=str(rule["id"])),
            )
        self.assertEqual("pending", rules.get(rule["id"])["status"])
        self.assertEqual(message, messages.get_by_id(message["id"]))

    def test_active_creation_can_retry_after_failed_save(self):
        rules, _ = self.stores
        on_change = Mock()
        rules.on_change(on_change)
        with patch.object(rules, "_save", side_effect=OSError), self.assertRaises(OSError):
            rules.propose("Immediate", "Derek", initial_status="active")
        self.assertEqual([], rules.list_all())
        self.assertEqual(0, rules.epoch)
        on_change.assert_not_called()

        rule = rules.propose("Immediate", "Derek", initial_status="active")
        self.assertEqual(1, rule["id"])
        self.assertEqual(1, rules.epoch)
        on_change.assert_called_once_with("propose", rule)


if __name__ == '__main__':
    unittest.main()
