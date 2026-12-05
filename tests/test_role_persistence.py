import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from dchatroom.common.role_labels import configure_role_groups
from dchatroom.server import app
from dchatroom.server import mcp_bridge
from dchatroom.server.registry import RuntimeRegistry


class RolePersistenceTests(unittest.IsolatedAsyncioTestCase):
    def test_removed_group_grant_is_persistently_revoked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            registry = RuntimeRegistry(directory)
            registry.seed({"codex": {}})
            registration = registry.register("codex", requested_name="reviewer")
            identity = registration["identity_id"]
            configure_role_groups({"leaders": ["Reviewer"], "workers": ["QA"]})
            self.addCleanup(configure_role_groups, None)
            with (
                patch.object(mcp_bridge, "_roles", {}),
                patch.object(mcp_bridge, "_ROLES_FILE", root / "roles.json"),
                patch.object(mcp_bridge, "_CURSORS_FILE", None),
                patch.object(mcp_bridge, "_cursors", {}),
            ):
                mcp_bridge.set_role("reviewer", "Reviewer", registration=(registry, identity))
                self.assertTrue(registry.has_active_leader_authority("reviewer", identity, role="Reviewer"))
                with patch.object(registry, "_write_instances", side_effect=OSError("write failed")):
                    with self.assertRaisesRegex(OSError, "write failed"):
                        mcp_bridge.set_role("reviewer", "QA", registration=(registry, identity))
                self.assertEqual(mcp_bridge.get_role("reviewer"), "Reviewer")
                self.assertEqual(json.loads((root / "roles.json").read_text(encoding="utf-8")),
                                 {"reviewer": "Reviewer"})

                configure_role_groups({})
                registry = RuntimeRegistry(directory)
                registry.seed({"codex": {}})
                mcp_bridge.initialize_registration_storage(root, registry, Mock())

                configure_role_groups({"leaders": ["Reviewer"]})
                registry = RuntimeRegistry(directory)
                registry.seed({"codex": {}})
                mcp_bridge.initialize_registration_storage(root, registry, Mock())
                self.assertEqual(registry.resolve_token(registration["token"])["identity_id"], identity)
                self.assertFalse(registry.has_active_leader_authority("reviewer", identity, role="Reviewer"))
                self.assertEqual(mcp_bridge.get_role("reviewer"), "Reviewer")
                mcp_bridge.set_role("reviewer", "Reviewer", registration=(registry, identity))
                self.assertTrue(registry.has_active_leader_authority("reviewer", identity, role="Reviewer"))

                registry.deregister("reviewer", identity_id=identity)
                replacement = registry.register("codex", requested_name="reviewer")
                self.assertFalse(registry.has_active_leader_authority(
                    "reviewer", replacement["identity_id"], role="Reviewer",
                ))

    def test_startup_preserves_grant_when_role_snapshot_cannot_be_loaded(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        registry_file = root / "registry.json"
        roles_file = root / "roles.json"
        registry = RuntimeRegistry(root)
        registry.seed({"codex": {}})
        registration = registry.register("codex", requested_name="reviewer")
        identity = registration["identity_id"]
        configure_role_groups({"leaders": ["Reviewer"]})
        self.addCleanup(configure_role_groups, None)
        self.enterContext(patch.multiple(
            mcp_bridge, _roles={}, _ROLES_FILE=roles_file, _cursors={}, _CURSORS_FILE=None,
        ))
        mcp_bridge.set_role("reviewer", "Reviewer", registration=(registry, identity))
        original_registry = registry_file.read_bytes()
        original_roles = roles_file.read_bytes()

        def restart():
            fresh = RuntimeRegistry(root)
            fresh.seed({"codex": {}})
            mcp_bridge.initialize_registration_storage(root, fresh, Mock())
            return fresh

        read_text = Path.read_text

        def fail_role_read(path, *args, **kwargs):
            if path == roles_file:
                raise PermissionError("temporary read failure")
            return read_text(path, *args, **kwargs)

        with patch.object(Path, "read_text", autospec=True, side_effect=fail_role_read):
            with self.assertRaisesRegex(RuntimeError, r"Could not load roles from .*roles\.json"):
                restart()
        self.assertEqual(registry_file.read_bytes(), original_registry)
        self.assertEqual(roles_file.read_bytes(), original_roles)

        for damaged in (b'{"reviewer":', b'{"reviewer": null}'):
            with self.subTest(damaged=damaged):
                roles_file.write_bytes(damaged)
                with self.assertRaisesRegex(RuntimeError, "Startup stopped before reconciling grants"):
                    restart()
                self.assertEqual(registry_file.read_bytes(), original_registry)
                self.assertEqual(roles_file.read_bytes(), damaged)

        roles_file.write_bytes(original_roles)
        recovered = restart()
        self.assertEqual(registry_file.read_bytes(), original_registry)
        self.assertEqual(recovered.resolve_token(registration["token"])["identity_id"], identity)
        self.assertTrue(recovered.has_active_leader_authority("reviewer", identity, role="Reviewer"))

        roles_file.write_text("{}", encoding="utf-8")
        empty = restart()
        self.assertEqual(mcp_bridge.get_all_roles(), {})
        roles_file.write_bytes(original_roles)
        empty = restart()
        self.assertEqual(empty.resolve_token(registration["token"])["identity_id"], identity)
        self.assertFalse(empty.has_active_leader_authority("reviewer", identity, role="Reviewer"))

    async def test_configured_assignment_rejects_legacy_titles_without_changing_existing_grant(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        registry = RuntimeRegistry(root)
        registry.seed({"codex": {}})
        leader = registry.register("codex", requested_name="legacy")
        worker = registry.register("codex", requested_name="worker")
        self.enterContext(patch.multiple(
            mcp_bridge, _roles={}, _ROLES_FILE=root / "roles.json", _cursors={}, _CURSORS_FILE=None,
        ))
        configure_role_groups(None)
        self.addCleanup(configure_role_groups, None)
        mcp_bridge.set_role("legacy", "Leader", registration=(registry, leader["identity_id"]))
        mcp_bridge.set_role("worker", "Worker", registration=(registry, worker["identity_id"]))
        before = (root / "registry.json").read_bytes(), (root / "roles.json").read_bytes()
        for table in ({"leaders": ["Reviewer"], "workers": ["QA"]}, {}):
            configure_role_groups(table)
            registry = RuntimeRegistry(root)
            registry.seed({"codex": {}})
            mcp_bridge.initialize_registration_storage(root, registry, Mock())
            self.assertEqual(registry.resolve_token(leader["token"])["identity_id"], leader["identity_id"])
            self.assertEqual(registry.resolve_token(worker["token"])["identity_id"], worker["identity_id"])
            self.assertTrue(registry.has_active_leader_authority("legacy", leader["identity_id"], role="Leader"))
            self.assertFalse(registry.has_active_leader_authority("worker", worker["identity_id"], role="Worker"))
            with self.assertRaisesRegex(ValueError, "not in"):
                mcp_bridge.set_role("legacy", "Leader", registration=(registry, leader["identity_id"]))
            with patch.object(app, "registry", registry):
                request = Mock(json=AsyncMock(return_value={"role": "Wry"}))
                response = await app.set_agent_role("worker", request)
                self.assertEqual(response.status_code, 400)
                self.assertIn("not in [role_groups]", json.loads(response.body)["error"])
                request = Mock(json=AsyncMock(return_value={"base": "codex", "name": "refused", "role": "Worker"}))
                response = await app.register_agent(request)
                self.assertEqual(response.status_code, 400)
                self.assertIsNone(registry.get_instance("refused"))
            self.assertEqual(
                ((root / "registry.json").read_bytes(), (root / "roles.json").read_bytes()), before,
            )
        mcp_bridge.set_role("legacy", "", registration=(registry, leader["identity_id"]))
        self.assertFalse(registry.has_active_leader_authority("legacy", leader["identity_id"]))

    async def test_in_flight_operator_role_write_cannot_grant_a_replacement_authority(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = RuntimeRegistry(directory)
            registry.seed({"codex": {}})
            original = registry.register("codex", requested_name="worker")

            async def read_body():
                registry.deregister("worker", identity_id=original["identity_id"])
                registry.register("codex", requested_name="worker")
                return {"role": "Leader"}

            request = Mock(json=read_body)
            with (
                patch.object(app, "registry", registry),
                patch.object(app, "broadcast_status", AsyncMock()),
                patch.object(mcp_bridge, "_roles", {"worker": "Worker"}),
                patch.object(mcp_bridge, "_ROLES_FILE", None),
            ):
                response = await app.set_agent_role("worker", request)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(mcp_bridge.get_role("worker"), "Worker")
                replacement = registry.get_instance("worker")
                self.assertNotEqual(replacement["identity_id"], original["identity_id"])
                self.assertFalse(registry.has_active_leader_authority("worker", replacement["identity_id"]))

    async def test_failed_save_leaves_previous_role_and_reports_failure(self):
        request = Mock()
        request.json = AsyncMock(return_value={"role": "New role"})
        published_roles = []

        async def broadcast_status():
            published_roles.append(mcp_bridge.get_role("worker"))

        with tempfile.TemporaryDirectory() as directory:
            roles_file = Path(directory) / "roles.json"
            roles_file.write_text('{"worker": "Old role"}', encoding="utf-8")
            with (
                patch.object(mcp_bridge, "_ROLES_FILE", roles_file),
                patch.object(mcp_bridge, "_roles", {"worker": "Old role"}),
                patch.object(app, "broadcast_status", broadcast_status),
            ):
                with (
                    patch("dchatroom.common.atomic_io.os.replace", side_effect=OSError("write failed")),
                    self.assertLogs("dchatroom.server.app", level="ERROR"),
                ):
                    response = await app.set_agent_role("worker", request)
                self.assertEqual(response.status_code, 500)
                self.assertEqual(mcp_bridge.get_role("worker"), "Old role")
                self.assertEqual(json.loads(roles_file.read_text(encoding="utf-8")), {"worker": "Old role"})
                self.assertEqual(published_roles, ["Old role"])

                response = await app.set_agent_role("worker", request)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(mcp_bridge.get_role("worker"), "New role")
                self.assertEqual(json.loads(roles_file.read_text(encoding="utf-8")), {"worker": "New role"})
                self.assertEqual(published_roles, ["Old role", "New role"])
