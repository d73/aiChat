import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aichat.common import profile_groups
from aichat.server import app


class ProfileTests(unittest.IsolatedAsyncioTestCase):
    def test_group_membership_uses_active_profile_and_excludes_people_on_leave(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "config").mkdir()
        data = {"agents": {"A": {"model": "example", "effort": "high"}, "B": {"status": "leave"}, "C": {}}, "teams": {}}
        for name, group in (("First", "Assembly"), ("Next", "Red Team")):
            data["teams"][name] = {
                "groups": {group: {"reportsTo": "C"}},
                "members": {"A": {"reportsTo": group, "jobTitle": "Example"}, "B": {"reportsTo": group}, "C": {"reportsTo": None}},
            }
        (root / "config/teams.jsonc").write_text("// fixture\n" + json.dumps(data), encoding="utf8")
        with patch.object(profile_groups, "ROOT", root), patch.object(
            profile_groups, "_active_name", side_effect=["First", "First", "Next", None],
        ):
            agents = profile_groups.active_agents()
            self.assertNotIn("b", agents)
            self.assertEqual(agents["a"], {"model": "example", "effort": "high", "profileRole": "Example"})
            self.assertEqual(profile_groups.active_groups(), {"a": "Assembly"})
            self.assertEqual(profile_groups.active_groups(), {"a": "Red Team"})
            self.assertEqual(profile_groups.active_groups(), {})

    async def test_mail_approval_requires_operator_and_bound_registration(self):
        from unittest.mock import Mock, AsyncMock
        from aichat.server.registry import RuntimeRegistry

        registry = RuntimeRegistry(self.enterContext(tempfile.TemporaryDirectory()))
        registry.seed({"codex": {}})
        identity = registry.register("codex", requested_name="sender")["identity_id"]
        handlers = app.identity_handlers
        body = {"registration_identity": identity, "enabled": True}
        request = Mock(json=AsyncMock(return_value=body))
        with patch.object(handlers, "operator_for", return_value=None) as operator, patch.object(
            handlers, "get_registry", return_value=registry,
        ):
            self.assertEqual((await handlers.set_mail_relay("sender", request)).status_code, 403)
            operator.return_value = "Derek"
            self.assertTrue((await handlers.set_mail_relay("sender", request))["ok"])
            self.assertTrue(registry.has_mail_relay_access("sender", identity))
            body["registration_identity"] = "stale"
            self.assertEqual((await handlers.set_mail_relay("sender", request)).status_code, 409)
