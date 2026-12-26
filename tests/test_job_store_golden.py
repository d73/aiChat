"""Byte compatibility with the Job log from 329924d."""
import hashlib
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from aichat.jobs.job_archive import job_lines
from aichat.jobs.jobs import JobStore


class JobPersistenceTests(unittest.TestCase):
    def test_assignment_wait_pin_close_and_reopen(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "jobs.json"
        path.write_bytes(b"[]")
        ids = (uuid.UUID(int=n) for n in range(1, 100))
        self.enterContext(patch("uuid.uuid4", side_effect=ids))
        self.enterContext(patch("time.time", return_value=1700000000.0))
        self.enterContext(patch("time.strftime", return_value="12:34:56"))
        # Journal IDs must not consume the legacy deterministic Job ID sequence.
        journal_uuid = self.enterContext(patch("aichat.jobs.delivery.uuid"))
        journal_uuid.uuid4.return_value = uuid.UUID(int=100)
        store = JobStore(path)
        hashes = []

        def checkpoint():
            raw = path.read_bytes()
            records = json.loads(raw)
            self.assertEqual(raw, "".join(job_lines(records)).encode())
            # G3 adds a journal. Keep all seven original hashes for every other field.
            event, = records[0].pop("_delivery_events")
            self.assertEqual(event["kind"], "assignment")
            self.assertEqual(event["key"], job["assignment"]["assignment_id"])
            self.assertEqual(event["state"], "cancelled" if hashes else "pending")
            hashes.append(hashlib.sha256("".join(job_lines(records)).encode()).hexdigest())

        leader = {"name": "leader", "identity_id": "leader-id"}
        job = store.assign(None, channel="team", assigned_by="leader", assigned_by_identity_id="leader-id",
                           assignee_name="worker", assignee_identity_id="worker-id",
                           title="Fixture", instructions="Check the fixture.")
        checkpoint()
        key = job["id"]
        store.accept(key, job["assignment"]["assignment_id"], assignee_identity_id="worker-id", channel="team")
        checkpoint()
        store.update_waiting_on(key, "leader", agent={"name": "worker", "identity_id": "worker-id"})
        checkpoint()
        store.set_message_pin(key, job["uid"], job["messages"][0]["id"], "todo")
        checkpoint()
        store.close_as_peer(key, channel="team", actor=leader, is_peer=True,
                              expected_version=store.get(key)["lifecycle"]["version"])
        checkpoint()
        scope = dict(expected_uid=job["uid"], expected_version=store.get(key)["lifecycle"]["version"])
        request = store.request_reopen(key, requester="local-browser", reason="Check again", **scope)["request"]
        checkpoint()
        store = JobStore(path)
        store.decide_reopen(key, request["id"], actor="verified-owner", role="owner", decision="approve", **scope)
        checkpoint()
        self.assertEqual(store.get(key)["lifecycle"]["core_id"], "core.active")
        self.assertEqual(hashes, [
            "c74de7fc33fb95dfed24c834c0d4e06ee88614f11006d1eaa213327d3c61670d",
            "d69a3aff058f22888d93c3b2d57555b160afd275b50f317276a98bcca56b591b",
            "6ec4ddccd4811fe6bb83e06ff8be06c9bf8bd3e0e43243a18fe575a83b032e5f",
            "09fa5854ad2520dbbbb07a511d8f1666e104fcc7a5d6947d353ffd103fa4c81e",
            "04e9b8257dc1960a6ec26bb7d2ec1a0011a98dc0a21b7b920d135f3440eebaf6",
            "6e78d2e76f69af28680ee66c18dc3373d59c36d75dc2f5efd33139465a102cdf",
            "e3e5975f28c0c8d624f6aed8649e1eb76bd35e91bc8a7ce1f0920f2b672cbae7",
        ])
