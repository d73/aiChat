"""Verify trusted operational events without calling the live room or Gmail."""

from contextlib import ExitStack, nullcontext
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aichat.jobs.job_lifecycle import ACTIVE, CLOSED
from aichat.jobs.jobs import JobStore
from aichat.mail.away import AwayState
from aichat.server import app
from aichat.server.registry import RuntimeRegistry
from aichat.server.store import MessageStore
from aichat.server.system_event_producers import BootEvents, RECONNECT_WINDOW, record_system_event

from test_readiness import LocalServerTestCase, reserve_ports


class ProducerTests(unittest.TestCase):
    def test_append_failure_does_not_change_underlying_action(self):
        messages = Mock()
        messages.append_system_event.side_effect = OSError("fixture write error")
        with self.assertLogs("aichat.server.system_event_producers", level="WARNING"):
            self.assertFalse(record_system_event(messages, "test", category="away", action="set_manual"))
        messages.append_system_event.assert_called_once_with("test", category="away", action="set_manual")

    def test_registrations_and_reclaims_use_durable_identities_and_group_once(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        records = Mock()
        clock = Mock(return_value=10)
        boot = BootEvents(root, "1" * 32, records, clock=clock)
        registry = RuntimeRegistry(root, record_lifecycle=boot.agent)
        registry.seed({"codex": {}})
        first = registry.register("codex")
        second = registry.register("codex")
        self.assertEqual(
            [call.args[0] for call in records.call_args_list],
            [f"agent:{registration['identity_id']}:registered" for registration in (first, second)],
        )
        self.assertEqual([call.kwargs["agent"] for call in records.call_args_list], ["codex", "codex-2"])
        records.reset_mock()
        boot = BootEvents(root, "2" * 32, records, clock=clock)
        registry = RuntimeRegistry(root, record_lifecycle=boot.agent)
        registry.seed({"codex": {}})
        boot.set_prior_agents(registry.get_identity_ids())
        boot.ready(port=8338)
        for registration in (first, second, first):
            self.assertEqual(registry.resolve_token(registration["token"])["identity_id"],
                             registration["identity_id"])
        boot.flush_reconnects()
        self.assertEqual(records.call_count, 1)
        clock.return_value += RECONNECT_WINDOW
        boot.flush_reconnects()
        boot.flush_reconnects()
        self.assertEqual(records.call_count, 2)
        self.assertEqual(records.call_args.kwargs,
                         {"category": "agents", "action": "reconnected", "actor": "agent", "count": 2})

    def test_journal_captures_original_chat_id_even_when_renamed_before_append(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = MessageStore(root / "messages.jsonl")
        boot = BootEvents(root, "1" * 32, store.append_system_event)
        registry = RuntimeRegistry(root, record_lifecycle=boot.agent)
        registry.seed({"codex": {}, "legacy_default": {}})

        with patch.object(registry, "_notify") as notify:
            def rename_after_commit():
                notify.side_effect = None
                renamed = registry.rename("first-name", "second-name")
                self.assertEqual(renamed["name"], "second-name")

            notify.side_effect = rename_after_commit
            registry.register("codex", requested_name="first-name")
        registry.register("legacy_default")

        events = [row["system_event"] for row in store.get_recent(channel="system")]
        registration = {"category": "agents", "action": "registered", "actor": "agent"}
        self.assertEqual(events, [{**registration, "agent": "first-name"}, registration])

    def test_watchdog_journals_only_after_commit_and_groups_cycle_nudges(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        records = Mock()
        jobs = JobStore(root / "jobs.json", record_event=records)
        job = jobs.create("Fixture", "", "general", "user", status=ACTIVE)
        def alert(stage):
            return {"uid": f"opaque-job-cycle-{stage}", "stage": stage, "identity": None,
                    "metadata": {}, "text": "private fixture message"}

        with patch.object(jobs, "_save_job_update_locked", side_effect=OSError), self.assertRaises(OSError):
            jobs.tick_watchdog(job["id"], 100, "operator", lambda *_: alert("worker"), Mock())
        records.assert_not_called()
        jobs.tick_watchdog(job["id"], 100, "operator", lambda *_: alert("worker"), Mock())
        jobs.tick_watchdog(job["id"], 200, "operator", lambda *_: alert("leader"), Mock())
        jobs.tick_watchdog(job["id"], 300, "operator", lambda *_: alert("operator"), Mock())
        self.assertEqual(
            [call.args[0] for call in records.call_args_list],
            ["opaque-job-cycle:watchdog_nudge", "opaque-job-cycle:watchdog_nudge",
             "opaque-job-cycle:watchdog_exhausted"],
        )
        self.assertEqual(records.call_args.kwargs["job_id"], job["id"])

    def test_snooze_replay_uses_same_committed_deadline_but_extension_does_not(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        records = Mock()
        jobs = JobStore(root / "jobs.json", record_event=records)
        job = jobs.create("Fixture", "", "general", "user", status=ACTIVE)
        for now in (100, 100, 101):
            jobs.watchdog_action(job["id"], now, "operator", "snooze", 5, Mock())
        first, replay, extension = [call.args[0] for call in records.call_args_list]
        self.assertEqual(first, replay)
        self.assertNotEqual(first, extension)

    def test_automatic_wait_outcomes_follow_the_committed_wait(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "jobs.json"
        records = Mock()
        jobs = JobStore(path, boot_id="boot-a", record_event=records)
        own = jobs.create("Dependent", "", "general", "user", status=ACTIVE)
        target = jobs.create("Target", "", "general", "user", status=ACTIVE)
        authority = {"can_read": lambda _: True, "is_operator": True}
        jobs.set_wait_target(own["id"], {"kind": "job", "job_id": target["id"]}, **authority)
        with patch.object(jobs, "_save", side_effect=OSError), self.assertRaises(OSError):
            jobs.update_status(target["id"], CLOSED, cancel=True)
        records.assert_not_called()
        jobs.update_status(target["id"], CLOSED, cancel=True)
        jobs.delete(target["id"])
        self.assertEqual(jobs.get(own["id"])["wait_target"]["status"], "deleted")
        jobs.set_wait_target(own["id"], {"kind": "server_restart"}, **authority)
        rebooted = JobStore(path, boot_id="boot-b", record_event=records)
        rebooted.resolve_restart_waits()
        rebooted.resolve_restart_waits()
        self.assertEqual([call.kwargs["action"] for call in records.call_args_list],
                         ["wait_cancelled", "wait_deleted", "wait_restart"])
        self.assertTrue(all(call.kwargs["job_id"] == own["id"] for call in records.call_args_list))

    def test_schedule_retry_is_quiet_and_completed_occurrence_records_outcome(self):
        schedule = {"id": "schedule-id", "created_at": 5, "next_run": 10, "channel": "general",
                    "targets": [], "prompt": "private fixture prompt"}
        schedules = Mock()
        schedules.run_due.return_value = [schedule]
        schedules.dispatch_due.return_value = nullcontext(schedule)
        with patch.multiple(app, schedules=schedules, _system_event=Mock(),
                            _post_scheduled_message=Mock(side_effect=OSError("Retry"))):
            with self.assertLogs("aichat.server.app", level="ERROR"):
                app._dispatch_due_schedules()
            app._system_event.assert_not_called()
            schedules.mark_run.assert_not_called()
            app._post_scheduled_message.side_effect = None
            app._post_scheduled_message.return_value = {"persistence_error": "private path"}
            app._dispatch_due_schedules()
            app._system_event.assert_called_once_with(
                "schedule:schedule-id:5:10:failed", category="schedules", action="failed",
                actor="scheduler", channel="general",
            )
            app._post_scheduled_message.return_value = {"id": 3}
            app._dispatch_due_schedules()
            self.assertEqual(app._system_event.call_args.kwargs["action"], "dispatched")


class ActivityProducerTests(unittest.IsolatedAsyncioTestCase):
    async def test_archive_only_logs_committed_transitions_and_activity_restores(self):
        settings = {"channels": ["general", "ops"], "archived_channels": []}
        saved = Mock(side_effect=OSError)
        event = Mock()
        archive = {"type": "channel_archive", "name": "ops", "archived": True}
        file = Path(self.enterContext(tempfile.TemporaryDirectory())) / "settings.json"
        file.touch()
        with patch.multiple(app, room_settings=settings, _save_settings=saved,
                            _system_event=event, _settings_path=Mock(return_value=file),
                            broadcast_settings=AsyncMock()):
            with self.assertRaises(OSError):
                await app._handle_channel_event(archive, actor="operator")
            event.assert_not_called()
            # The existing settings write path leaves the tentative value in memory.
            settings["archived_channels"] = []
            saved.side_effect = None
            await app._handle_channel_event(archive, actor="operator")
            await app._handle_channel_event(archive, actor="operator")
            self.assertFalse(app._unarchive_for_activity("ops", "system"))
            self.assertTrue(app._unarchive_for_activity("ops", "chat", "worker"))
            self.assertFalse(app._unarchive_for_activity("ops", "chat", "worker"))
        self.assertEqual([call.kwargs for call in event.call_args_list], [
            {"category": "channels", "action": "archived", "actor": "operator", "channel": "ops"},
            {"category": "channels", "action": "restored", "actor": "activity", "channel": "ops"},
        ])

    async def test_republishing_the_same_settings_commit_or_message_reuses_the_key(self):
        file = Path(self.enterContext(tempfile.TemporaryDirectory())) / "settings.json"
        file.touch()
        event = Mock()
        with patch.multiple(app, _system_event=event, _settings_path=Mock(return_value=file)):
            for _ in range(2):
                app._record_channel_transition("ops", "archived", "operator")
                app._record_channel_transition("ops", "restored", "activity", source="room:6:fixture-uid")
            app._record_channel_transition("ops", "restored", "activity", source="room:7:later-uid")
        archive, restore, same_archive, same_restore, later = [call.args[0] for call in event.call_args_list]
        self.assertEqual((archive, restore), (same_archive, same_restore))
        self.assertNotEqual(restore, later)

    async def test_away_idle_and_activity_use_committed_revisions(self):
        clock = Mock(return_value=10)
        state = AwayState({"idle_away_minutes": 1}, Mock(), clock=clock)
        events = Mock()
        with patch.multiple(app, _away_state=state, _system_event=events, broadcast_settings=AsyncMock()):
            old_revision = state.revision
            clock.return_value = 70
            await app._check_idle_away()
            await app._record_operator_activity(old_revision)
            self.assertTrue(state.is_on())
            idle_revision = state.revision
            await app._record_operator_activity(idle_revision)
            await app._record_operator_activity(idle_revision)
            self.assertFalse(state.is_on())
        self.assertEqual([call.kwargs["action"] for call in events.call_args_list],
                         ["set_idle", "cleared_activity"])
        self.assertIn(idle_revision, events.call_args_list[0].args[0])
        self.assertIn(state.revision, events.call_args_list[1].args[0])


_BOOTSTRAP = """
import json
from pathlib import Path
import sys
import threading
import time

from aichat.common import config_loader
from aichat.server import app as room

events = Path({events!r})
stop = Path({stop!r})
restart_from = {restart_from!r}
if restart_from is not None:
    sys.argv.extend(("--restart-from-pid", str(restart_from)))
    previous_port = {previous_port!r}
    if previous_port is not None:
        sys.argv.extend(("--restart-from-port", str(previous_port)))

base_config = config_loader.load_config
def local_config(root):
    config = base_config(root)
    config["server"].update(host="127.0.0.1", allow_lan=False, auto_shutdown=False)
    config["decision_email"] = {{"enabled": False}}
    config.pop("plugins", None)
    return config
config_loader.load_config = local_config

def append(self, key, **fields):
    with events.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(fields) + "\\n")
if not hasattr(room.MessageStore, "append_system_event"):
    room.MessageStore.append_system_event = append

register_shutdown = room.set_shutdown_hook
def set_shutdown(hook):
    register_shutdown(hook)
    def wait():
        for _ in range(600):
            if stop.exists():
                hook()
                return
            time.sleep(0.05)
    threading.Thread(target=wait, daemon=True).start()
room.set_shutdown_hook = set_shutdown
"""


class BootProcessTests(LocalServerTestCase):
    def start_boot(self, port, mcp_port, *, restart_from=None, previous_port=None):
        events = self.temp / "system-events.jsonl"
        stop = self.temp / "stop"
        stop.unlink(missing_ok=True)
        self.events, self.stop = events, stop
        return self.start_server("system-room", port, mcp_port, before_run=_BOOTSTRAP.format(
            events=str(events), stop=str(stop), restart_from=restart_from, previous_port=previous_port,
        ))

    def actions(self):
        if self.events.exists():
            rows = [json.loads(line) for line in self.events.read_text(encoding="utf-8").splitlines()]
            return [row["action"] for row in rows]
        history = self.temp / "system-room" / "dchatroom_log.jsonl"
        rows = [json.loads(line) for line in history.read_text(encoding="utf-8").splitlines()]
        return [row["system_event"]["action"] for row in rows if "system_event" in row]

    def test_ready_clean_stop_failed_start_and_verified_forced_restart(self):
        with ExitStack() as stack:
            web, mcp = [item.getsockname()[1] for item in reserve_ports(stack, 2)]
        first, log = self.start_boot(web, mcp)
        self.wait_for_readiness(web, (first, log), 200)
        self.stop.touch()
        self.assertEqual(first.wait(timeout=12), 0)
        self.assertEqual(self.actions(), ["ready", "stopped"])

        with socket.socket() as blocker:
            # The previous listener can still be in TIME_WAIT on Unix.
            blocker.bind(("127.0.0.1", 0))
            blocker.listen()
            failed, _ = self.start_boot(blocker.getsockname()[1], mcp)
            self.assertNotEqual(failed.wait(timeout=12), 0)
        self.assertEqual(self.actions(), ["ready", "stopped"])

        previous, log = self.start_boot(web, mcp)
        self.wait_for_readiness(web, (previous, log), 200)
        previous.kill()
        previous.wait(timeout=10)
        with ExitStack() as stack:
            new_web = reserve_ports(stack, 1)[0].getsockname()[1]
        successor, log = self.start_boot(new_web, mcp, restart_from=previous.pid, previous_port=web)
        self.wait_for_readiness(new_web, (successor, log), 200)
        self.stop.touch()
        self.assertEqual(successor.wait(timeout=12), 0)
        self.assertEqual(
            self.actions(),
            ["ready", "stopped", "ready", "restart_requested", "unexpected_exit", "ready", "stopped"],
        )
