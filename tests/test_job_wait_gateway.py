"""G1.2 synthetic transport checks with the real store and app broadcast callback."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aichat.jobs.gateway import JobGateway
from aichat.jobs.job_service import JobService
from aichat.server import mcp_bridge as bridge
from aichat.server.app import Application
from jobs_fixture import synthetic_profile


class WaitingCommands(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        p = self.enterContext(synthetic_profile())
        self.store = p.store
        self.key = p.active_id
        self.server = Application()
        self.server.jobs = self.store
        self.server._broadcast = AsyncMock()
        self.store.on_change(self.server._on_job_change)
        self.gateway = JobGateway(JobService(self.store, None, None, None), self.store)
        self.server.app.state.job_gateway = self.gateway
        self.enterContext(patch.multiple(bridge, jobs=self.store, job_gateway=self.gateway))
        self.save = self.enterContext(patch.object(self.store, "_save", wraps=self.store._save))

    async def asyncSetUp(self):
        self.server._event_loop = asyncio.get_running_loop()

    async def effects(self, count):
        await asyncio.sleep(0)
        self.assertEqual(self.save.call_count, count)
        send = self.server._broadcast
        self.assertEqual(send.await_count, count)
        if count:
            frame = json.loads(send.await_args.args[0])
            self.assertEqual((frame["type"], frame["action"], frame["data"]["id"]),
                             ("job", "update", self.key))
        self.save.reset_mock()
        send.reset_mock()

    async def browser(self, body, operator=True):
        request = Mock(app=self.server.app, json=AsyncMock(return_value=body))
        handlers = self.server.job_write_handlers
        with patch.object(handlers, "operator_for", return_value="operator" if operator else None):
            return await handlers.update_job(self.key, request)

    async def test_browser_changes_and_retries(self):
        target = {"wait_target": {"kind": "server_restart"}}
        self.assertEqual((await self.browser(target, False)).status_code, 403)
        self.assertEqual((await self.browser({**target, "waiting_on": None})).status_code, 400)
        await self.effects(0)
        with patch.object(self.gateway, "set_wait_target", wraps=self.gateway.set_wait_target) as route:
            first = await self.browser(target)
            self.assertTrue(route.call_args.args[0].actor.is_operator)
            self.assertEqual(first["wait_target"], target["wait_target"])
            await self.effects(1)
            self.assertEqual(await self.browser(target), first)
            await self.effects(0)
        person = {"waiting_on": " derek "}
        self.assertEqual((await self.browser(person, False)).status_code, 403)
        await self.effects(0)
        self.assertEqual((await self.browser(person))["waiting_on"], "Derek")
        await self.effects(1)
        self.assertEqual((await self.browser(person))["waiting_on"], "Derek")
        await self.effects(0)

    async def test_peer_denial_retry_and_quota_version(self):
        actor = {"name": "worker", "identity_id": "worker-id"}
        resolve = self.enterContext(patch.object(bridge, "_assignment_actor", return_value=actor))
        self.enterContext(patch.object(bridge, "_active_job_peer", return_value=True))
        target = {"kind": "server_restart"}
        target_route = self.enterContext(patch.object(
            self.gateway, "set_wait_target", wraps=self.gateway.set_wait_target))
        for count in (1, 0):
            result = bridge.job_set_wait_target(self.key, target)
            self.assertEqual(json.loads(result)["wait_target"], target)
            await self.effects(count)
        self.assertEqual(target_route.call_count, 2)
        self.assertTrue(target_route.call_args.args[0].actor.is_peer)
        resolve.return_value = {"name": "other", "identity_id": "other-id"}
        self.assertIn("Only the assignee", bridge.job_set_wait_target(self.key, target))
        await self.effects(0)
        person_route = self.enterContext(patch.object(
            self.gateway, "set_waiting_on", wraps=self.gateway.set_waiting_on))
        version = self.store.get(self.key)["lifecycle"]["version"]
        with patch.object(self.store, "quota_lifecycle_delegate", return_value=True) as delegate:
            def delegated():
                return bridge.job_set_waiting_on(self.key, "leader", quota_episode="pause",
                                                expected_version=version)
            self.assertEqual(json.loads(delegated())["waiting_on"], "leader")
            await self.effects(1)
            self.assertEqual(delegated(), "Error: Quota lifecycle delegation is no longer current.")
            self.assertEqual(person_route.call_count, 2)
            self.assertEqual(person_route.call_args.args[0].expected_version, version)
            delegate.assert_called_once()
            self.assertEqual(delegate.call_args.args[2], "pause")
            await self.effects(0)
