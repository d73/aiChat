"""Cold restore with writes stopped and a preserved file delta."""
import json
import unittest

from aichat.jobs.read_gateway import JobReadGateway
from aichat.jobs.job_service import JobService
from jobs_fixture import Profile, synthetic_profile


def snapshot(root):
    return {f.relative_to(root): f.read_bytes() for f in root.rglob("*") if f.is_file()}


def apply(root, files):
    for name, data in files.items():
        path = root / name
        if data is None:
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)


class RestoreTests(unittest.TestCase):
    def test_legacy_views(self):
        with synthetic_profile() as p:
            for alias, core in (("open", "core.todo"), ("done", "core.active"),
                                ("archived", "core.closed")):
                rows = p.store.list_all(status=alias)
                self.assertTrue(rows)
                self.assertEqual(rows, p.store.list_all(status=core))
                self.assertEqual({row["lifecycle"]["core_id"] for row in rows}, {core})
            self.assertEqual(p.store.get(p.active_id)["status"], "done")
            self.assertTrue(p.store.archive_for_id(p.archive_id))

    def test_restore_and_reconnect(self):
        with synthetic_profile() as p:
            backup = snapshot(p.root)
            p.clock.advance(61)
            p.accept(p.pending, "reviewer")
            key = p.pending["assignment"]["assignment_id"]
            self.assertTrue(p.deliver(key))
            ids = [p.active_id, p.pending["id"]]
            if p.store.get(ids[0])["sort_order"] > p.store.get(ids[1])["sort_order"]:
                ids.reverse()
            self.assertTrue(p.store.reorder("done", ids))
            p.store.add_message(p.active_id, "leader", "Accepted after backup")
            newest = p.store.create("Later", "job", "team", "leader")
            expected = p.store.list_all()
            final = snapshot(p.root)
            delta = {k: final.get(k) for k in final.keys() | backup.keys()
                     if final.get(k) != backup.get(k)}
            root = p.root.parent / "recovered"
            apply(root, backup)
            stale = Profile(root, p.clock)
            self.assertIsNone(stale.store.get(newest["id"]))
            self.assertEqual(stale.store.get(p.pending["id"])["status"], "open")
            del stale
            apply(root, delta)
            apply(root, delta)
            self.assertEqual(snapshot(root), final)
            recovered = Profile(root, p.clock)
            store = recovered.store
            reads = JobReadGateway(JobService(store, None, None, None))
            self.assertEqual(reads.list_jobs("", ""), expected)
            for row in expected:
                self.assertEqual(reads.get_job(row["id"]), p.store.get(row["id"]))
            self.assertEqual(store.list_all(), expected)
            ordered = sorted(store.list_all(status="done"), key=lambda j: -j["sort_order"])
            self.assertEqual([j["id"] for j in ordered], ids)
            messages = store.get_messages(p.active_id)
            self.assertEqual(messages[-1]["text"], "Accepted after backup")
            url = messages[-2]["attachments"][0]["url"]
            self.assertEqual((root / url.lstrip("/")).read_bytes(), b"fixture")
            self.assertEqual(store.get_messages(p.active_id), p.store.get_messages(p.active_id))
            self.assertTrue(store.archive_for_id(p.archive_id))
            context = json.loads((root / "context.json").read_bytes())
            self.assertEqual(context["decisions"]["42"], store.get(p.todo["id"])["uid"])
            self.assertEqual(context["retired"][context["aliases"]["former-worker"]], "worker")
            self.assertLess(context["quota"]["worker-id"]["paused_until"], p.clock())
            self.assertFalse(recovered.deliver(key))
            self.assertEqual(recovered.effects.events, [])
            self.assertTrue(recovered.deliver("fresh"))
            self.assertFalse(Profile(root, p.clock).deliver("fresh"))
            self.assertEqual(len(recovered.effects.events), 1)
            self.assertGreater(store.create("Next", "job", "team", "leader")["id"], newest["id"])
