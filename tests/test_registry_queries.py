"""Characterize read-only registry queries across registration states."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from dchatroom.server.registry import RuntimeRegistry


class RegistryQueryTests(TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.registry = RuntimeRegistry(data_dir=str(root))
        self.registry.seed({"codex": {}, "claude": {}})

    def test_queries_distinguish_active_pending_and_reclaimable(self) -> None:
        reg = self.registry
        active = reg.register("codex", requested_name="active-agent")
        pending = reg.register("codex", requested_name="pending-agent")
        offline = reg.register("codex", requested_name="offline-agent")
        # Fresh registrations are active. Model the legacy pending state used by the readers.
        with reg._lock:
            reg._instances["pending-agent"].state = "pending"
        reg.deregister("offline-agent", reclaimable=True)

        active_id = active["identity_id"]
        pending_id = pending["identity_id"]
        offline_id = offline["identity_id"]
        active_ids, known_ids = reg.get_identity_snapshot()
        self.assertEqual(active_ids, {active_id})
        self.assertEqual(known_ids, {active_id, pending_id, offline_id})
        self.assertEqual(reg.get_identity_ids(), known_ids)
        self.assertEqual(reg.get_active_names(), ["active-agent"])
        self.assertEqual(reg.get_known_names(), {"active-agent", "pending-agent", "offline-agent"})

        for name, identity, is_active in (
            ("active-agent", active_id, True),
            ("pending-agent", pending_id, False),
            ("offline-agent", offline_id, False),
        ):
            with self.subTest(name=name):
                self.assertTrue(reg.is_known_identity(identity))
                self.assertTrue(reg.is_known_identity(identity, name=name))
                self.assertFalse(reg.is_known_identity(identity, name="claude"))
                self.assertEqual(reg.is_active_identity(identity), is_active)
                self.assertEqual(reg.get_active_instance_by_identity(identity) is not None, is_active)
                self.assertEqual(reg.family_instance_count(name), 2)
        self.assertFalse(reg.is_known_identity("missing"))
        self.assertIsNone(reg.get_instance("offline-agent"))
        self.assertEqual(reg.get_instance("offline-agent", include_reclaimable=True)["identity_id"], offline_id)
        self.assertEqual(reg.resolve_to_instances("codex"), ["active-agent"])
        self.assertEqual(reg.resolve_to_instances("pending-agent"), ["pending-agent"])
        self.assertEqual(reg.resolve_to_instances("offline-agent"), ["offline-agent"])

    def test_exact_lookup_and_snapshot_preserve_rename_and_copy_contracts(self) -> None:
        reg = self.registry
        original = reg.register("claude", requested_name="prior-name")
        identity = original["identity_id"]
        reg.rename("prior-name", "current-name")

        self.assertEqual(reg.resolve_name("prior-name"), "current-name")
        self.assertIsNone(reg.get_instance("prior-name", include_reclaimable=True))
        self.assertFalse(reg.is_known_identity(identity, name="prior-name"))
        self.assertTrue(reg.is_known_identity(identity, name="current-name"))

        by_identity = reg.get_active_instance_by_identity(identity)
        self.assertEqual(by_identity, reg.get_instance("current-name"))
        self.assertNotIn("token", by_identity)
        by_identity["name"] = "changed-copy"
        active, known = reg.get_identity_snapshot()
        active.clear()
        self.assertEqual(known, {identity})
        known.clear()
        self.assertEqual(reg.get_identity_snapshot(), ({identity}, {identity}))
        self.assertEqual(reg.get_active_instance_by_identity(identity)["name"], "current-name")
