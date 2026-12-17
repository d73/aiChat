"""Recipient ranking for quota-pause handoff."""

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from aichat.jobs.job_service import select_quota_handoff_worker
from aichat.jobs.jobs import AssignmentConflict, JobStore, WaitPermissionError
from aichat.server.agents import _spool_trigger, take_trigger
from aichat.server.mcp_bridge import StatusPresence
from aichat.server.quota_reports import QuotaProducers


class TestQuotaHandoffRanking(unittest.TestCase):
    def select(self, statuses, *, excluded=(), paused=(), subtypes=None):
        registrations = {
            name: {"identity_id": f"id-{name}", "state": "active"} for name in statuses
        }
        snapshots = []

        def capture(names):
            snapshots.append(set(names))
            return {name: statuses[name] for name in names}

        result = select_quota_handoff_worker(
            registrations, required_subtype="builder",
            subtype_for=lambda name, _identity: (subtypes or {}).get(name, "builder"),
            excluded=excluded, is_paused=lambda identity: identity in paused,
            capture_presence=capture,
        )
        self.assertEqual(len(snapshots), 1)
        return result

    def test_longest_raw_idle_then_registered_name(self):
        result = self.select({
            "alpha": StatusPresence(True, False, idle_seconds=90),
            "Zulu": StatusPresence(True, False, idle_seconds=120),
        })
        self.assertEqual(result["name"], "Zulu")
        result = self.select({
            "alpha": StatusPresence(True, False, idle_seconds=120),
            "Zulu": StatusPresence(True, False, idle_seconds=120),
        })
        self.assertEqual(result["name"], "alpha")

    def test_unavailable_unknown_paused_and_unqualified_are_excluded(self):
        idle = StatusPresence(True, False, idle_seconds=120)
        result = self.select({
            "busy": StatusPresence(True, True, idle_seconds=200),
            "offline": StatusPresence(False),
            "unknown": StatusPresence(True),
            "waiting": StatusPresence(True, False, True, 200),
            "paused": idle, "qa": idle, "reserved": idle, "builder": idle,
        }, excluded={"id-reserved"}, paused={"id-paused"}, subtypes={"qa": "qa"})
        self.assertEqual(result["name"], "builder")
        self.assertIsNone(self.select({"unknown": StatusPresence(True)}))

class TestQuotaHandoffPolicy(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "jobs.json"
        self.jobs = JobStore(str(self.path), known_handoff_identity=lambda identity: identity == "reviewer-id")
        self.leader = {"identity_id": "leader-id", "name": "leader"}
        self.worker = {"identity_id": "worker-id", "name": "worker"}
        self.policy = {
            "worker_subtype": "builder", "review_revision": None,
            "lead": "reviewer-id", "security": None, "qa": None, "excluded": [],
        }
        self.job = self.jobs.assign(
            None, channel="general", assigned_by="leader", assigned_by_identity_id="leader-id",
            assignee_identity_id="worker-id", assignee_name="worker", instructions="Read the checkpoint.",
            title="Fixture", spec=None,
        )
        self.assignment_id = self.job["assignment"]["assignment_id"]

    def update(self, version, **authority):
        return self.jobs.update_handoff_policy(
            self.job["id"], self.job["uid"], version, self.policy,
            expected_assignment_id=self.assignment_id, **authority,
        )

    def test_missing_policy_and_worker_denial(self):
        self.assertNotIn("handoff_policy", self.job)
        with self.assertRaises(WaitPermissionError):
            self.update(0, actor=self.worker, is_leader=lambda _actor: True)
        self.assertNotIn("handoff_policy", self.jobs.get(self.job["id"]))

    def test_revision_binding_and_persistence(self):
        result = self.update(0, actor=self.leader, is_leader=lambda _actor: True)
        policy = {**self.policy, "assignment_id": self.assignment_id, "version": 1}
        self.assertEqual(result["handoff_policy"], policy)
        with self.assertRaises(AssignmentConflict):
            self.update(0, is_operator=True)
        reopened = JobStore(str(self.path))
        self.assertEqual(reopened.get(self.job["id"])["handoff_policy"], policy)
        with self.assertRaises(AssignmentConflict):
            self.jobs.update_handoff_policy(
                self.job["id"], self.job["uid"], 1, self.policy,
                expected_assignment_id="stale", is_operator=True,
            )

class TestQuotaTransitions(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "private" / "quota-producers").mkdir(parents=True)
        self.clock = 0
        self.grace = 10
        self.recipient_available = True
        self.producers = self.open_producers()
        token_path = self.producers.provision("owner", "owner-id", 1, "session")
        self.token = token_path.read_text(encoding="utf-8").strip().split("=", 1)[1]
        self.owner = {"name": "owner", "identity_id": "owner-id"}
        self.recipient = {"name": "candidate", "identity_id": "candidate-id"}
        self.fallback = {"name": "architect", "identity_id": "architect-id"}
        self.policy = {
            "worker_subtype": "builder", "review_revision": None,
            "lead": None, "security": None, "qa": None, "excluded": [],
        }
        self.jobs = self.open_jobs()
        self.job = self.active_job()

    def open_producers(self):
        return QuotaProducers(self.root, current_registration=lambda *_: True,
                              isolated=lambda *_: True, clock=lambda: self.clock, generation_verified=lambda *_: True)

    def open_jobs(self):
        jobs = JobStore(str(self.root / "jobs.json"))
        jobs.configure_quota_handoffs(
            self.producers, grace=lambda: self.grace, clock=lambda: self.clock,
            select=lambda _job, excluded: self.recipient
            if self.recipient_available and self.recipient["identity_id"] not in excluded else None,
            accept_recipient=lambda _job, _offer, excluded: self.recipient_available and
            self.recipient["identity_id"] not in excluded,
            fallback=lambda _job: {**self.fallback, "episode": self.producers.pause("leader-id")["episode"]}
            if self.producers.pause("leader-id") else None,
        )
        return jobs

    def active_job(self, policy=True):
        job = self.jobs.assign(
            None, channel="general", assigned_by="leader", assigned_by_identity_id="leader-id",
            assignee_identity_id="owner-id", assignee_name="owner", instructions="Resume the checkpoint.",
            title="Fixture", spec=None, handoff_policy=self.policy if policy else None,
            authorize_policy=lambda: True,
        )
        return self.jobs.accept(job["id"], job["assignment"]["assignment_id"],
                                assignee_identity_id="owner-id", channel="general")

    def payload(self, seq=1, state="quota_paused", retry_at=None):
        return {"version": 1, "agent": "owner", "session": "session", "seq": seq,
                "state": state, "reason": "quota" if state == "quota_paused" else None,
                "retry_at": retry_at}

    def event(self, seq=1, state="quota_paused", retry_at=None):
        return self.producers.apply(self.token, self.payload(seq, state, retry_at))

    def tick(self, minutes, job=None):
        self.clock = minutes * 60
        self.jobs.reconcile_quota_pauses(self.clock)
        return self.jobs.get((job or self.job)["id"])

    def accept(self, offer):
        return self.jobs.accept(self.job["id"], offer["assignment_id"],
                                assignee_identity_id=self.recipient["identity_id"], channel="general")

    def test_managed_handoff_without_file_provisioning(self):
        import hashlib
        import secrets
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            self.producers = QuotaProducers(directory, current_registration=lambda *_: True,
                                            isolated=lambda *_: False, clock=lambda: self.clock)
            self.jobs = self.open_jobs()
            registration = dict(name="owner", identity_id="owner-id", epoch=1, state="active")
            token = secrets.token_hex(32)
            proof = dict(identity="owner-id", generation="a"*32, digest=hashlib.sha256(token.encode()).hexdigest())
            bind = self.producers.bind_managed
            self.assertFalse(bind(registration, dict(proof, identity="other")))
            self.assertFalse(bind(dict(registration, state="pending"), proof))
            self.assertTrue(bind(registration, proof))
            self.assertFalse(list(Path(directory).rglob("*.env")))
            self.assertNotIn(token, (Path(directory) / "private" / "quota-bindings.json").read_text())
            payload = dict(self.payload(), session=proof["generation"], agent="owner-id")
            apply = self.producers.apply
            self.assertEqual(apply(token, dict(payload, agent="leader-id"))[0], "denied")
            self.assertEqual(apply(token, dict(payload, session="b"*32))[0], "denied")
            self.assertEqual(apply(token, payload), ("accepted", 1))
            self.assertEqual(apply(token, payload), ("duplicate", 1))
            self.assertTrue(self.tick(0)["quota_pause_card"])
            self.clock = 31
            self.assertFalse(self.producers.recognizes(token))
            self.assertTrue(self.producers.pause("owner-id"))
            self.assertTrue(bind(registration, proof))
            offer = self.tick(10)["quota_offer"]
            self.assertEqual(self.accept(offer)["assignee"], "candidate")
            replacement = secrets.token_hex(32)
            newer = dict(proof, generation="b"*32, digest=hashlib.sha256(replacement.encode()).hexdigest())
            self.assertTrue(bind(registration, newer))
            self.assertFalse(self.producers.recognizes(token))
            self.assertFalse(bind(registration, proof))
            self.assertTrue(self.producers.pause("owner-id"))
            recovery = dict(self.payload(1, "recovered"), agent="owner-id", session=newer["generation"])
            self.assertEqual(apply(replacement, recovery), ("accepted", 1))
            self.assertIsNone(self.producers.pause("owner-id"))
            self.assertEqual(self.tick(11)["assignee"], "candidate")
            self.assertFalse(bind(registration, proof))
            self.assertTrue(bind(registration, newer))
            self.producers.retire({"owner-id"})
            self.assertFalse(self.producers.recognizes(replacement))
            self.assertNotIn("owner-id", self.producers._leases)

    def test_early_recovery(self):
        self.event()
        self.tick(9)
        self.event(2, "recovered")
        result = self.tick(10)
        self.assertEqual(result["assignee"], "owner")
        self.assertFalse(result.get("quota_pause_card"))
        self.assertNotIn("quota_offer", result)

    def test_timer_restart_and_parallel_ticks(self):
        self.event()
        original = self.tick(0)["quota_pause_card"]
        self.clock = 4 * 60
        self.assertEqual(self.event(), ("duplicate", 1))
        self.producers = self.open_producers()
        self.jobs = self.open_jobs()
        self.tick(8)
        self.assertEqual(self.event(), ("duplicate", 1))
        self.clock = 10 * 60
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(self.jobs.reconcile_quota_pauses, self.clock) for _ in range(2)]
            for call in calls:
                call.result(timeout=5)
        deliveries = self.jobs.pending_assignment_deliveries()
        self.assertEqual(len(deliveries), 1)
        offer = self.jobs.get(self.job["id"])["quota_offer"]
        self.clock = 11 * 60
        result = self.accept(offer)
        self.assertEqual(result["assignee"], "candidate")
        self.assertEqual(result["quota_pause_card"]["episode"], original["episode"])
        self.assertEqual(self.accept(offer)["assignment"], result["assignment"])
        self.assertEqual(sum(item["event"] == "quota_handoff" for item in result["lifecycle_events"]), 1)

    def test_retry_time_does_not_recover(self):
        self.event(retry_at="2026-12-13T12:03:00Z")
        result = self.tick(3)
        self.assertEqual(result["quota_pause_card"]["deadline"], 600)
        self.assertNotIn("quota_offer", result)

    def test_grace_shortening_and_extension(self):
        self.event()
        card = self.tick(0)["quota_pause_card"]
        self.grace = 30
        self.assertNotIn("quota_offer", self.tick(10))
        self.assertEqual(self.tick(10)["quota_pause_card"]["deadline"], 1800)
        self.grace = 5
        result = self.tick(10)
        self.assertIn("quota_offer", result)
        self.assertEqual(result["quota_pause_card"]["episode"], card["episode"])

    def test_manual_only_and_no_rollback_after_recovery(self):
        self.event()
        self.assertIn("quota_offer", self.tick(10))
        self.grace = 0
        result = self.tick(15)
        self.assertNotIn("quota_offer", result)
        episode = result["quota_pause_card"]["episode"]
        with self.assertRaises(WaitPermissionError):
            self.jobs.quota_handoff_action(self.job["id"], episode, "handoff", self.clock, actor=self.owner)
        offered = self.jobs.quota_handoff_action(
            self.job["id"], episode, "handoff", self.clock, is_operator=True,
        )["quota_offer"]
        self.accept(offered)
        self.event(2, "recovered")
        self.assertEqual(self.tick(17)["assignee"], "candidate")

    def test_no_recipient_preserves_owner_then_retries(self):
        self.event()
        self.recipient_available = False
        result = self.tick(10)
        self.assertEqual(result["assignee"], "owner")
        self.assertNotIn("quota_offer", result)
        self.recipient_available = True
        self.assertIn("quota_offer", self.tick(12))

    def test_pending_recovery_and_policy_edit_reject_stale_acceptance(self):
        self.event()
        offer = self.tick(10)["quota_offer"]
        self.jobs.update_handoff_policy(
            self.job["id"], self.job["uid"], 1, {**self.policy, "review_revision": "a" * 40},
            expected_assignment_id=self.job["assignment"]["assignment_id"], is_operator=True,
        )
        with self.assertRaises(AssignmentConflict):
            self.accept(offer)
        offer = self.tick(10)["quota_offer"]
        self.event(2, "recovered")
        with self.assertRaises(AssignmentConflict):
            self.accept(offer)
        result = self.tick(12)
        self.assertEqual(result["assignee"], "owner")
        self.assertNotIn("quota_offer", result)

    def test_parallel_jobs_cannot_reserve_same_worker(self):
        other = self.active_job()
        self.event()
        with self.assertRaises(AssignmentConflict):
            self.active_job()
        self.assertIn("quota_offer", self.tick(10))
        self.assertNotIn("quota_offer", self.tick(10, other))
        self.assertEqual(len(self.jobs.pending_assignment_deliveries()), 1)

    def test_leader_fallback_revokes_at_recovery_even_at_zero_grace(self):
        self.grace = 0
        path = self.producers.provision("leader", "leader-id", 1, "leader-session")
        token = path.read_text(encoding="utf-8").strip().split("=", 1)[1]
        body = {**self.payload(), "agent": "leader", "session": "leader-session"}
        self.producers.apply(token, body)
        job = self.jobs.get(self.job["id"])
        episode = job["quota_fallback"]["episode"]
        version = job["lifecycle"]["version"]
        changed = self.jobs.update_waiting_on(
            job["id"], "other", agent=self.fallback, quota_episode=episode, expected_version=version,
        )
        self.assertEqual(changed["waiting_on_events"][-1]["reason"], "Assigning leader quota pause")
        self.producers.apply(token, {**body, "seq": 2, "state": "recovered", "reason": None})
        with self.assertRaises(WaitPermissionError):
            self.jobs.update_waiting_on(job["id"], None, agent=self.fallback,
                                        quota_episode=episode, expected_version=version)

    def test_revocation_between_reservation_and_acceptance(self):
        self.event()
        offer = self.tick(10)["quota_offer"]
        self.recipient_available = False
        with self.assertRaises(AssignmentConflict):
            self.accept(offer)
        self.assertEqual(self.jobs.get(self.job["id"])["assignee"], "owner")

    def test_reader_preserves_spool_and_fences_transferred_owner(self):
        queue = self.root / "owner_queue.jsonl"
        wakes = self.root / "identity_triggers" / "owner-id"
        _spool_trigger(wakes, {"job_id": self.job["id"], "kind": "mention", "text": "pending"})
        self.event()
        self.assertIsNone(take_trigger(queue, "owner-id"))
        self.assertEqual(len(list(wakes.glob("*.json"))), 1)
        offer = self.tick(10)["quota_offer"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            reader = pool.submit(take_trigger, queue, "owner-id")
            accept = pool.submit(self.accept, offer)
            self.assertIsNone(reader.result(timeout=5))
            self.assertEqual(accept.result(timeout=5)["assignee"], "candidate")
        self.producers = self.open_producers()
        self.event(2, "recovered")
        self.assertIsNone(take_trigger(queue, "owner-id"))
        self.assertEqual(len(list(wakes.glob("*.json"))), 0)

    def test_reader_releases_only_once_after_verified_restart_recovery(self):
        queue = self.root / "owner_queue.jsonl"
        wakes = self.root / "identity_triggers" / "owner-id"
        _spool_trigger(wakes, {"job_id": self.job["id"], "kind": "mention", "text": "pending"})
        self.event()
        self.producers = self.open_producers()
        self.assertIsNone(take_trigger(queue, "owner-id"))
        self.event(2, "recovered")
        self.assertEqual(take_trigger(queue, "owner-id")["text"], "pending")
        self.assertIsNone(take_trigger(queue, "owner-id"))
    def test_concurrent_manual_action_and_timer_reserve_once(self):
        self.event()
        episode = self.tick(0)["quota_pause_card"]["episode"]
        self.clock = 600
        with ThreadPoolExecutor(max_workers=2) as pool:
            manual = pool.submit(self.jobs.quota_handoff_action, self.job["id"], episode,
                                 "handoff", self.clock, is_operator=True)
            timer = pool.submit(self.jobs.reconcile_quota_pauses, self.clock)
            manual.result(timeout=5)
            timer.result(timeout=5)
        self.assertEqual(len(self.jobs.pending_assignment_deliveries()), 1)
        offer = self.jobs.get(self.job["id"])["quota_offer"]
        self.assertEqual(self.accept(offer)["assignee"], "candidate")

    def test_unreadable_delivery_state_holds_existing_wake(self):
        queue = self.root / "owner_queue.jsonl"
        wakes = self.root / "identity_triggers" / "owner-id"
        _spool_trigger(wakes, {"job_id": self.job["id"], "kind": "mention", "text": "pending"})
        marker = self.root / "quota-wake-state.json"
        marker.write_text("invalid JSON", encoding="utf-8")
        self.assertIsNone(take_trigger(queue, "owner-id"))
        self.assertEqual(len(list(wakes.glob("*.json"))), 1)
