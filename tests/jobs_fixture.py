"""G0 synthetic Jobs profile. Only use inside a single-threaded test."""
import json
import time
import uuid
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from aichat.common.rotation import DAY, RotationLimits
from aichat.jobs.jobs import JobStore


class Clock:
    def __init__(self):
        self.now = 1700000000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Recorder:
    def __init__(self):
        self.events = []

    def __call__(self, *args, **kwargs):
        self.events.append(deepcopy((args, kwargs)))


class Profile:
    def __init__(self, root, clock):
        self.root = root
        self.clock = clock
        self.effects = Recorder()
        self.store = JobStore(root / "jobs.json", record_event=self.effects,
                              notify_decision_closed=self.effects)
        self.store.on_change(self.effects)

    def customization_app(self, reviewer="reviewer", *, operator=None):
        """Mount G6 only on a fresh test app backed by this temporary JobStore."""
        from types import SimpleNamespace

        from fastapi import FastAPI
        from aichat.jobs.customization import JobCustomization
        from aichat.server.web_routes.customization import build_router

        app = FastAPI()
        app.state.jobs_enabled = True
        app.state.context = SimpleNamespace(_browser_operator=lambda request: operator)
        app.state.job_customization = JobCustomization(
            self.store, channel="dtu", reviewer=reviewer, test_room=True,
        )
        app.include_router(build_router())
        return app

    def invite(self, name):
        return self.store.assign(
            None, channel="team", assigned_by="leader", assigned_by_identity_id="leader-id",
            assignee_name=name, assignee_identity_id=name + "-id",
            title="Review " + name, instructions="Check ordering.",
        )

    def accept(self, job, name):
        self.store.accept(job["id"], job["assignment"]["assignment_id"],
                          assignee_identity_id=name + "-id", channel="team")

    def seed(self):
        store = self.store
        old = store.create("History", "job", "team", "leader", status="archived")
        self.archive_id = old["id"]
        store.add_message(self.archive_id, "worker", "Previous owner", sender_identity="retired-id")
        self.clock.advance(90 * DAY)
        store.rotate(RotationLimits(max_days=1), self.clock())
        store.create("Closed", "job", "team", "leader", status="archived")
        self.todo = store.create("Linked", "job", "team", "leader", anchor_msg_id=42)
        active = self.invite("worker")
        self.accept(active, "worker")
        self.active_id = active["id"]
        self.pending = self.invite("reviewer")
        (self.root / "uploads").mkdir()
        (self.root / "uploads/note.txt").write_bytes(b"fixture")
        store.add_message(self.active_id, "worker", "See decision 42",
                          attachments=[{"name": "note.txt", "url": "/uploads/note.txt"}],
                          sender_identity="worker-id")
        # Test-only adjacent data, never loaded as a real identity or quota configuration.
        context = {
            "aliases": {"former-worker": "retired-id"},
            "retired": {"retired-id": "worker"},
            "roles": {"worker-id": "custom-reviewer"},
            "decisions": {"42": self.todo["uid"]},
            "quota": {"worker-id": {"paused_until": self.clock() + 60}},
        }
        (self.root / "context.json").write_text(json.dumps(context), encoding="utf8")
        self.effects.events.clear()

    def deliver(self, key):
        """Model a receipt-aware sink for sequential reconnects, not a production queue."""
        path = self.root / "receipts.json"
        receipts = json.loads(path.read_bytes()) if path.exists() else []
        if key in receipts:
            return False
        self.effects("wake", key)
        path.write_text(json.dumps(receipts + [key]), encoding="utf8")
        return True


@contextmanager
def synthetic_profile():
    clock = Clock()
    format_time = time.strftime
    ids = (uuid.UUID(int=n) for n in range(1, 100000))
    with (TemporaryDirectory() as tmp, patch("time.time", clock),
          patch("time.strftime", side_effect=lambda fmt, *args: format_time(fmt, *(args or (time.gmtime(clock()),)))),
          patch("uuid.uuid4", side_effect=ids)):
        root = Path(tmp) / "profile"
        root.mkdir()
        profile = Profile(root, clock)
        profile.seed()
        yield profile
