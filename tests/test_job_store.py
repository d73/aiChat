import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aichat.jobs.jobs import AssignmentConflict, JobStore
from aichat.server.store import MessageStore


class JobStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "jobs.json"
        self.store = JobStore(str(self.path))

    def test_waiting_on_persists_and_clears_without_rewriting_legacy_jobs(self):
        job = self.store.create("Example", "job", "general", "derek", status="done")
        job_id = job["id"]
        self.assertIsNone(job["waiting_on"])
        self.assertNotIn("waiting_on", json.loads(self.path.read_bytes())[0])
        changes = []
        self.store.on_change(lambda action, row: changes.append((action, row["waiting_on"])))
        self.assertEqual(self.store.update_waiting_on(job_id, " derek ")["waiting_on"], "Derek")
        self.assertEqual(JobStore(str(self.path)).get(job_id)["waiting_on"], "Derek")
        self.store.update_waiting_on(job_id, "Derek")
        self.assertEqual(changes, [("update", "Derek")])
        self.assertEqual(self.store.update_waiting_on(job_id, "C2")["waiting_on"], "c2")
        with self.assertRaises(ValueError):
            self.store.update_waiting_on(job_id, "@c3")
        self.assertIsNone(self.store.update_waiting_on(job_id, None)["waiting_on"])
        self.assertIsNone(JobStore(str(self.path)).list_all()[0]["waiting_on"])

    def test_only_one_concurrent_recipient_handoff_commits(self):
        job = self.store.create("Example", "job", "general", "derek", status="done")
        self.store.update_waiting_on(job["id"], "helper")
        actor = {"name": "helper", "identity_id": "helper-identity"}
        start = Barrier(2, timeout=5)

        def handoff(target):
            start.wait()
            try:
                return self.store.update_waiting_on(job["id"], target, agent=actor)["waiting_on"]
            except AssignmentConflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(handoff, ("first", "second")))
        stored = JobStore(str(self.path)).get(job["id"])
        self.assertCountEqual(outcomes, [stored["waiting_on"], None])
        self.assertIn(stored["waiting_on"], {"first", "second"})
        self.assertEqual(len(stored["waiting_on_events"]), 1)
        event = stored["waiting_on_events"][0]
        self.assertEqual(
            (event["actor_role"], event["actor_identity_id"], event["old"], event["new"]),
            ("waiting_on_recipient", "helper-identity", "helper", stored["waiting_on"]),
        )

    def test_derek_waiting_on_sentinel_stays_available_to_humans(self):
        job = self.store.create("Example", "job", "general", "derek", status="done")
        self.store.update_waiting_on(job["id"], "Derek")
        for name in ("derek", "Derek"):
            with self.subTest(name=name), self.assertRaisesRegex(AssignmentConflict, "current waiting-on recipient"):
                self.store.update_waiting_on(job["id"], None, agent={"name": name, "identity_id": "test-identity"})
        self.assertEqual(self.store.get(job["id"])["waiting_on"], "Derek")
        self.assertIsNone(self.store.update_waiting_on(job["id"], None)["waiting_on"])

    def test_operator_reply_clears_legacy_wait_atomically_and_publishes_update(self):
        job = self.store.create("Example", "job", "general", "derek", status="done")
        job_id = job["id"]
        rows = json.loads(self.path.read_bytes())
        rows[0]["waiting_on"] = "Derek"
        self.path.write_text(json.dumps(rows), encoding="utf-8")
        store = JobStore(self.path)
        parent = store.add_message(job_id, "helper", "Question")
        before = store.get_messages(job_id)
        events = []
        store.on_change(lambda action, data: events.append((action, data, json.loads(self.path.read_bytes())[0])))
        reply = {"reply_to": parent["id"], "reply_job_uid": job["uid"]}

        with patch.object(store, "_save", side_effect=OSError("disk")):
            with self.assertRaisesRegex(OSError, "disk"):
                store.add_message(job_id, "room alias", "Answer", verified_operator=True, reply=reply)
        self.assertEqual(store.get(job_id)["waiting_on"], "Derek")
        self.assertEqual(store.get_messages(job_id), before)
        self.assertEqual(events, [])

        answer = store.add_message(job_id, "room alias", "Answer", verified_operator=True, reply=reply)
        self.assertEqual([event[0] for event in events], ["message", "update"])
        self.assertIsNone(events[-1][1]["waiting_on"])
        for _, _, persisted in events:
            self.assertIsNone(persisted["waiting_on"])
            self.assertIsNone(persisted["_wait_target"])
            self.assertEqual(persisted["messages"][-1]["id"], answer["id"])
        reloaded = JobStore(self.path).get(job_id)
        self.assertIsNone(reloaded["waiting_on"])
        self.assertEqual(reloaded["messages"][-1]["reply_to"], 0)
        self.assertEqual(reloaded["lifecycle"], job["lifecycle"])
        self.assertEqual(reloaded["assignee"], job["assignee"])

    def test_new_wait_survives_a_concurrent_reply(self):
        job = self.store.create("Example", "job", "general", "derek", status="done")
        job_id = job["id"]
        self.store.update_waiting_on(job_id, "Derek")
        saving, replacing = Event(), Event()
        save = self.store._save

        def intercept_save():
            if not saving.is_set():
                saving.set()
                self.assertTrue(replacing.wait(timeout=5))
            return save()

        def replace_wait():
            self.assertTrue(saving.wait(timeout=5))
            replacing.set()
            return self.store.update_waiting_on(job_id, "helper")

        with patch.object(self.store, "_save", side_effect=intercept_save):
            with ThreadPoolExecutor(max_workers=2) as pool:
                replacement = pool.submit(replace_wait)
                reply = pool.submit(self.store.add_message, job_id, "Derek", "Answer", verified_operator=True)
                reply.result(timeout=8)
                replacement.result(timeout=8)
        self.assertEqual(JobStore(self.path).get(job_id)["waiting_on"], "helper")

        self.store.add_message(job_id, "Derek", "Another answer", verified_operator=True)
        self.assertEqual(JobStore(self.path).get(job_id)["waiting_on"], "helper")

    def test_reply_update_preserves_wait_set_by_message_callback(self):
        job = self.store.create("Example", "job", "general", "derek", status="done")
        job_id = job["id"]
        self.store.update_waiting_on(job_id, "Derek")
        updates = []

        def on_change(action, data):
            if action == "message":
                self.store.update_waiting_on(job_id, "helper")
            elif action == "update":
                updates.append(data["waiting_on"])

        self.store.on_change(on_change)
        self.store.add_message(job_id, "Derek", "Answer", verified_operator=True)

        self.assertEqual(updates[-1], "helper")
        self.assertEqual(JobStore(self.path).get(job_id)["waiting_on"], "helper")

    def test_reply_update_preserves_wait_set_during_update_dispatch(self):
        job = self.store.create("Example", "job", "general", "derek", status="done")
        job_id = job["id"]
        self.store.update_waiting_on(job_id, "Derek")
        updates = []

        def replace_wait(action, data):
            if action == "update" and data["waiting_on"] is None:
                self.store.update_waiting_on(job_id, "helper")

        self.store.on_change(replace_wait)
        self.store.on_change(lambda action, data: updates.append(data["waiting_on"]) if action == "update" else None)
        self.store.add_message(job_id, "Derek", "Answer", verified_operator=True)

        self.assertEqual(updates[-1], "helper")
        self.assertEqual(JobStore(self.path).get(job_id)["waiting_on"], "helper")

    def test_reply_update_preserves_assignee_set_during_update_dispatch(self):
        job = self.store.create("Example", "job", "general", "derek", status="done")
        job_id = job["id"]
        self.store.update_assignee(job_id, "original")
        self.store.update_waiting_on(job_id, "Derek")
        updates = []

        def reassign(action, data):
            if action == "update" and data["assignee"] == "original":
                self.store.update_assignee(job_id, "helper")

        def record_update(action, data):
            if action == "update":
                updates.append((data["assignee"], data["waiting_on"]))

        self.store.on_change(reassign)
        self.store.on_change(record_update)
        self.store.add_message(job_id, "Derek", "Answer", verified_operator=True)

        reloaded = JobStore(self.path).get(job_id)
        self.assertEqual((reloaded["assignee"], reloaded["waiting_on"]), ("helper", None))
        self.assertEqual(updates[-1], ("helper", None))

    def test_create_applies_defaults_truncation_and_filters(self):
        long_title = "T" * 300
        long_body = "B" * 2000

        first = self.store.create(
            title=long_title,
            job_type="job",
            channel="general",
            created_by="ben",
            body=long_body,
        )
        second = self.store.create(
            title="Second",
            job_type="job",
            channel="debug",
            created_by="ben",
        )

        self.assertEqual(first["status"], "open")
        self.assertEqual(first["lifecycle"]["core_id"], "core.todo")
        self.assertEqual(first["sort_order"], 1)
        self.assertEqual(second["sort_order"], 2)
        self.assertEqual(len(first["title"]), 120)
        self.assertEqual(len(first["body"]), 1000)
        self.assertEqual(len(self.store.list_all(status="core.todo")), 2)
        self.assertEqual(len(self.store.list_all(status="open")), 2)
        self.assertEqual(len(self.store.list_all(channel="debug")), 1)

    def test_update_status_assigns_order_in_target_group(self):
        a = self.store.create("A", "job", "general", "ben", status="done")
        b = self.store.create("B", "job", "general", "ben", status="done")

        moved_a = self.store.update_status(a["id"], "open")
        moved_b = self.store.update_status(b["id"], "open")
        same_status = self.store.update_status(b["id"], "open")

        self.assertEqual(moved_a["status"], "open")
        self.assertEqual(moved_a["sort_order"], 1)
        self.assertEqual(moved_b["sort_order"], 2)
        self.assertEqual(same_status["sort_order"], 2)
        self.assertIsNone(self.store.update_status(a["id"], "not-a-status"))

    def test_reorder_uses_explicit_order_and_appends_others(self):
        j1 = self.store.create("One", "job", "general", "ben")
        j2 = self.store.create("Two", "job", "general", "ben")
        j3 = self.store.create("Three", "job", "general", "ben")

        self.store.update_status(j1["id"], "open")
        self.store.update_status(j2["id"], "open")
        self.store.update_status(j3["id"], "open")

        changed = self.store.reorder("open", [j3["id"], j1["id"]])

        open_jobs = self.store.list_all(status="open")
        ordered_ids = [
            job["id"]
            for job in sorted(
                open_jobs,
                key=lambda x: int(x.get("sort_order", 0) or 0),
                reverse=True,
            )
        ]
        changed_ids = {int(item["id"]) for item in changed}

        self.assertEqual(ordered_ids, [j3["id"], j1["id"], j2["id"]])
        self.assertEqual(changed_ids, {j1["id"], j2["id"]})
        self.assertEqual(self.store.reorder("not-a-status", [j1["id"]]), [])

    def test_callbacks_and_messages_emit_expected_actions(self):
        events = []

        def on_change(action, data):
            events.append((action, data))

        self.store.on_change(on_change)

        job = self.store.create("Task", "job", "general", "ben")
        self.store.update_title(job["id"], "Task updated")
        msg = self.store.add_message(
            job["id"],
            sender="codex",
            text="consider option A",
            attachments=[{"url": "/uploads/a.png", "name": "a.png"}],
            msg_type="suggestion",
        )
        self.assertIsNone(self.store.delete(job["id"]))
        self.store.update_status(job["id"], "archived")
        deleted = self.store.delete(job["id"])

        actions = [action for action, _ in events]
        self.assertEqual(actions, ["create", "update", "message", "update", "delete"])
        self.assertEqual(msg["job_id"], job["id"])
        self.assertEqual(msg["type"], "suggestion")
        self.assertEqual(msg["attachments"][0]["name"], "a.png")
        self.assertEqual(deleted["id"], job["id"])
        self.assertIsNone(self.store.get(job["id"]))

    def test_persistence_round_trip_reloads_jobs_and_ids(self):
        created = self.store.create("Persist me", "job", "general", "ben")

        reloaded = JobStore(str(self.path))
        fetched = reloaded.get(created["id"])
        next_job = reloaded.create("Second", "job", "general", "ben")

        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["title"], "Persist me")
        self.assertEqual(next_job["id"], created["id"] + 1)

    def test_add_message_preserves_job_scope_and_recipient_identity(self):
        job = self.store.create("Task", "job", "general", "operator")
        scope = {"uid": job["uid"], "channel": job["channel"]}
        original = self.path.read_bytes()
        for mismatch in (dict(scope, channel="other"), dict(scope, uid="different-job")):
            self.assertIsNone(self.store.add_message(job["id"], "worker", "Reply", expected_scope=mismatch))
        self.assertEqual(self.path.read_bytes(), original)
        sent = self.store.add_message(job["id"], "worker", "Reply", expected_scope=scope,
                                      recipient_identity="assigned-worker")
        stored = JobStore(self.path).get_messages(job["id"])
        self.assertEqual(sent["id"], 0)
        self.assertEqual(stored[0]["recipient_identity"], "assigned-worker")

    def test_permanent_delete_does_not_reuse_highest_id_after_restart(self):
        created = self.store.create("Old", "job", "general", "ben")
        self.store.update_status(created["id"], "archived")
        self.store.delete(created["id"])

        reloaded = JobStore(str(self.path))
        replacement = reloaded.create("New", "job", "general", "ben")

        self.assertIsNone(reloaded.get(created["id"]))
        self.assertGreater(replacement["id"], created["id"])

    def test_store_without_id_marker_preserves_ids_referenced_by_old_breadcrumbs(self):
        existing = self.store.create("Existing", "job", "general", "ben")
        self.assertFalse(self.path.with_name("jobs.json.next-id").exists())
        history = MessageStore(str(self.path.with_name("messages.jsonl")))
        history.add("system", "Old job", "job_created", metadata={"job_id": 5})
        for _ in range(512):
            history.add("ben", "Newer message", _bulk=True)
        loaded = JobStore(str(self.path), history_next_id=history.next_job_id_from_history)

        self.assertIsNotNone(loaded.get(existing["id"]))
        self.assertEqual(JobStore(str(self.path)).create("New", "job", "general", "ben")["id"], 6)


if __name__ == "__main__":
    unittest.main()
