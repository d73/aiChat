import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aichat.server import app, mcp_bridge


class RoleWriteAccessTests(unittest.TestCase):
    def test_registration_accepts_native_wrapper_and_rejects_cross_origin_browser(self):
        api = FastAPI()
        api.include_router(app.identity_router)
        registry = Mock()
        registry.register.return_value = {"name": "codex", "identity_id": "registration-fixture"}
        body = {"base": "codex", "role": "Reviewer"}

        with (
            patch.object(app, "app", api),
            patch.object(app, "session_token", None),
            patch.object(app, "registry", registry),
            patch.object(app, "_assign_startup_role", return_value=False) as assign,
            patch("aichat.server.mcp_bridge.presence._last_seen", {}),
            patch("aichat.server.mcp_bridge.presence._activity_known", {}),
        ):
            app._install_security_middleware("role-fixture", {"server": {"port": 8345}})
            with TestClient(api, base_url="http://127.0.0.1:8345", client=("127.0.0.1", 50001)) as local:
                rejected = local.post("/api/register", json=body, headers={"Origin": "http://example.invalid:8345"})
                self.assertEqual(rejected.status_code, 403)
                registry.register.assert_not_called()
                assign.assert_not_called()

                native = local.post("/api/register", json=body)
                self.assertEqual(native.status_code, 200)
                self.assertEqual(native.json()["role"], "Reviewer")
                assign.assert_called_once_with("codex", "Reviewer", "registration-fixture")

                same_origin = local.post("/api/register", json=body, headers={"Origin": "http://127.0.0.1:8345"})
                self.assertEqual(same_origin.status_code, 200)

    def test_role_writes_require_a_local_client_and_browser_session(self):
        api = FastAPI()
        api.include_router(app.identity_router)

        with (
            patch.object(app, "app", api),
            patch.object(app, "session_token", None),
            patch.object(app, "broadcast_status") as broadcast,
            patch("aichat.server.mcp_bridge.roles.snapshot", return_value={}),
            patch.object(mcp_bridge.roles, "set") as set_role,
        ):
            app._install_security_middleware("role-fixture", {})
            headers = {"X-Session-Token": "role-fixture"}
            body = {"role": "reviewer"}
            url = "/api/roles/fixture"

            with (
                TestClient(api, base_url="http://127.0.0.1:8338", client=("192.0.2.2", 50000)) as remote,
                TestClient(api, base_url="http://127.0.0.1:8338", client=("127.0.0.1", 50001)) as local,
            ):
                self.assertEqual(remote.get("/api/roles").status_code, 200)
                self.assertEqual(remote.post(url, json=body).status_code, 403)
                self.assertEqual(remote.post(url, json=body, headers=headers).status_code, 403)
                self.assertEqual(local.post(url, json=body).status_code, 403)
                cross_origin = {**headers, "Origin": "http://example.invalid:8300"}
                self.assertEqual(local.post(url, json=body, headers=cross_origin).status_code, 403)
                set_role.assert_not_called()

                self.assertEqual(local.post(url, json=body, headers=headers).status_code, 200)

            set_role.assert_called_once_with("fixture", "reviewer", registration=None)
            broadcast.assert_awaited_once()

    def test_label_and_hat_writes_require_a_browser_session(self):
        api = FastAPI()
        api.include_router(app.identity_router)
        registry = Mock()
        with (
            patch.object(app, "app", api),
            patch.object(app, "session_token", None),
            patch.object(app, "registry", registry),
            patch.object(app, "clear_agent_hat") as clear_hat,
        ):
            app._install_security_middleware("identity-fixture", {})
            headers = {"X-Session-Token": "identity-fixture"}
            with TestClient(api, base_url="http://127.0.0.1:8338", client=("127.0.0.1", 50001)) as local:
                self.assertEqual(local.post("/api/label/fixture", json={"label": "Fixture"}).status_code, 403)
                self.assertEqual(local.delete("/api/hat/fixture").status_code, 403)
                registry.set_label.assert_not_called()
                clear_hat.assert_not_called()

                nickname = {"nickname": "Joe", "identity_id": "stable"}
                url = "/api/nickname/fixture"
                self.assertEqual(local.post(url, json=nickname).status_code, 403)
                self.assertEqual(local.post(url, json=nickname, headers=headers).status_code, 200)
                registry.set_nickname.assert_called_once_with("fixture", "Joe", "stable")
                registry.rename.assert_not_called()
                label = local.post("/api/label/fixture", json={"label": "Fixture"}, headers=headers)
                hat = local.delete("/api/hat/fixture", headers=headers)
                self.assertEqual((label.status_code, label.json()), (200, {"ok": True}))
                self.assertEqual((hat.status_code, hat.json()), (200, {"ok": True}))

            registry.set_label.assert_called_once_with("fixture", "Fixture")
            clear_hat.assert_called_once_with("fixture")
