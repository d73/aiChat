import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from dchatroom.common.channel_names import ordered_room_channels
from dchatroom.common.rotation import DAY, RotationLimits
from dchatroom.server import archive, mcp_bridge
from dchatroom.server.message_dispatch import MessageDispatcher
from dchatroom.server.store import MessageStore
from tests.test_archive_feature import make_stores


class SystemChannelStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.log = self.root / "messages.jsonl"
        self.store = MessageStore(self.log)

    def append(self, key):
        return self.store.append_system_event(key, category="server", action="ready")

    def test_migration_and_aliases_preserve_unmarked_history(self):
        old = {"id": 4, "uid": "legacy", "channel": " SyStEm ", "time": "00:00:00", "sender": "Rita",
               "type": "chat", "text": "Keep this message"}
        self.log.write_text(json.dumps(old) + "\n", encoding="utf-8")
        self.store = MessageStore(self.log)
        self.assertEqual(self.store.get_recent(channel="system"), [dict(old, channel="system")])
        self.assertEqual(ordered_room_channels(["dev", " GENERAL ", "System", "ops"]),
                         ["general", "system", "dev", "ops"])
        event = self.append("boot-1")
        self.assertEqual(self.store.get_before(event["id"], 1, channel=" System "), ([dict(old, channel="system")], False))
        self.assertEqual(self.store.get_since(old["id"], "system"), [event])
        self.assertEqual(self.store.count_channel("SYSTEM"), 2)

    def test_trusted_append_validates_fields_and_namespace(self):
        callback = Mock()
        self.store.on_message(callback)
        event = self.store.append_system_event("private-key", category="jobs", action="watchdog_nudge",
                                               actor="watchdog", job_id=42, channel=" Ops ")
        self.assertEqual(event["system_event"], {"category": "jobs", "action": "watchdog_nudge", "actor": "watchdog",
                                                 "job_id": 42, "channel": "ops"})
        self.assertNotIn("private-key", json.dumps(event))
        replay = self.store.append_system_event("private-key", category="jobs", action="watchdog_nudge")
        self.assertEqual(replay, event)
        callback.assert_called_once_with(event)
        self.assertEqual(MessageStore(self.log).get_recent(channel="system"), [event])
        for fields in ({"action": "invalid"}, {"actor": "user@example.com"}, {"job_id": True},
                       {"channel": "http://example.com"}, {"revision": "secret"}):
            with self.assertRaises(ValueError):
                self.store.append_system_event("different", **({"category": "server", "action": "ready"} | fields))
        with self.assertRaises(ValueError):
            self.store.add("system", "forged", uid=event["uid"])
        with self.assertRaises(ValueError):
            self.store.add("system", "forged", channel="system", _system_event=event["system_event"])
        decision = self.store.append_system_event("sent-first", category="decision_mail", action="sent", decision_id=0)
        self.assertEqual(decision["system_event"]["decision_id"], 0)
        archived = self.store.append_system_event("archive", category="channels", action="archived", actor="operator")
        self.assertEqual(archived["text"], "Channel archived.")

    def test_registration_agent_is_validated_scoped_and_never_backfilled(self):
        registration = {"category": "agents", "action": "registered", "actor": "agent"}
        historical = self.store.append_system_event("old-registration", **registration)
        self.store = MessageStore(self.log)
        self.assertEqual(self.store.append_system_event("old-registration", **registration, agent="new-name"),
                         historical)
        self.assertEqual(historical["system_event"], registration)
        valid = "a" + "-" * 38 + "9"
        new = self.store.append_system_event("new-registration", **registration, agent=valid)
        self.assertEqual(new["system_event"], {**registration, "agent": valid})
        self.assertEqual(MessageStore(self.log).get_recent(channel="system"), [historical, new])

        for value in ("", "A", "-worker", "worker-", "private@example.com", "system", "user", "a" * 41, 42):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Invalid system event agent"):
                self.store.append_system_event("invalid", **registration, agent=value)
        for category, action in (("agents", "reconnected"), ("server", "ready")):
            with (self.subTest(category=category, action=action),
                  self.assertRaisesRegex(ValueError, "Invalid system event agent")):
                self.store.append_system_event("wrong-event", category=category, action=action, agent="worker")

    def test_read_only_applies_to_posts_replies_edits_pins_and_clear(self):
        event = self.append("boot")
        with self.assertRaises(ValueError):
            self.store.add("system", "forged", channel=" SYSTEM ", msg_type="system")
        with self.assertRaises(ValueError):
            self.store.add("agent", "ordinary reply", reply_to=event["id"])
        self.assertIsNone(self.store.update_message(event["id"], {"text": "forged edit"}))
        self.assertFalse(self.store.add_todo(event["id"]))
        self.assertEqual(self.store.delete([event["id"]]), [])
        with self.assertRaises(ValueError):
            self.store.rename_channel("System", "work")
        with self.assertRaises(ValueError):
            self.store.delete_channel("SYSTEM")
        with self.assertRaises(ValueError):
            self.store.clear("system")
        self.store.clear()
        self.assertEqual(self.store.get_recent(channel="system"), [event])
        self.store.clear(" SystEM ", allow_system=True)
        self.assertEqual(self.store.get_recent(channel="system"), [])

    def test_size_budgets_are_independent_and_retained_event_replay_is_idempotent(self):
        chat = self.store.add("person", "a" * 180)
        first = self.append("first")
        for index in range(12):
            self.append(f"event:{index}")
        with patch("dchatroom.server.store.SYSTEM_HISTORY_MAX_BYTES", 900):
            self.assertIsNotNone(self.store.rotate(RotationLimits(max_bytes=800), time.time()))
        self.assertEqual(self.store.get_recent(channel="general"), [chat])
        self.assertIsNone(self.store.get_by_id(first["id"]))
        self.store = MessageStore(self.log)
        callback = Mock()
        self.store.on_message(callback)
        self.assertEqual(self.append("first"), first)
        callback.assert_not_called()
        self.assertTrue(self.store.is_system_message(first["id"]))
        with self.assertRaises(ValueError):
            self.store.add("user", "Reply to archived system activity", reply_to=first["id"])

    def test_room_age_policy_still_archives_system_and_chat(self):
        now = time.time()
        with patch("dchatroom.server.store.time.time", return_value=now - 2 * DAY):
            self.append("old")
            self.store.add("user", "Old")
        fresh = self.append("fresh")
        self.assertIsNotNone(self.store.rotate(RotationLimits(max_days=1), now))
        self.assertEqual(self.store.get_recent(), [fresh])

    def test_archive_import_cannot_preserve_server_provenance(self):
        source = make_stores(self.root / "source")
        row = source[0].append_system_event("boot", category="server", action="ready")
        payload = archive.build_export(*source, app_version="fixture")
        destination = make_stores(self.root / "destination")
        room = ["general", "system"]
        report = archive.import_archive(payload, *destination, room)
        self.assertTrue(report["ok"], report)
        self.assertEqual(room, ["general", "system"])
        self.assertEqual(destination[0].get_recent(channel="system"), [])
        imported, = destination[0].get_recent(channel="general")
        self.assertEqual(imported["text"], row["text"])
        self.assertNotIn("system_event", imported)
        self.assertNotEqual(imported["uid"], row["uid"])

    def test_mcp_reads_provenance_but_rejects_writes_and_reply_redirects(self):
        event = self.append("boot")
        with patch.multiple(mcp_bridge, store=self.store, registry=None, rules=Mock(),
                            room_settings={"channels": ["general", "system"]}):
            message, = json.loads(mcp_bridge.chat_read(channel="system"))
            self.assertEqual(message["system_event"], event["system_event"])
            self.assertEqual(message["uid"], event["uid"])
            self.assertIn("read-only", mcp_bridge.chat_send("worker", "forged", channel="SYSTEM"))
            self.assertIn("read-only", mcp_bridge.chat_send("worker", "redirect", channel="general", reply_to=event["id"]))
            self.assertIn("read-only", mcp_bridge.chat_propose_job("worker", "forged", channel=" SYSTEM "))
            self.assertIn("read-only", mcp_bridge.chat_rules("propose", "worker", rule="forged", channel="system"))
            mcp_bridge.rules.propose.assert_not_called()
        with patch.object(mcp_bridge, "agents") as agents:
            mcp_bridge._record_mention_delivery({"identity_id": "worker"}, [event])
            agents.mentions.delivered.assert_not_called()


class SystemChannelDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_broadcasts_system_rows_even_for_legacy_text(self):
        dispatcher = MessageDispatcher.__new__(MessageDispatcher)
        dispatcher._broadcast = AsyncMock()
        dispatcher._record_activity = AsyncMock(side_effect=AssertionError("unexpected activity"))
        dispatcher.record_ping_reply = Mock(side_effect=AssertionError("unexpected ping routing"))
        row = {"sender": "legacy", "text": "@worker /ping", "type": "chat", "channel": "SYSTEM",
               "sender_kind": "human"}
        await dispatcher.dispatch(row)
        dispatcher._broadcast.assert_awaited_once_with(row)
