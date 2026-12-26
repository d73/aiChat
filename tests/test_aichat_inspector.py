import secrets
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import FastAPI
from starlette.testclient import TestClient

from aichat.server.operator_auth import verify_operator
from aichat.server.security import SecurityMiddleware
from aichat.server.web_routes import inspector


class InspectorTests(unittest.TestCase):
    def setUp(self):
        token = secrets.token_hex()
        origin = "http://127.0.0.1:8338"
        self.headers = {"Origin": origin, "X-Session-Token": token}
        self.server = Mock()
        self.server._browser_operator.side_effect = lambda req: verify_operator(
            req, {}, token, room_username="operator")
        self.profile = Path("example").resolve()
        self.server.config = {"server": {"data_dir": str(self.profile / "aiChat/data")}}
        app = FastAPI()
        app.include_router(inspector.build_router(self.server))
        app.add_middleware(SecurityMiddleware, port=8338, session_token=token,
                           resolve_agent=lambda _: True, ready_path="/ready",
                           plugin_asset_prefix="/plugins/")
        self.client = self.enterContext(TestClient(
            app, base_url=origin, client=("127.0.0.1", 41000)))
        self.invoke = self.enterContext(patch.object(inspector, "dispatch", return_value=[]))
        self.url = "/api/inspector/dump"

    def test_assets(self):
        headers = {"Sec-Fetch-Site": "same-origin"}
        for path in inspector.ASSETS:
            self.assertEqual(self.client.get(path).status_code, 403)
            self.assertEqual(self.client.get(path, headers=headers).status_code, 200)
        self.assertEqual(self.client.get("/inspector/live.py", headers=headers).status_code, 403)

    def test_operator_only(self):
        for headers in ({}, {"Origin": self.headers["Origin"], "Sec-Fetch-Site": "same-origin"},
                        {"X-Session-Token": self.headers["X-Session-Token"]},
                        dict(self.headers, Origin="http://localhost:8338"),
                        dict(self.headers, Authorization="Bearer agent"),
                        dict(self.headers, Forwarded="for=localhost")):
            self.assertEqual(self.client.post(self.url, headers=headers, json={}).status_code, 403)
        self.invoke.assert_not_called()

    def test_dispatch(self):
        data = {"profile_dir": "ignored", "actor": "other"}
        response = self.client.post(self.url, headers=self.headers, json=data)
        self.assertEqual(response.json(), [])
        self.invoke.assert_called_once_with(
            self.profile, inspector.ROOT / "TermGrid/config/teams.jsonc", "dump", data,
            host="aichat", jobs=self.server.require_jobs(), actor="operator")

    def test_errors(self):
        self.assertEqual(self.client.post(self.url, headers=self.headers, json=[]).status_code, 400)
        self.invoke.assert_not_called()
        self.invoke.side_effect = ValueError("invalid operation")
        response = self.client.post(self.url, headers=self.headers, json={})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "invalid operation"})
