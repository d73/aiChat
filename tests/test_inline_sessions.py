import asyncio
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from dchatroom.server.web_routes.sessions import SessionHandlers
from dchatroom.common.atomic_io import atomic_write_text
from dchatroom.server.registry import RuntimeRegistry
from dchatroom.sessions.session_engine import SessionEngine
from dchatroom.sessions.session_store import SessionStore
from dchatroom.server.store import MessageStore


TEMPLATE = {
    "id": "fixture-template",
    "name": "Inline definition",
    "roles": ["author"],
    "phases": [
        {"name": "Inline phase", "participants": ["author"], "prompt": "Fixture prompt.", "is_output": True},
    ],
}


class InlineSessionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.run_path = self.root / "session_runs.json"
        self.message_path = self.root / "messages.jsonl"
        self.runs = SessionStore(str(self.run_path))
        self.messages = MessageStore(str(self.message_path))
        self.registry = RuntimeRegistry(self.root)
        self.registry.seed({"codex": {}})
        self.worker = self.registry.register("codex", requested_name="worker")
        self.trigger = Mock()
        self.engine = SessionEngine(self.runs, self.messages, self.trigger, self.registry)
        self.draft = self.messages.add(
            "system", "Draft fixture", metadata={"valid": True, "template": deepcopy(TEMPLATE)},
        )

    def start(self, **extra):
        async def body():
            return {"channel": "general", "cast": {"author": "worker"}, **extra}

        handlers = SessionHandlers(
            get_store=lambda: self.messages,
            get_session_store=lambda: self.runs,
            get_session_engine=lambda: self.engine,
            get_registry=lambda: self.registry,
        )
        return asyncio.run(handlers.start_session(SimpleNamespace(json=body)))

    def test_inline_snapshot_is_saved_before_wake_without_changing_catalog_or_public_session(self):
        self.assertEqual(self.draft["id"], 0)
        catalog = deepcopy(TEMPLATE)
        catalog["name"] = "Saved definition with the same ID"
        self.runs.save_custom_template(catalog)
        events = []
        self.runs.on_change(lambda action, run: events.append((action, run)))

        def verify_before_wake(*args, **kwargs):
            persisted, = json.loads(self.run_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["inline_template"], TEMPLATE)
            self.assertIn("Fixture prompt.", kwargs["prompt"])

        first_writes = []

        def capture_write(path, body, encoding):
            first_writes.append(json.loads(body))
            return atomic_write_text(path, body, encoding)

        self.trigger.trigger_sync.side_effect = verify_before_wake
        with patch("dchatroom.sessions.session_store.atomic_write_text", side_effect=capture_write):
            response = self.start(draft_message_id=self.draft["id"])
        self.assertEqual(response.status_code, 200)
        initial_run, = first_writes[0]
        self.assertEqual(initial_run["state"], "active")
        self.assertEqual(initial_run["inline_template"], TEMPLATE)
        run = json.loads(response.body)
        self.trigger.trigger_sync.assert_called_once()
        self.assertNotIn("inline_template", run)
        self.assertEqual(self.runs.get_templates()[0]["name"], catalog["name"])
        self.assertNotIn("inline_template", self.engine.list_active()[0])
        self.assertTrue(events)
        self.assertTrue(all("inline_template" not in view for _, view in events))
        resolved = self.runs.get_run_template(run)
        resolved["phases"][0]["prompt"] = "caller change"
        self.assertEqual(self.runs.get_run_template(run), TEMPLATE)

    def test_restart_recovers_pending_wake_and_completes_after_draft_deletion(self):
        self.trigger.trigger_sync.side_effect = OSError("fixture wake queue is blocked")
        with self.assertLogs("dchatroom.sessions.session_engine", "ERROR"):
            response = self.start(draft_message_id=self.draft["id"])
        self.assertEqual(response.status_code, 200)
        run_id = json.loads(response.body)["id"]
        self.assertTrue(self.runs.get(run_id)["wake_pending"])
        self.messages.delete([self.draft["id"]])

        runs = SessionStore(str(self.run_path))
        messages = MessageStore(str(self.message_path))
        trigger = Mock()
        registry = RuntimeRegistry(self.root)
        registry.seed({"codex": {}})
        engine = SessionEngine(runs, messages, trigger, registry)
        self.assertIsNone(messages.get_by_id(self.draft["id"]))
        self.assertEqual(runs.get_templates(), [])
        engine.resume_active_sessions()
        trigger.trigger_sync.assert_not_called()

        identity = registry.resolve_token(self.worker["token"])["identity_id"]
        engine.retry_pending_wakes("worker", identity)
        engine.retry_pending_wakes("worker", identity)
        trigger.trigger_sync.assert_called_once()
        self.assertIn("Fixture prompt.", trigger.trigger_sync.call_args.kwargs["prompt"])
        self.assertFalse(runs.get(run_id).get("wake_pending"))
        self.assertEqual(engine.get_active("general")["phase_name"], "Inline phase")

        def immediate_timer(delay, callback, args):
            return Mock(start=lambda: callback(*args))

        with patch("dchatroom.sessions.session_engine.threading.Timer", side_effect=immediate_timer):
            reply = messages.add(
                "worker", "Fixture output", sender_kind="agent", sender_identity=identity,
            )
        restored = SessionStore(str(self.run_path)).get(run_id)
        self.assertEqual((restored["state"], restored["output_message_id"]), ("complete", reply["id"]))

    def test_first_write_failure_leaves_no_run_callback_or_wake_and_retry_can_start(self):
        changed = Mock()
        self.runs.on_change(changed)
        with patch("dchatroom.sessions.session_store.atomic_write_text", side_effect=OSError("fixture disk busy")):
            with self.assertRaisesRegex(OSError, "fixture disk busy"):
                self.start(draft_message_id=self.draft["id"])
        self.assertEqual(self.runs.list_all(), [])
        self.assertEqual(self.runs.get_templates(), [])
        self.assertFalse(self.run_path.exists())
        changed.assert_not_called()
        self.trigger.trigger_sync.assert_not_called()

        response = self.start(draft_message_id=self.draft["id"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body)["id"], 1)
        self.trigger.trigger_sync.assert_called_once()

    def test_draft_is_revalidated_before_cast_and_initial_write(self):
        invalid = deepcopy(TEMPLATE)
        invalid["roles"] = [{"not": "a role"}]
        draft = self.messages.add("system", "Invalid", metadata={"valid": True, "template": invalid})
        response = self.start(draft_message_id=draft["id"], cast={})
        self.assertEqual(response.status_code, 400)
        self.assertIn("roles must be", json.loads(response.body)["error"])
        self.assertFalse(self.run_path.exists())
        self.trigger.trigger_sync.assert_not_called()

    def write_legacy_run(self, *, template_id="missing", state="waiting"):
        legacy = {
            "id": 1, "template_id": template_id, "channel": "general", "cast": {"author": "worker"},
            "state": state, "wake_pending": True, "current_phase": 0, "current_turn": 0,
            "waiting_on": "worker",
        }
        self.run_path.write_text(json.dumps([legacy]), encoding="utf-8")
        return legacy

    def recreate_engine(self):
        runs = SessionStore(str(self.run_path))
        messages = MessageStore(str(self.message_path))
        engine = SessionEngine(runs, messages, self.trigger, self.registry)
        return runs, messages, engine

    def test_startup_ends_an_orphan_durably_before_one_notice_and_releases_channel(self):
        for state in ("active", "waiting", "paused"):
            with self.subTest(state=state):
                self.write_legacy_run(state=state)
                runs, messages, engine = self.recreate_engine()
                observed = []

                def notice_committed(message):
                    if message["type"] == "session_end":
                        saved, = json.loads(self.run_path.read_text(encoding="utf-8"))
                        observed.append((saved["state"], runs.get_active("general"), message["text"]))

                messages.on_message(notice_committed)
                engine.resume_active_sessions()
                self.assertEqual(observed, [("interrupted", None, "Session ended: its template is unavailable.")])
                self.assertFalse(runs.pending_template_end_notices())
                self.assertIsNone(runs.get_active("general"))
                previous_ends = [m for m in messages.get_recent() if m["type"] == "session_end"]

                runs, messages, engine = self.recreate_engine()
                engine.resume_active_sessions()
                self.assertEqual(runs.get(1)["state"], "interrupted")
                self.assertEqual([m for m in messages.get_recent() if m["type"] == "session_end"], previous_ends)
        self.trigger.trigger_sync.assert_not_called()

    def test_valid_saved_legacy_run_still_resumes(self):
        self.runs.save_custom_template(TEMPLATE)
        legacy = self.write_legacy_run(template_id=TEMPLATE["id"])
        runs, messages, engine = self.recreate_engine()
        self.assertEqual(runs.get_run_template(legacy)["name"], TEMPLATE["name"])
        engine.resume_active_sessions()
        self.trigger.trigger_sync.assert_called_once()
        self.assertEqual(runs.get(1)["state"], "waiting")
        self.assertFalse(runs.get(1).get("wake_pending"))
        self.assertEqual([m["type"] for m in messages.get_recent()], ["chat"])

    def test_older_saved_template_with_long_prompt_keeps_its_run_after_restart(self):
        older = deepcopy(TEMPLATE)
        prompt = "x" * 201
        older["phases"][0]["prompt"] = prompt
        self.runs.save_custom_template(older)
        self.write_legacy_run(template_id=older["id"], state="active")
        runs, messages, engine = self.recreate_engine()

        with self.assertLogs("dchatroom.sessions.session_store", "WARNING") as logs:
            engine.resume_active_sessions()

        self.assertIn("outside current draft validation", logs.output[0])
        self.assertIsNotNone(runs.get_active("general"))
        self.assertFalse(runs.pending_template_end_notices())
        self.assertFalse(any(message["type"] == "session_end" for message in messages.get_recent()))
        self.trigger.trigger_sync.assert_called_once()
        self.assertIn(prompt, self.trigger.trigger_sync.call_args.kwargs["prompt"])

    def test_startup_leaves_orphan_untouched_when_the_end_write_fails(self):
        legacy = self.write_legacy_run()
        durable = self.run_path.read_bytes()
        runs, messages, engine = self.recreate_engine()
        with patch("dchatroom.sessions.session_store.atomic_write_text", side_effect=OSError("fixture disk busy")):
            with self.assertLogs("dchatroom.sessions.session_engine", "ERROR") as logs:
                engine.resume_active_sessions()
        self.assertIn("could not persist end", logs.output[0])
        self.assertEqual(self.run_path.read_bytes(), durable)
        self.assertEqual(runs.get_active("general"), legacy)
        self.assertEqual([m["type"] for m in messages.get_recent()], ["chat"])

        runs, messages, engine = self.recreate_engine()
        engine.resume_active_sessions()
        self.assertIsNone(runs.get_active("general"))
        self.assertEqual(sum(m["type"] == "session_end" for m in messages.get_recent()), 1)

    def test_startup_retries_a_notice_write_and_deduplicates_after_ack_failure(self):
        self.write_legacy_run()
        runs, messages, engine = self.recreate_engine()
        with patch.object(messages, "_persist_added_message", side_effect=OSError("fixture log busy")):
            with self.assertLogs("dchatroom.sessions.session_engine", "ERROR"):
                engine.resume_active_sessions()
        self.assertEqual(runs.get(1)["state"], "interrupted")
        pending, = runs.pending_template_end_notices()
        self.assertEqual([m["type"] for m in messages.get_recent()], ["chat"])

        runs, messages, engine = self.recreate_engine()
        with patch.object(runs, "mark_template_end_notice_sent", side_effect=OSError("fixture ack busy")):
            with self.assertLogs("dchatroom.sessions.session_engine", "ERROR"):
                engine.resume_active_sessions()
        notice, = [m for m in messages.get_recent() if m["type"] == "session_end"]
        self.assertEqual(notice["uid"], pending[2])

        runs, messages, engine = self.recreate_engine()
        engine.resume_active_sessions()
        self.assertFalse(runs.pending_template_end_notices())
        self.assertEqual([m for m in messages.get_recent() if m["type"] == "session_end"], [notice])

    def test_saved_template_start_keeps_existing_response_and_disk_schema(self):
        self.runs.save_custom_template(TEMPLATE)
        response = self.start(template_id=TEMPLATE["id"], draft_message_id="")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("inline_template", json.loads(response.body))
        run, = json.loads(self.run_path.read_text(encoding="utf-8"))
        self.assertNotIn("inline_template", run)
        self.assertEqual(run["template_id"], TEMPLATE["id"])
        self.trigger.trigger_sync.assert_called_once()
