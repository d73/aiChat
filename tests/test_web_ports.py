"""Test durable validation and the browser-visible local write contract."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from starlette.testclient import TestClient

from aichat.common.config_loader import load_config
from aichat.common.web_ports import WebPortError, WebPortStore, launch_scope
from aichat.server.port_settings import WebPortSettings
from aichat.server.web_routes.runtime import build_router, RuntimeHandlers


class WebPortTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = WebPortStore(root)
        self.scope = launch_scope(root / "data", "127.0.0.1")
        (root / "config.toml").write_text('[server]\nport=8338\n[mcp]\nhttp_port=8238\n', "utf-8")
        self.local = root / "config.local.toml"
        self.local.write_text('[operator]\nidentity="tester"\n', "utf-8")
        self.ports = WebPortSettings(root, port=8338, mcp_port=8238, host="127.0.0.1", managed=True, locked_by=None)
        self.enterContext(patch.dict("os.environ", {"AICHAT_PORT": "", "AICHAT_MCP_HTTP_PORT": ""}))
        self.enterContext(patch("aichat.common.web_ports._check_available"))

    def test_prepare_and_rollback_preserve_last_good_config(self):
        self.ports.stage(9000)
        self.assertEqual(load_config(self.ports.root)["server"]["port"], 8338)
        attempt = self.store.begin(8338, 123, 8238, self.scope)
        attempt_id = attempt.pop("id")
        self.assertEqual(attempt, {
            "old_port": 8338, "new_port": 9000, "old_pid": 123, "mcp_port": 8238, "scope": self.scope,
        })
        attempt["id"] = attempt_id
        restarted = WebPortStore(self.ports.root)
        self.assertEqual(restarted.read()["attempt"], attempt)
        self.assertFalse(self.ports.payload(operator=True)["editable"])
        with self.assertRaisesRegex(WebPortError, "Finish the local restart"):
            self.ports.stage(None)
        self.assertTrue(restarted.recover(attempt_id)["recovering"])
        with self.assertRaisesRegex(WebPortError, "no longer accepting"):
            restarted.claim_candidate(attempt_id, 9000, 456)
        restarted.finish(9000, "startup_failed")
        self.assertEqual(self.ports.payload(operator=True), {
            "active_port": 8338, "pending_port": None, "locked_by": None, "editable": True,
            "error": {"code": "startup_failed", "attempted_port": 9000},
        })
        self.ports.stage(None)
        self.assertEqual(self.store.read(), {})

    def test_commit_and_env_precedence_keep_other_config(self):
        local = self.local.read_bytes()
        self.ports.stage(9000)
        attempt = self.store.begin(8338, 123, 8238, self.scope)
        self.store.claim_candidate(attempt["id"], 9000, 456)
        self.store.finish(9000, "ready")
        config = load_config(self.ports.root)
        self.assertEqual((config["server"]["port"], config["mcp"]["http_port"]), (9000, 8238))
        self.assertEqual(self.local.read_bytes(), local)
        with patch.dict("os.environ", {"AICHAT_PORT": "9001"}):
            self.assertEqual(load_config(self.ports.root)["server"]["port"], 9001)

    def test_invalid_or_unsafe_edits_and_atomic_write_failure(self):
        self.ports.stage(9000)
        saved = self.store.path.read_bytes()
        for value in (80, 65536, True, 9000.0, "9000", 8238):
            with self.subTest(value=value), self.assertRaises(WebPortError):
                self.ports.stage(value)
        with patch("aichat.common.web_ports.atomic_write_text", side_effect=OSError):
            with self.assertRaisesRegex(WebPortError, "could not be read or saved"):
                self.ports.stage(None)
        self.assertEqual(self.store.path.read_bytes(), saved)
        self.ports.stage(8338)
        self.assertEqual(self.store.read(), {})

    def test_corrupt_or_stale_state_fails_closed(self):
        self.store.path.parent.mkdir(exist_ok=True)
        self.store.path.write_text(json.dumps({"pending_web_port": 9000}), "utf-8")
        self.assertFalse(self.ports.payload(operator=True)["editable"])
        with self.assertRaises(WebPortError):
            self.ports.stage(None)
        self.store.path.unlink()
        self.ports.stage(9000)
        with self.assertRaisesRegex(WebPortError, "no longer matches"):
            self.store.begin(8239, 123, 8238, self.scope)

    def test_http_projection_validates_operator_and_publishes_committed_changes(self):
        sent = []

        async def publish():
            sent.append(self.ports.payload())

        handler = RuntimeHandlers(
            get_registry=lambda: None, get_agents=lambda: None, get_router=lambda: None,
            get_room_settings=lambda: {"title": "fixture"}, get_ws_clients=lambda: (),
            get_build_version=lambda: "", get_web_ports=lambda: self.ports,
            is_operator=lambda request: request.headers.get("x-session-token") == "fixture-token",
            publish_settings=publish,
        )
        app = FastAPI()
        app.include_router(build_router(handler))
        client = TestClient(app)
        headers = {"x-session-token": "fixture-token"}
        path = "/api/settings/web-port"
        self.assertFalse(client.get("/api/settings").json()["web_port"]["editable"])
        self.assertTrue(client.get("/api/settings", headers=headers).json()["web_port"]["editable"])
        self.assertEqual(client.patch(path, json={"port": 9000}).status_code, 403)
        self.assertEqual(client.patch(path, headers=headers, json={"port": False}).status_code, 400)
        self.assertEqual(client.patch(path, headers=headers, json={"port": 8238}).status_code, 409)
        self.assertEqual(sent, [])
        response = client.patch(path, headers=headers, json={"port": 9000})
        self.assertEqual(response.json()["web_port"]["pending_port"], 9000)
        self.assertNotIn("editable", sent[-1])
        self.assertEqual(sent[-1]["active_port"], 8338)
        self.assertIsNone(client.patch(path, headers=headers, json={"port": None}).json()["web_port"]["pending_port"])
        self.ports.locked_by = "env"
        self.assertEqual(client.get("/api/settings", headers=headers).json()["web_port"]["locked_by"], "env")
        self.assertEqual(client.patch(path, headers=headers, json={"port": 9000}).status_code, 409)
