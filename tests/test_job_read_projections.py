import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from dchatroom.jobs.jobs import JobStore


class JobReadProjectionTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = JobStore(str(root / "jobs.json"))

    def test_filters_and_first_match_keep_storage_order(self):
        first = self.store.create(
            "First", "job", "ops", "user", anchor_msg_id=7, source_msg_id=0
        )
        second = self.store.create(
            "Second", "job", "general", "user", anchor_msg_id=7, status="done"
        )
        third = self.store.create("Third", "job", "ops", "user", status="done")
        all_ids = [record["id"] for record in (first, second, third)]
        self.assertEqual([job["id"] for job in self.store.list_all("", "")], all_ids)
        self.assertEqual(
            [job["id"] for job in self.store.list_all(status="core.active")],
            all_ids[1:],
        )
        self.assertEqual(
            [job["id"] for job in self.store.list_all("ops", "done")], [third["id"]]
        )
        self.assertEqual(self.store.list_all(status="invalid"), [])
        self.assertEqual(self.store.get(first["id"]), self.store.get_for_proposal(7))
        self.assertEqual(self.store.get(first["id"]), self.store.get_for_source(0))
        self.assertIsNone(self.store.get(-1))
        self.assertIsNone(self.store.get_for_proposal(-1))
        self.assertIsNone(self.store.get_for_source(-1))

    def test_read_paths_keep_public_watchdog_and_detached_fields(self):
        job = self.store.create(
            "Example",
            "job",
            "ops",
            "user",
            status="done",
            anchor_msg_id=7,
            source_msg_id=8,
        )
        self.store.add_message(job["id"], "worker", "Status")
        nested_fields = {
            "lifecycle_events": [{"actor": "worker"}],
            "waiting_on_events": [{"actor": "worker"}],
            "reopen_requests": [{"reason": "test fixture"}],
            "imported_lifecycle_events": [{"actor": "worker"}],
            "assignment": {"context": {"note": "test fixture"}},
        }
        expected = deepcopy(nested_fields)
        with self.store._lock:
            stored = self.store._jobs[0]
            stored.update(nested_fields)
            stored["_watchdog"] = {
                "stage": "worker",
                "snoozed_until": 200,
                "cycle": "internal",
            }
            stored["unpublished_field"] = "internal fixture"

        with patch("dchatroom.jobs.jobs.time.time", return_value=100):
            for project in (
                lambda: self.store.get(job["id"]),
                lambda: self.store.list_all("ops", "core.active")[0],
                lambda: self.store.get_for_proposal(7),
                lambda: self.store.get_for_source(8),
            ):
                with self.subTest(project=project):
                    snapshot = project()
                    self.assertNotIn("_watchdog", snapshot)
                    self.assertNotIn("unpublished_field", snapshot)
                    self.assertEqual(
                        snapshot["watchdog"], {"stalled": True, "snoozed_until": 200}
                    )
                    self.assertIsNone(snapshot["waiting_on"])
                    snapshot["lifecycle"]["flags"].append("caller edit")
                    for key, value in expected.items():
                        self.assertEqual(snapshot[key], value)
                        if key == "assignment":
                            snapshot[key]["context"]["note"] = "caller edit"
                        else:
                            snapshot[key][0]["caller_edit"] = True
                    snapshot["watchdog"]["stalled"] = False
                    fresh = project()
                    self.assertEqual(fresh["lifecycle"]["flags"], [])
                    self.assertTrue(fresh["watchdog"]["stalled"])
                    self.assertEqual({key: fresh[key] for key in expected}, expected)
            messages = self.store.get_messages(job["id"])
            messages.clear()
            self.assertEqual(
                [message["text"] for message in self.store.get_messages(job["id"])],
                ["Status"],
            )
