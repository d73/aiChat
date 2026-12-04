import json
import re
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from dchatroom.jobs.job_lifecycle import ACTIVE, CLOSED
from dchatroom.jobs.jobs import AssignmentConflict, JobStore, WaitPermissionError
from dchatroom.server.agents import take_identity_trigger
from tests.test_readiness import LocalServerTestCase, base_url, reserve_ports


def active_job(jobs, title="Waiting", assignee="worker"):
    job = jobs.create(title, "job", "general", "Derek", assignee=assignee)
    return jobs.update_status(job["id"], ACTIVE)


def waits_for(job):
    return {"kind": "job", "job_id": job["id"]}


class JobWaitTargetTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "jobs.json"
        self.jobs = JobStore(self.path, boot_id="boot-a")
        self.job = active_job(self.jobs)
        self.target = active_job(self.jobs, "Target")
        self.reader = lambda job: True

    def set_target(self, job, target):
        return self.jobs.set_wait_target(job["id"], waits_for(target), can_read=self.reader, is_operator=True)

    def test_person_compatibility_and_private_projection(self):
        old_wait = self.jobs.update_waiting_on(self.job["id"], "restart")
        self.assertEqual(old_wait["waiting_on"], "restart")
        self.assertNotIn("wait_target", old_wait)
        result = self.set_target(self.job, self.target)
        self.assertEqual(result["wait_target"], {**waits_for(self.target), "status": "waiting"})
        self.assertIsNone(result["waiting_on"])
        hidden = self.jobs.get(self.job["id"], can_read=lambda job: job["id"] != self.target["id"])
        self.assertEqual(hidden["wait_target"], {"kind": "job", "status": "waiting"})
        self.assertNotIn(self.target["uid"], json.dumps(hidden))
        self.assertNotIn("wait_id", json.dumps(result))
        with self.assertRaises(AssignmentConflict):
            self.jobs.set_wait_target(self.job["id"], waits_for(self.target),
                                      can_read=lambda job: job["id"] != self.target["id"], is_operator=True)

    def test_only_authorized_actors_can_replace_or_clear_typed_wait(self):
        recipient = {"name": "reviewer", "identity_id": "reviewer-id"}
        worker = {"name": "worker", "identity_id": "worker-id"}
        self.jobs.update_waiting_on(self.job["id"], "reviewer")
        with self.assertRaises(WaitPermissionError):
            self.jobs.set_wait_target(self.job["id"], waits_for(self.target), can_read=self.reader, agent=recipient)
        self.jobs.set_wait_target(self.job["id"], waits_for(self.target), can_read=self.reader, agent=worker)
        with self.assertRaises(WaitPermissionError):
            self.jobs.update_waiting_on(self.job["id"], None, agent=recipient, is_leader=True)
        self.assertIsNone(self.jobs.update_waiting_on(self.job["id"], None, agent=worker)["waiting_on"])
        self.assertNotIn("wait_target", self.jobs.get(self.job["id"]))

    def test_self_closed_cycles_and_chain_limit(self):
        with self.assertRaisesRegex(AssignmentConflict, "itself"):
            self.set_target(self.job, self.job)
        self.set_target(self.job, self.target)
        with self.assertRaisesRegex(AssignmentConflict, "circular"):
            self.set_target(self.target, self.job)
        self.jobs.update_status(self.target["id"], CLOSED)
        with self.assertRaisesRegex(AssignmentConflict, "closed"):
            self.set_target(self.job, self.target)

        chain = [active_job(self.jobs, str(i)) for i in range(52)]
        for index in range(50):
            self.set_target(chain[index], chain[index + 1])
        with self.assertRaisesRegex(AssignmentConflict, "50 links"):
            self.set_target(chain[50], chain[51])

    def test_completion_is_atomic_and_replacement_ignores_stale_wait_id(self):
        self.set_target(self.job, self.target)
        with self.jobs._lock:
            raw = self.jobs._jobs[0]
            old_id = raw["_wait_target"]["wait_id"]
        self.jobs.set_wait_target(self.job["id"], {"kind": "server_restart"},
                                  can_read=self.reader, is_operator=True)
        with self.jobs._lock:
            self.assertIsNone(self.jobs._wait_resolution_locked(raw, old_id, "completed", time.time()))
        self.jobs.update_status(self.target["id"], CLOSED)
        self.assertEqual(self.jobs.get(self.job["id"])["wait_target"], {"kind": "server_restart"})

        target = active_job(self.jobs, "New target")
        self.set_target(self.job, target)
        with patch.object(self.jobs, "_save", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.jobs.update_status(target["id"], CLOSED)
        self.assertEqual(self.jobs.get(target["id"])["lifecycle"]["core_id"], ACTIVE)
        self.assertEqual(self.jobs.get(self.job["id"])["wait_target"]["job_id"], target["id"])
        self.assertEqual(self.jobs.pending_wait_wakes(), [])

        self.jobs.update_status(target["id"], CLOSED)
        saved = JobStore(self.path)
        current = saved.get(self.job["id"])
        self.assertNotIn("wait_target", current)
        self.assertEqual(current["lifecycle"]["core_id"], ACTIVE)
        self.assertEqual((current["messages"][-1]["sender"], current["messages"][-1]["type"]), ("system", "system"))
        self.assertEqual(len(saved.pending_wait_wakes()), 1)
        closed = saved.get(target["id"])
        saved.transition_job(target["id"], "reopen", actor="Derek", actor_kind="human",
                             expected_uid=closed["uid"], expected_version=closed["lifecycle"]["version"],
                             operation_id="reopen-target", reason="Follow-up", approved_reopen=True)
        self.assertNotIn("wait_target", saved.get(self.job["id"]))
        self.assertEqual(len(saved.pending_wait_wakes()), 1)

    def test_concurrent_cycle_can_commit_only_one_direction(self):
        barrier = Barrier(2)

        def place_wait(source, target):
            barrier.wait(timeout=5)
            try:
                self.set_target(source, target)
            except AssignmentConflict:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(place_wait, self.job, self.target)
            second = executor.submit(place_wait, self.target, self.job)
            self.assertEqual(sum([first.result(), second.result()]), 1)

    def test_cancellation_and_deletion_keep_the_wait_and_notify_once(self):
        self.set_target(self.job, self.target)
        self.jobs.update_status(self.target["id"], CLOSED, cancel=True)
        self.assertEqual(self.jobs.get(self.job["id"])["wait_target"]["status"], "cancelled")
        self.jobs.delete(self.target["id"])
        self.assertEqual(self.jobs.get(self.job["id"])["wait_target"], {"kind": "job", "status": "deleted"})
        self.assertEqual(len(self.jobs.pending_wait_wakes()), 1)
        self.jobs.update_status(self.job["id"], CLOSED)
        self.assertNotIn("wait_target", self.jobs.get(self.job["id"]))


class JobWaitRestartTests(LocalServerTestCase):
    def boot(self, *, web_open=True):
        with ExitStack() as stack:
            web, mcp = [sock.getsockname()[1] for sock in reserve_ports(stack, 2)]
        if web_open:
            server = self.start_server("persistent", web, mcp)
            self.wait_for_readiness(web, server, 200)
            return web, server[0]

        failed_startup = """
import asyncio
from uvicorn import Server

original_startup = Server.startup

async def fail_web_bind(server, sockets=None):
    if getattr(server.config.app, "title", None) == "dChatroom":
        await server.lifespan.startup()
        await asyncio.sleep(0.75)
        raise RuntimeError("test-only failure before web bind")
    await original_startup(server, sockets=sockets)

Server.startup = fail_web_bind
"""
        process, log_path = self.start_server("persistent", web, mcp, before_run=failed_startup)
        self.assertNotEqual(process.wait(timeout=15), 0)
        self.assertIn("test-only failure before web bind", log_path.read_text(encoding="utf-8"))

    def browser_token(self, web):
        page = self.client.get(base_url(web))
        return re.search(r'window\.__SESSION_TOKEN__="([0-9a-f]+)"', page.text)[1]

    def set_restart_wait(self, web, job_id):
        token = self.browser_token(web)
        url = f"{base_url(web)}/api/jobs/{job_id}"
        payload = {"wait_target": {"kind": "server_restart"}}
        self.assertEqual(self.client.patch(url, params={"token": token}, json=payload).status_code, 403)
        headers = {"X-Session-Token": token}
        self.assertEqual(self.client.patch(url, json={**payload, "waiting_on": None}, headers=headers).status_code, 400)
        response = self.client.patch(url, json=payload, headers=headers)
        response.raise_for_status()
        self.assertEqual(response.json()["wait_target"], payload["wait_target"])

    def wait_for_wake(self, identity):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if wake := take_identity_trigger(self.temp / "persistent", identity):
                return json.loads(wake)
            time.sleep(0.1)
        self.fail("No wake was queued for the reconnecting registration")

    def test_failed_boot_then_successful_restarts_clear_only_prior_waits(self):
        data = self.temp / "persistent"
        path = data / "jobs.json"
        initial = JobStore(path)
        job = active_job(initial, assignee="wait-worker")
        web, process = self.boot()
        registration = self.client.post(f"{base_url(web)}/api/register", json={"base": "codex", "name": "wait-worker"})
        registration.raise_for_status()
        identity = registration.json()["identity_id"]
        self.set_restart_wait(web, job["id"])
        self.stop_server(process)

        self.boot(web_open=False)
        self.assertIn("wait_target", JobStore(path).get(job["id"]))

        web, process = self.boot()
        stored = JobStore(path).get(job["id"])
        self.assertNotIn("wait_target", stored)
        self.assertEqual(stored["messages"][-1]["text"], "Waiting on Server restart cleared (server ready).")
        self.assertEqual(self.wait_for_wake(identity)["job_id"], job["id"])
        self.set_restart_wait(web, job["id"])
        self.assertIn("wait_target", JobStore(path).get(job["id"]))
        self.stop_server(process)

        _, process = self.boot()
        self.assertEqual(self.wait_for_wake(identity)["job_id"], job["id"])
        refreshed = JobStore(path).get(job["id"])
        self.assertNotIn("wait_target", refreshed)
        self.assertEqual(len(refreshed["messages"]), 2)
        self.assertIsNone(take_identity_trigger(data, identity))
        self.stop_server(process)
