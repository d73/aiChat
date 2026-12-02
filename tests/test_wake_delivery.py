"""Exercise the delivery transaction against real isolated ledgers and spools."""

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from dchatroom.server.agents import AgentTrigger, take_trigger
from dchatroom.jobs.jobs import JobStore
from dchatroom.common.loop_guard_state import BurstLimit, GuardScope, LoopGuardStore, WakeResult
from dchatroom.common.rotation import RotationLimits
from dchatroom.server.store import MessageStore
from dchatroom.server.wake_delivery import WakeDelivery, WakeRecipient, WakeSource

FIRST = "1" * 32
SECOND = "2" * 32


class WakeDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.chat = MessageStore(self.root / "history.jsonl")
        self.jobs = JobStore(self.root / "jobs.json")
        self.registry = Mock()
        self.registry.is_known_identity.return_value = True
        self.registry.get_identity_snapshot.return_value = ({}, {FIRST, SECOND})
        self.spool = AgentTrigger(self.registry, self.root)
        self.deleted_channels = set()
        self.channel_scopes = set()
        self.directory = self.root / "wake_delivery"
        self.delivery = self.fresh_delivery()
        self.guard = LoopGuardStore(self.root / "guard.json", hop_limit=20)
        self.first = WakeRecipient(FIRST)
        self.second = WakeRecipient(SECOND)

    def source_lease(self, source):
        if source.job_id is not None:
            return self.jobs.lease_wake_source(
                source.job_id, source.scope.id, source.generation, source.message_id, source.uid,
            )
        return self.chat.lease_wake_source(
            source.message_id, source.uid, lambda name: name == source.scope.id,
            lambda: source.scope.id in self.deleted_channels,
        )

    def fresh_delivery(self):
        return WakeDelivery(self.directory, self.source_lease, self.spool,
                            scope_lease=self.scope_lease, known_scopes=self.known_scopes)

    def scope_lease(self, scope):
        if scope.kind == "job":
            return self.jobs.lease_wake_scope(scope.id)
        return self.chat.lease_wake_scope(scope.id, lambda: scope.id in self.deleted_channels)

    def known_scopes(self):
        yield from self.channel_scopes
        yield from (GuardScope("job", uid) for uid in self.jobs.wake_scope_ids())

    def source(self, channel="general", *, timestamp=None):
        message = self.chat.add("worker", "fixture only", channel=channel, timestamp=timestamp)
        scope = GuardScope("channel", channel)
        self.channel_scopes.add(scope)
        return WakeSource(scope, message["uid"], message["id"])

    def take(self, identity=FIRST):
        return take_trigger(self.root / "worker_queue.jsonl", identity)

    def ledger(self):
        self.assertEqual(len(list(self.directory.glob("*.json"))), 1)
        return json.loads(next(self.directory.glob("*.json")).read_text(encoding="utf-8"))["data"]

    def test_pending_intent_precedes_enqueue_and_reload_retries_immutable_fanout(self):
        source = self.source()
        with patch.object(self.spool, "accept_guarded_wake", side_effect=OSError), self.assertRaises(OSError):
            self.delivery.deliver(source, [self.first, self.second], self.guard)
        ledger = self.ledger()
        rows = ledger["events"][source.key]["recipients"]
        self.assertEqual({name: row["accepted"] for name, row in rows.items()}, {FIRST: False, SECOND: False})
        self.assertEqual(self.guard.snapshot(source.scope).hop_count, 1)
        retry_guard = Mock()
        result = self.fresh_delivery().deliver(source, [], retry_guard)
        self.assertEqual(result.status, "accepted")
        retry_guard.record_wake.assert_not_called()
        self.assertEqual(self.take(FIRST), {"kind": "mention", "channel": "general"})
        self.assertEqual(self.take(SECOND), {"kind": "mention", "channel": "general"})

    def test_partial_fanout_accepts_only_at_a_durable_queue_and_retries_the_rest(self):
        source = self.source()
        self.registry.is_known_identity.side_effect = lambda identity: identity == FIRST
        result = self.delivery.deliver(source, [self.first, self.second], self.guard)
        self.assertEqual((result.status, result.pending), ("pending", 1))
        self.assertIsNotNone(self.take(FIRST))
        self.assertIsNone(self.take(SECOND))
        self.registry.is_known_identity.side_effect = None
        self.fresh_delivery().maintain()
        self.assertIsNone(self.take(FIRST))
        self.assertIsNotNone(self.take(SECOND))
        self.assertEqual(self.guard.snapshot(source.scope).hop_count, 1)

    def test_crash_after_enqueue_and_consumption_acknowledges_without_second_wake(self):
        source = self.source()
        save = self.delivery._save

        def crash_when_acknowledging(path, data):
            if data["events"][source.key]["recipients"][FIRST]["accepted"]:
                raise OSError("fixture crash")
            save(path, data)

        with (
            patch.object(self.delivery, "_save", side_effect=crash_when_acknowledging),
            self.assertRaisesRegex(OSError, "fixture crash"),
        ):
            self.delivery.deliver(source, [self.first], self.guard)
        self.assertFalse(self.ledger()["events"][source.key]["recipients"][FIRST]["accepted"])
        self.assertIsNotNone(self.take())
        self.assertIsNone(self.take())
        self.spool = AgentTrigger(self.registry, self.root)
        self.fresh_delivery().maintain()
        self.assertTrue(self.ledger()["events"][source.key]["recipients"][FIRST]["accepted"])
        self.assertIsNone(self.take())

    def test_failed_intent_commit_leaves_guard_and_spool_untouched(self):
        source = self.source()
        with patch.object(self.delivery, "_save", side_effect=OSError("fixture disk failure")), self.assertRaises(OSError):
            self.delivery.deliver(source, [self.first], self.guard)
        self.assertEqual(self.guard.snapshot(source.scope).hop_count, 0)
        self.assertIsNone(self.take())
        self.assertEqual(self.fresh_delivery().deliver(source, [self.first], self.guard).status, "accepted")
        self.assertEqual(self.guard.snapshot(source.scope).hop_count, 1)

    def test_concurrent_duplicates_charge_all_recipients_once(self):
        source = self.source()
        with (
            patch.object(self.guard, "record_wake", wraps=self.guard.record_wake) as admit,
            ThreadPoolExecutor(max_workers=8) as pool,
        ):
            results = list(pool.map(lambda _: self.delivery.deliver(source, [self.first, self.second], self.guard),
                                    range(20)))
        self.assertTrue(all(result.status == "accepted" for result in results))
        admit.assert_called_once()
        self.assertEqual(admit.call_args.kwargs["recipient_count"], 2)
        self.assertEqual(self.guard.snapshot(source.scope).hop_count, 1)
        for identity in (FIRST, SECOND):
            self.assertIsNotNone(self.take(identity))
            self.assertIsNone(self.take(identity))

    def test_denial_leaves_no_receipt_and_can_retry(self):
        source = self.source()
        guard = LoopGuardStore(self.root / "bursts.json", hop_limit=20, burst_limit=BurstLimit(1, 1.0))
        result = self.delivery.deliver(source, [self.first, self.second], guard)
        self.assertEqual(result.decision.result, WakeResult.BURST_BLOCKED)
        self.assertFalse(self.directory.exists())
        self.assertIsNone(self.take())
        self.assertEqual(self.delivery.deliver(source, [self.first], self.guard).status, "accepted")

    def test_non_durable_source_and_name_based_recipient_cannot_be_admitted(self):
        with patch.object(self.chat, "_persist_added_message", side_effect=OSError):
            source = self.source()
        with self.assertRaises(ValueError):
            WakeRecipient("codex")
        self.assertEqual(self.delivery.deliver(source, [self.first], self.guard).status, "unavailable")
        self.assertFalse(self.directory.exists())
        self.assertIsNone(self.take())
        self.chat.flush_bulk()
        self.chat = MessageStore(self.root / "history.jsonl")
        self.assertEqual(self.delivery.deliver(source, [self.first], self.guard).status, "accepted")

    def test_bulk_source_cannot_be_admitted_until_the_log_is_flushed(self):
        message = self.chat.add("fixture", "bulk fixture", _bulk=True)
        source = WakeSource(GuardScope("channel", "general"), message["uid"], message["id"])
        self.assertEqual(self.delivery.deliver(source, [self.first], self.guard).status, "unavailable")
        self.assertIsNone(self.take())
        self.chat.flush_bulk()
        self.assertEqual(self.delivery.deliver(source, [self.first], self.guard).status, "accepted")

    def test_old_live_source_survives_maintenance_and_loss_of_short_guard_state(self):
        source = self.source(timestamp=100)
        self.delivery.deliver(source, [self.first], self.guard)
        self.assertIsNotNone(self.take())
        self.fresh_delivery().maintain()
        retry_guard = Mock()
        self.assertEqual(self.fresh_delivery().deliver(source, [self.first], retry_guard).status, "accepted")
        retry_guard.record_wake.assert_not_called()
        self.assertIsNone(self.take())

    def test_archived_source_persists_cutoff_before_reclaim_and_compacts_on_retry(self):
        source = self.source(timestamp=100)
        self.delivery.deliver(source, [self.first], self.guard)
        self.assertIsNotNone(self.take())
        self.chat.rotate(RotationLimits(), now=10_000_000)
        original = self.spool.reclaim_guarded_wake
        with (patch.object(self.delivery, "_save", side_effect=OSError("cutoff write failed")),
              patch.object(self.spool, "reclaim_guarded_wake") as reclaim):
            self.delivery.maintain()
            reclaim.assert_not_called()
        self.assertIn(source.key, self.ledger()["events"])

        def crash_after_cutoff(*args):
            self.assertIn(source.key, self.ledger()["events"])
            self.assertEqual(self.ledger()["cutoff"], source.message_id)
            raise OSError("fixture cutoff crash")

        with patch.object(self.spool, "reclaim_guarded_wake", side_effect=crash_after_cutoff):
            self.delivery.maintain()
        self.assertEqual(len(list(self.root.glob("identity_triggers/*/*.delivered"))), 1)
        self.chat = MessageStore(self.root / "history.jsonl")
        with patch.object(self.spool, "reclaim_guarded_wake", wraps=original) as reclaim:
            self.fresh_delivery().maintain()
            reclaim.assert_called_once()
        self.assertEqual(self.ledger()["cutoff"], source.message_id)
        self.assertEqual(self.ledger()["events"], {})
        self.assertEqual(list(self.root.glob("identity_triggers/*/*.delivered")), [])
        self.assertEqual(self.fresh_delivery().deliver(source, [self.first], self.guard).status, "retired")

    def test_younger_archive_cannot_jump_over_earlier_pending_wake(self):
        earlier = self.source(timestamp=10_000_000)
        later = self.source(timestamp=100)
        with patch.object(self.spool, "accept_guarded_wake", return_value=False):
            self.assertEqual(self.delivery.deliver(earlier, [self.first], self.guard).status, "pending")
        self.delivery.deliver(later, [self.second], self.guard)
        self.assertIsNotNone(self.take(SECOND))

        self.chat.rotate(RotationLimits(), now=10_000_000)
        self.fresh_delivery().maintain()
        self.assertEqual(self.ledger()["cutoff"], -1)
        self.assertIn(later.key, self.ledger()["events"])
        self.assertIsNotNone(self.take(FIRST))
        self.assertEqual(self.delivery.deliver(later, [self.second], self.guard).status, "retired")
        self.assertIsNone(self.take(SECOND))

        self.chat.rotate(RotationLimits(), now=20_000_000)
        self.fresh_delivery().maintain()
        self.assertEqual(self.ledger()["cutoff"], later.message_id)
        self.assertEqual(self.ledger()["events"], {})

    def test_channel_deletion_cancels_pending_and_missing_source_alone_keeps_receipt(self):
        source = self.source("project")
        self.delivery.deliver(source, [self.first], self.guard)
        self.chat.delete_channel("project")
        self.delivery.maintain()
        self.assertIn(source.key, self.ledger()["events"])
        self.deleted_channels.add("project")
        self.delivery.maintain()
        self.assertEqual(list(self.directory.glob("*.json")), [])
        self.assertIsNone(self.take())
        self.assertEqual(self.delivery.deliver(source, [self.first], self.guard).status, "retired")

    def make_job_source(self, job):
        context = self.jobs.get_guard_context(job["id"])
        message = self.jobs.add_message(job["id"], "worker", "thread fixture")
        return WakeSource(GuardScope("job", job["uid"]), message["uid"], message["id"],
                          job["id"], context.generation)

    def transition(self, job, event):
        return self.jobs.transition_job(
            job["id"], event, actor="operator", actor_kind="human",
            expected_uid=job["uid"], expected_version=job["lifecycle"]["version"], operation_id=event,
        )

    def reopen(self, job):
        scope = {"expected_uid": job["uid"], "expected_version": job["lifecycle"]["version"]}
        request = self.jobs.request_reopen(job["id"], requester="operator", reason="fixture", **scope)["request"]
        return self.jobs.decide_reopen(job["id"], request["id"], actor="operator", role="owner",
                                       decision="approve", **scope)["job"]

    def test_close_and_reopen_reject_old_and_relabelled_generations(self):
        job = self.transition(self.jobs.create("fixture", "details", "general", "operator"), "start")
        old = self.make_job_source(job)
        with patch.object(self.spool, "accept_guarded_wake", return_value=False):
            self.assertEqual(self.delivery.deliver(old, [self.first], self.guard).status, "pending")
        reopened = self.reopen(self.transition(job, "complete"))
        self.jobs = JobStore(self.root / "jobs.json")
        fresh = self.make_job_source(reopened)
        self.assertIsNotNone(fresh.generation)
        self.fresh_delivery().maintain()
        self.assertEqual(self.ledger()["cutoff"], old.message_id)
        self.assertEqual(self.ledger()["events"], {})
        self.assertEqual(self.delivery.deliver(old, [self.first], self.guard).status, "retired")
        relabelled = WakeSource(old.scope, old.uid, old.message_id, old.job_id, fresh.generation)
        self.assertEqual(self.delivery.deliver(relabelled, [self.first], self.guard).status, "retired")
        self.assertEqual(self.delivery.deliver(fresh, [self.first], self.guard).status, "accepted")
        self.assertEqual(self.take()["job_id"], job["id"])
        self.assertIsNone(self.take())

    def test_removed_job_ledger_is_deleted_after_reclaim(self):
        job = self.transition(self.jobs.create("fixture", "details", "general", "operator"), "start")
        source = self.make_job_source(job)
        self.delivery.deliver(source, [self.first], self.guard)
        self.transition(job, "complete")
        self.jobs.delete(job["id"])
        self.fresh_delivery().maintain()
        self.assertEqual(list(self.directory.glob("*.json")), [])
        self.assertIsNone(self.take())
        self.assertEqual(self.delivery.deliver(source, [self.first], self.guard).status, "retired")

    def test_job_close_cannot_commit_inside_generation_lease(self):
        job = self.transition(self.jobs.create("fixture", "details", "general", "operator"), "start")
        source = self.make_job_source(job)
        started, released = threading.Event(), threading.Event()
        original = self.spool.accept_guarded_wake

        def publish(*args, **kwargs):
            started.set()
            if not released.wait(5):
                raise AssertionError("test did not release publication")
            return original(*args, **kwargs)

        with patch.object(self.spool, "accept_guarded_wake", side_effect=publish), ThreadPoolExecutor(2) as pool:
            send = pool.submit(self.delivery.deliver, source, [self.first], self.guard)
            try:
                self.assertTrue(started.wait(5))
                close = pool.submit(self.transition, job, "complete")
                with self.assertRaises(TimeoutError):
                    close.result(timeout=.05)
            finally:
                released.set()
            self.assertEqual(send.result(timeout=5).status, "accepted")
            self.assertEqual(close.result(timeout=5)["lifecycle"]["core_id"], "core.closed")

    def test_corrupt_ledger_rebases_once_and_only_newer_sources_can_wake(self):
        old = self.source()
        with patch.object(self.spool, "accept_guarded_wake", return_value=False):
            self.assertEqual(self.delivery.deliver(old, [self.first], self.guard).status, "pending")
        path = next(self.directory.glob("*.json"))
        data = json.loads(path.read_text(encoding="utf-8"))
        data["data"]["cutoff"] = 20  # valid JSON with a checksum mismatch
        raw = json.dumps(data).encode("utf-8")
        path.write_bytes(raw)
        high = self.source()
        with self.assertLogs("dchatroom.server.wake_delivery") as logs:
            self.fresh_delivery().maintain()
        self.assertTrue(any("discarded pending events: 1" in row for row in logs.output))
        self.assertEqual(path.with_suffix(".corrupt").read_bytes(), raw)
        self.assertEqual(self.ledger()["cutoff"], high.message_id)
        self.assertEqual(self.ledger()["events"], {})
        self.assertEqual(self.fresh_delivery().deliver(old, [self.first], self.guard).status, "retired")
        self.assertEqual(self.fresh_delivery().deliver(high, [self.first], self.guard).status, "retired")
        self.assertIsNone(self.take(FIRST))
        fresh = self.source()
        self.assertEqual(self.fresh_delivery().deliver(fresh, [self.first], self.guard).status, "accepted")
        self.assertIsNotNone(self.take(FIRST))
        self.assertIsNone(self.take(FIRST))

        path.write_bytes(b"unreadable again")
        self.fresh_delivery().maintain()
        self.assertEqual(len(list(self.directory.glob("*.corrupt"))), 1)
        self.assertEqual(path.with_suffix(".corrupt").read_bytes(), raw)
        self.assertEqual(self.ledger()["cutoff"], fresh.message_id)

    def test_live_delivery_can_recover_corruption_and_publish_the_triggering_wake_once(self):
        old = self.source()
        with patch.object(self.spool, "accept_guarded_wake", return_value=False):
            self.assertEqual(self.delivery.deliver(old, [self.first], self.guard).status, "pending")
        path = next(self.directory.glob("*.json"))
        path.write_bytes(b"unreadable fixture")

        incoming = self.source()
        self.assertEqual(self.fresh_delivery().deliver(incoming, [self.first], self.guard).status, "accepted")
        self.assertEqual(self.ledger()["cutoff"], incoming.message_id - 1)
        self.assertEqual(list(self.ledger()["events"]), [incoming.key])
        self.assertEqual(path.with_suffix(".corrupt").read_bytes(), b"unreadable fixture")
        self.assertIsNotNone(self.take(FIRST))
        retry_guard = Mock()
        retry = self.fresh_delivery()
        self.assertEqual(retry.deliver(incoming, [], retry_guard).status, "accepted")
        self.assertEqual(retry.deliver(old, [self.first], retry_guard).status, "retired")
        retry_guard.record_wake.assert_not_called()
        self.assertIsNone(self.take(FIRST))

    def test_invalid_trigger_cannot_lower_the_corrupt_ledger_cutoff(self):
        old = self.source()
        self.delivery.deliver(old, [self.first], self.guard)
        self.assertIsNotNone(self.take(FIRST))
        next(self.directory.glob("*.json")).write_bytes(b"unreadable fixture")
        high = self.source()
        wrong_uid = WakeSource(old.scope, "unrelated-source", old.message_id)

        recovery = self.fresh_delivery()
        self.assertEqual(recovery.deliver(wrong_uid, [self.first], self.guard).status, "retired")
        self.assertEqual(self.ledger()["cutoff"], high.message_id)
        self.assertEqual(recovery.deliver(high, [self.first], self.guard).status, "retired")
        self.assertIsNone(self.take(FIRST))

    def test_corrupt_ledger_defers_rebuilding_until_source_high_water_is_authoritative(self):
        source = self.source()
        self.delivery.deliver(source, [self.first], self.guard)
        self.assertIsNotNone(self.take(FIRST))
        path = next(self.directory.glob("*.json"))
        path.write_bytes(b"unreadable fixture")
        self.chat.add("fixture", "bulk not persisted", _bulk=True)
        delivery = self.fresh_delivery()
        with self.assertLogs("dchatroom.server.wake_delivery") as logs:
            delivery.maintain()
        self.assertTrue(any("recovery deferred" in row for row in logs.output))
        self.assertFalse(path.exists())
        self.assertTrue(path.with_suffix(".corrupt").is_file())
        self.assertEqual(delivery.deliver(source, [self.first], self.guard).status, "deferred")
        self.assertIsNone(self.take(FIRST))

        self.chat.flush_bulk()
        delivery.maintain()
        fresh = self.source()
        self.assertEqual(delivery.deliver(fresh, [self.first], self.guard).status, "accepted")
        self.assertIsNotNone(self.take(FIRST))
        self.assertIsNone(self.take(FIRST))

    def test_guard_capacity_delivers_without_charging_and_warns_once(self):
        guard = LoopGuardStore(self.root / "capacity.json", hop_limit=1)
        occupied = GuardScope("channel", "occupied")
        guard.record_wake(occupied, "first", 0)
        self.assertEqual(guard.record_wake(occupied, "trip", 1).result, WakeResult.TRIPPED)
        first, second = self.source(), self.source()
        with patch("dchatroom.common.loop_guard_state._SCOPE_LIMIT", 1), self.assertLogs("dchatroom.server.wake_delivery") as logs:
            for source in (first, second):
                result = self.delivery.deliver(source, [self.first], guard)
                self.assertEqual((result.status, result.decision.result), ("accepted", WakeResult.CAPACITY))
        self.assertEqual(sum("at capacity" in row for row in logs.output), 1)
        self.assertEqual(guard.snapshot(first.scope).hop_count, 0)
        self.assertIsNotNone(self.take())
        self.assertIsNotNone(self.take())
        self.assertIsNone(self.take())
        retry_guard = Mock()
        self.assertEqual(self.fresh_delivery().deliver(first, [], retry_guard).status, "accepted")
        retry_guard.record_wake.assert_not_called()
        self.assertIsNone(self.take())

    def test_ordinary_coalescing_preserves_guarded_entry_and_retirement_preserves_proof(self):
        self.spool.trigger_sync("worker", channel="general", identity_id=FIRST)
        self.spool.trigger_sync("worker", channel="general", identity_id=FIRST)
        source = self.source()
        self.delivery.deliver(source, [self.first], self.guard)
        self.assertIsNotNone(self.take())  # the two ordinary wakes are coalesced
        self.assertIsNotNone(self.take())  # the guarded wake retains its own proof
        self.assertIsNone(self.take())
        pending = self.source()
        self.delivery.deliver(pending, [self.first], self.guard)
        self.registry.get_identity_snapshot.return_value = ({}, {SECOND})
        self.spool.prune_identity_triggers({FIRST})
        self.assertIsNone(self.take())
        self.assertEqual(len(list(self.root.glob("identity_triggers/*/*.delivered"))), 2)
