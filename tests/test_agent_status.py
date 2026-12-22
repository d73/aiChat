import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aichat.jobs.job_lifecycle import ACTIVE, TODO
from aichat.jobs.jobs import JobStore
from aichat.jobs.job_service import JobService
from aichat.server import app, mcp_bridge
from aichat.server.agent_status import USAGE, build_snapshot, resolve_targets
from aichat.server.store import MessageStore
from aichat.server.summaries import SummaryStore
from aichat.wrappers.managed import Managed


class PresenceTests(unittest.TestCase):
    def test_first_idle_report_and_repeated_heartbeats(self):
        name = "status-first-idle-fixture"
        self.addCleanup(mcp_bridge.purge_identity, name)
        now = 100
        with patch("aichat.server.presence.time", SimpleNamespace(monotonic=lambda: now)):
            snapshot = lambda: mcp_bridge.presence.capture_status_presence([name])[name]
            mcp_bridge.presence.start_registration_presence(name, activity_known=True)
            self.assertIsNone(snapshot().active)
            self.assertIsNone(snapshot().idle_seconds)

            mcp_bridge.presence.set_active(name, False)
            self.assertIs(snapshot().active, False)
            self.assertEqual(snapshot().idle_seconds, 0)
            for _ in range(60):
                now += 5
                mcp_bridge.presence.touch_presence(name)
                mcp_bridge.presence.set_active(name, False)
            self.assertEqual(snapshot().idle_seconds, 300)
            self.assertEqual(build_snapshot([name], {name: snapshot()}, [], "ops")[0],
                             f"{name} · Idle for 5 min")

            mcp_bridge.presence.set_active(name, True)
            self.assertIs(snapshot().active, True)
            self.assertIsNone(snapshot().idle_seconds)
            now += 1
            mcp_bridge.presence.set_active(name, False)
            self.assertEqual(snapshot().idle_seconds, 0)

            now += 2
            mcp_bridge.presence.start_registration_presence(name, activity_known=True)
            self.assertIsNone(snapshot().active)
            self.assertIsNone(snapshot().idle_seconds)
            now += 1
            mcp_bridge.presence.set_active(name, False)
            self.assertEqual(snapshot().idle_seconds, 0)

    def test_unknown_and_expired_presence_clear_idle_time(self):
        name = "status-presence-fixture"
        self.addCleanup(mcp_bridge.purge_identity, name)
        now = 100
        with patch("aichat.server.presence.time", SimpleNamespace(monotonic=lambda: now)):
            snapshot = lambda: mcp_bridge.presence.capture_status_presence([name])[name]
            mcp_bridge.presence.start_registration_presence(name, activity_known=False)
            mcp_bridge.presence.set_active(name, False)
            self.assertIsNone(snapshot().active)
            self.assertIsNone(snapshot().idle_seconds)
            mcp_bridge.presence.set_activity_known(name, True)
            mcp_bridge.presence.set_active(name, False)
            self.assertIs(snapshot().active, False)
            self.assertEqual(snapshot().idle_seconds, 0)

            now += 1
            mcp_bridge.presence.set_activity_known(name, False)
            self.assertIsNone(snapshot().active)
            self.assertIsNone(snapshot().idle_seconds)
            mcp_bridge.presence.set_active(name, False)
            self.assertIsNone(snapshot().idle_seconds)
            mcp_bridge.presence.set_activity_known(name, True)

            mcp_bridge.presence.set_active(name, True)
            self.assertIs(snapshot().active, True)
            now += mcp_bridge.ACTIVITY_TIMEOUT + 1
            self.assertFalse(mcp_bridge.presence.is_active(name))
            self.assertIsNone(snapshot().active)
            self.assertIsNone(snapshot().idle_seconds)

            mcp_bridge.presence.touch_presence(name)
            mcp_bridge.presence.set_active(name, False)
            now += 1
            mcp_bridge.presence.set_active(name, False)
            self.assertEqual(snapshot().idle_seconds, 1)
            now += mcp_bridge.PRESENCE_TIMEOUT
            self.assertFalse(snapshot().online)
            mcp_bridge.presence.touch_presence(name)
            self.assertIsNone(snapshot().active)
            self.assertIsNone(snapshot().idle_seconds)
            mcp_bridge.presence.set_active(name, False)
            self.assertEqual(snapshot().idle_seconds, 0)


class SnapshotTests(unittest.TestCase):
    def test_managed_working_detail_yields_to_job_blockers(self):
        session = Managed(None)
        session.state = dict(state="working", busy=True, activity="running_tests")
        session.observed = time.monotonic()
        working_label = session.label()
        states = dict.fromkeys(("waiting", "incoming", "stalled", "unassigned"),
                               mcp_bridge.StatusPresence(True, True))
        job = {"channel": "ops", "lifecycle": {"core_id": ACTIVE}}
        jobs = [
            dict(job, id=3, assignee="waiting", waiting_on="incoming"),
            dict(job, id=4, assignee="stalled", watchdog={"stalled": True}),
        ]

        status, wakes = build_snapshot(
            states, states, jobs, "ops", managed=dict.fromkeys(states, working_label),
        )

        self.assertEqual(status.splitlines(), [
            "waiting · Waiting on incoming · #3",
            "incoming · Action needed on #3",
            "stalled · Stalled · #4",
            f"unassigned · {working_label}",
        ])
        self.assertEqual(wakes, [])

    def test_blockers_outrank_work_and_job_details_use_visible_headers(self):
        def job(job_id, assignee, *, waiting_on=None, stalled=False, channel="ops"):
            return {
                "id": job_id, "assignee": assignee, "waiting_on": waiting_on,
                "channel": channel, "title": "Work item", "watchdog": {"stalled": stalled},
                "lifecycle": {"core_id": ACTIVE},
            }

        presence = mcp_bridge.StatusPresence
        states = {
            "offline": presence(False, active=True),
            "input": presence(True, True, needs_input=True),
            "waiting": presence(True, False, idle_seconds=2400),
            "incoming": presence(True, False),
            "stalled": presence(True),
            "working": presence(True, True),
            "unknown-owned": presence(True),
            "idle-owned": presence(True, False, idle_seconds=2400),
            "idle-unknown-start": presence(True, False),
            "busy": presence(True, True),
            "unknown": presence(True),
            "idle": presence(True, False),
            "recent": presence(True, False, idle_seconds=59),
            "long": presence(True, False, idle_seconds=725),
        }
        todo = job(7, "busy")
        todo["lifecycle"]["core_id"] = TODO
        jobs = [job(1, "offline"), job(2, "input", stalled=True),
                job(3, "waiting", waiting_on="incoming", channel="other"),
                job(4, "stalled", stalled=True), job(5, "working"), job(6, "unknown-owned"),
                job(8, "idle-owned", channel="elsewhere"), job(9, "idle-unknown-start"), todo]
        text, wakes = build_snapshot(states, states, jobs, "ops")
        self.assertEqual(text.splitlines(), [
            "offline · Offline",
            "input · Awaiting your input · Stalled · #2",
            "waiting · Waiting on incoming · #3 · #other",
            "incoming · Action needed on #3 · #other",
            "stalled · Stalled · #4",
            "working · Working on #5 · Work item",
            "unknown-owned · Status unavailable · #6",
            "idle-owned · Idle for 40 min · #8 · #elsewhere",
            "idle-unknown-start · Idle · #9",
            "busy · Working · details pending",
            "unknown · Status unavailable",
            "idle · Idle",
            "recent · Idle for <1 min",
            "long · Idle for 12 min",
        ])
        self.assertEqual(wakes, ["busy"])


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = MessageStore(str(root / "messages.jsonl"))
        self.jobs = JobStore(str(root / "jobs.json"))
        self.summaries = SummaryStore(str(root / "summaries.json"))
        self.summaries.write("ops", "Existing channel summary", "idle")
        self.changes = []
        self.store.on_message(self.changes.append)
        self.roster = {
            name: {"state": "active", "identity_id": f"fixture-{name}", "base": "codex"}
            for name in ("idle", "busy", "offline")
        }
        self.roster["pending"] = {"state": "pending", "identity_id": "pending", "base": "codex"}
        self.wake = AsyncMock()
        self.enterContext(patch.multiple(
            app, store=self.store, summaries=self.summaries, registry=Mock(get_all=lambda: self.roster),
            agents=Mock(is_available=lambda name: True, trigger=self.wake), config={"agents": {"codex": {}}},
            broadcast=AsyncMock(), router=Mock(), _unarchive_for_activity=Mock(return_value=False),
        ))
        self.enterContext(patch.object(
            app.app.state, "job_service", JobService(self.jobs, None, None, None), create=True,
        ))
        self.enterContext(patch.multiple(
            mcp_bridge, store=self.store, summaries=self.summaries, jobs=self.jobs, router=app.router,
        ))
        self.enterContext(patch.multiple(mcp_bridge.presence, **{
            "_last_seen": {}, "_activity": {}, "_activity_known": {}, "_activity_ts": {},
            "_reported_activity": {}, "_idle_since": {}, "_needs_input_ts": {},
        }))
        for name in ("idle", "busy", "pending"):
            mcp_bridge.presence.start_registration_presence(name, activity_known=True)
            mcp_bridge.presence.set_active(name, name != "idle")

    def test_bare_and_explicit_all_use_the_same_roster(self):
        configured = {"codex": {}, "claude": {}}
        for roster, expected in ((self.roster, ["busy", "idle", "offline"]),
                                 (None, ["claude", "codex"]), ({}, [])):
            for command in ("/status", " /STATUS\t \n", "/status @all"):
                with self.subTest(roster=roster, command=command):
                    self.assertEqual(resolve_targets(command, roster, configured), expected)

    async def test_explicit_status_is_scoped_and_bad_arguments_do_not_fan_out(self):
        for command, expected in (
            ("/status @missing", USAGE),
            ("/status @missing @all", USAGE),
            ("/status please @all", USAGE),
            ("/status `@busy`", USAGE),
            ("/status @idle @idle", "idle · Idle for <1 min"),
            ("/status @offline", "offline · Offline"),
            ("/status @pending", "pending · Status unavailable"),
        ):
            with self.subTest(command=command):
                request = self.store.add("Derek", command, channel="ops", sender_kind="human")
                await app._handle_new_message(request)
                reply = self.changes[-1]
                self.assertEqual((reply["text"], reply["type"], reply["channel"], reply["reply_to"]),
                                 (expected, "system", "ops", request["id"]))
        self.wake.assert_not_called()
        app.router.get_targets.assert_not_called()

    async def test_mcp_all_snapshots_once_and_only_busy_target_gets_prompt(self):
        worker = self.roster["busy"]
        with patch.object(mcp_bridge, "_resolve_tool_actor", return_value=("busy", worker, None)):
            result = mcp_bridge.chat_send("busy", "/status", channel="ops")
        self.assertIn("Sent", result)
        request = self.changes[-1]
        summary = self.summaries.get("ops")

        async def after_snapshot(*args, **kwargs):
            self.assertEqual(self.changes[-1]["reply_to"], request["id"])
            mcp_bridge.presence.set_active("busy", False)

        self.wake.side_effect = after_snapshot
        await app._handle_new_message(request)
        snapshot = self.changes[-1]
        self.assertEqual(snapshot["text"].splitlines(), [
            "busy · Working · details pending", "idle · Idle for <1 min", "offline · Offline",
        ])
        self.assertEqual(snapshot["sender"], "system")
        self.wake.assert_awaited_once()
        args, kwargs = self.wake.call_args
        self.assertEqual(args, ("busy",))
        self.assertEqual(kwargs["identity_id"], "fixture-busy")
        self.assertIn(f"reply_to={request['id']}", kwargs["prompt"])
        await app._handle_new_message(request)
        await app._handle_new_message(snapshot)
        await app._handle_new_message(self.store.add(
            "busy", "Working with @idle", reply_to=request["id"], channel="ops", sender_kind="agent",
        ))
        self.assertEqual(len(self.changes), 3)
        self.wake.assert_awaited_once()
        app.router.get_targets.assert_not_called()
        self.assertEqual(self.summaries.get("ops"), summary)
        exported = json.loads(mcp_bridge._serialize_messages([snapshot]))[0]
        self.assertEqual(exported["reply_to"], request["id"])

    async def test_cross_channel_public_header_blocks_wake_without_disclosing_thread(self):
        job = self.jobs.create("Visible heading", "job", "elsewhere", "Derek",
                               assignee="busy", body="Unused body", status=ACTIVE)
        self.jobs.add_message(job["id"], "Derek", "Unrelated job thread")
        request = self.store.add("Derek", "/status @busy", channel="ops", sender_kind="human")
        await app._handle_new_message(request)
        self.assertEqual(self.changes[-1]["text"],
                         f"busy · Working on #{job['id']} · Visible heading · #elsewhere")
        self.wake.assert_not_called()
