"""Shared Job 70 profile. Run after the fixture lands with unittest discover -s tests."""
import unittest

from jobs_fixture import synthetic_profile
from aichat.jobs.jobs import JobStore


class SharedJobReads(unittest.TestCase):
    def test_shared_profile_before_and_after_restart(self):
        with synthetic_profile() as profile:
            store = profile.store
            key = profile.active_id
            rows = store.list_all("team")
            self.assertEqual([row["title"] for row in rows],
                             ["Closed", "Linked", "Review worker", "Review reviewer"])
            self.assertEqual([row["id"] for row in store.list_all("team", "done")], [key])
            self.assertEqual(store.get_for_proposal(42)["uid"], profile.todo["uid"])
            self.assertIsNone(store.get(profile.archive_id))
            before = store.get_messages(key)
            self.assertEqual(before[-1]["attachments"][0]["url"], "/uploads/note.txt")
            self.assertEqual(profile.effects.events, [])

            profile.clock.advance(1)
            store.add_message(key, "worker", "Follow-up", sender_identity="worker-id")
            self.assertTrue(profile.effects.events)
            restarted = JobStore(profile.root / "jobs.json")
            self.assertEqual(restarted.list_all("team"), store.list_all("team"))
            self.assertEqual(restarted.get(key), store.get(key))
            thread = restarted.get_messages(key)
            self.assertEqual(thread[:-1], before)
            self.assertEqual(thread[-1]["text"], "Follow-up")
