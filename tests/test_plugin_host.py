import asyncio
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import textwrap
import unittest
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import aichat.server.app as chat
from aichat.common.config_loader import load_config
from aichat.server import mcp_bridge
from aichat.server.plugin_host import PluginHost, Services


FIXTURE = '''
from fastapi import APIRouter

HOST_API_VERSION = 1

def register(host):
    router = APIRouter()

    @router.get('/status')
    def status():
        return {'jobs': host.services.list_jobs(), 'mode': host.settings['mode']}

    @router.post('/jobs/{job_id:int}/close')
    def close_job(job_id: int):
        return host.services.update_job_status(job_id, 'done')

    async def authorized(request):
        return request.headers.get('authorization') == 'Bearer fixture-token'

    host.add_routes(router, service_auth={('POST', '/jobs/{job_id:int}/close'): authorized})

    def list_jobs() -> str:
        """List fixture jobs."""
        return str(host.services.list_jobs())

    host.add_mcp_tools({'list_jobs': list_jobs})
    host.add_static(js=['ui.js'], css=['ui.css'])
'''

PAGE = '<head></head><body><div class="header-right"></div></body>'


class PluginHostTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.update_job_status = Mock(return_value={'id': 42, 'status': 'done'})
        self.services = Services(lambda: [42], lambda job_id: None, self.update_job_status,
                                 dict, dict, list)

    def plugin(self, name, source=FIXTURE):
        folder = self.root / name
        folder.mkdir()
        (folder / '__init__.py').write_text(textwrap.dedent(source), encoding='utf-8')
        (folder / 'ui.js').write_text('window.fixture = true;', encoding='utf-8')
        (folder / 'ui.css').write_text('body {}', encoding='utf-8')
        return {'path': str(folder), 'settings': {'mode': 'fixture'}}

    def host(self):
        host = PluginHost(self.root)
        self.addCleanup(host.close)
        return host

    def web(self, host):
        from unittest.mock import patch

        web = FastAPI()
        with patch.object(chat, 'app', web), patch.object(chat, 'session_token', ''):
            chat._install_security_middleware('browser-token', {})
        if host is not None:
            web.state.plugins = host
            host.install_http(web)
        return web

    def test_local_config_resolves_plugin_paths_and_ignores_base_entries(self):
        (self.root / 'config.toml').write_text('[plugins.untrusted]\npath = "elsewhere"\n', encoding='utf-8')
        (self.root / 'config.local.toml').write_text(
            '[plugins.fixture]\npath = "relative/plugin"\n[plugins.fixture.settings]\nmode = "test"\n',
            encoding='utf-8',
        )
        config = load_config(self.root)
        self.assertEqual(set(config['plugins']), {'fixture'})
        self.assertEqual(Path(config['plugins']['fixture']['path']), self.root / 'relative' / 'plugin')
        self.assertEqual(config['plugins']['fixture']['settings'], {'mode': 'test'})

    def test_installed_http_assets_and_auth(self):
        host = self.host()
        host.load({'fixture': self.plugin('fixture')}, self.services)
        web = self.web(host)
        local = TestClient(web, base_url='http://127.0.0.1:8338', client=('127.0.0.1', 50300))
        remote = TestClient(web, base_url='http://127.0.0.1:8338', client=('192.168.0.20', 50300))
        session = {'x-session-token': 'browser-token'}
        service = {'authorization': 'Bearer fixture-token'}
        status = '/api/plugins/fixture/status'
        close = '/api/plugins/fixture/jobs/42/close'
        self.assertEqual(local.get(status).status_code, 403)
        self.assertEqual(local.get(status, headers=session).json(), {'jobs': [42], 'mode': 'fixture'})
        self.assertEqual(local.get(status, headers=service).status_code, 403)
        self.assertEqual(local.post(close, headers=session).status_code, 403)
        self.assertEqual(local.post(close, headers=service).json(), {'id': 42, 'status': 'done'})
        self.assertEqual(local.post(close, headers={**service, 'origin': 'https://other.invalid'}).status_code, 403)
        self.assertEqual(remote.post(close, headers=service).status_code, 403)
        self.assertEqual(local.get(close, headers=service).status_code, 403)
        self.assertEqual(local.post(close + '/extra', headers=service).status_code, 403)
        self.update_job_status.assert_called_once_with(42, 'done')
        self.assertEqual(local.get('/plugin-assets/fixture/ui.js').text, 'window.fixture = true;')
        self.assertEqual(local.get('/plugin-assets/fixture/__init__.py').status_code, 404)
        self.assertEqual(remote.get('/plugin-assets/fixture/ui.js').status_code, 403)
        self.assertIn('<script src="/plugin-assets/fixture/ui.js">', host.render_assets(PAGE))
        self.assertIn('href="/plugin-assets/fixture/ui.css"', host.render_assets(PAGE))

    def test_failed_plugins_publish_no_capabilities(self):
        startup_error = FIXTURE + '\ndef startup(host):\n    raise RuntimeError("credential-marker")\n'
        outside_asset = FIXTURE + '\noriginal = register\ndef register(host):\n    original(host)\n    host.add_static(js=["../outside.js"])\n'
        host = self.host()
        host.load({'broken': self.plugin('broken', startup_error),
                   'escape': self.plugin('escape', outside_asset),
                   'collision': self.plugin('collision'), 'fixture': self.plugin('fixture')},
                  self.services, core_tools=['collision_list_jobs'])
        web = self.web(host)
        client = TestClient(web, base_url='http://127.0.0.1:8338', client=('127.0.0.1', 50300))
        session = {'x-session-token': 'browser-token'}
        for plugin in ('broken', 'escape', 'collision'):
            self.assertEqual(client.get(f'/api/plugins/{plugin}/status', headers=session).status_code, 404)
            self.assertEqual(client.get(f'/plugin-assets/{plugin}/ui.js').status_code, 404)
        self.assertEqual(client.get('/api/plugins/fixture/status', headers=session).status_code, 200)
        self.assertEqual([name for name, _ in host.tools], ['fixture_list_jobs'])
        log = host.log_path.read_text(encoding='utf-8')
        self.assertEqual(log.count('broken plugin failed during startup'), 1)
        self.assertIn('duplicate MCP tool name', log)
        self.assertNotIn('credential-marker', log)
        html = host.render_assets(PAGE)
        self.assertIn(str(host.log_path), html)
        self.assertNotIn('/plugin-assets/broken/', html)

    def test_prepared_services_activate_only_after_successful_startup(self):
        source = """
        HOST_API_VERSION = 1

        def register(host):
            host.services.list_jobs("register")

        def startup(host):
            host.services.list_jobs("startup")
            if host.settings.get("fail"):
                raise RuntimeError("startup failed")
        """
        host = self.host()
        ready = self.plugin("ready", source)
        broken = self.plugin("broken", source)
        broken["settings"]["fail"] = True
        results = []

        def prepare(settings, common_services):
            self.assertIs(common_services, self.services)
            steps = []
            results.append(steps)
            return replace(common_services, list_jobs=steps.append), lambda: steps.append("activate")

        host.load({"ready": ready, "broken": broken}, self.services, prepare=prepare)
        self.assertEqual(results, [["register", "startup", "activate"], ["register", "startup"]])

    def test_registration_rejects_duplicates_in_route_tool_asset_order(self):
        source = '''
        from fastapi import APIRouter

        HOST_API_VERSION = 1

        def register(host):
            router = APIRouter()
            if host.settings.get("duplicate_route"):
                router.add_api_route("/items/{item_id}", lambda item_id: item_id)
                router.add_api_route("/items/{other_id}", lambda other_id: other_id)
            host.add_routes(router)
            if host.settings.get("duplicate_tool"):
                host.add_mcp_tools({"read": lambda: "first"})
                host.add_mcp_tools({"read": lambda: "second"})
            host.add_static(js=["ui.js", "ui.js"])

        def startup(host):
            host.services.list_jobs()
        '''
        entries = {
            "route": self.plugin("route", source),
            "tool": self.plugin("tool", source),
            "asset": self.plugin("asset", source),
        }
        entries["route"]["settings"].update(duplicate_route=True, duplicate_tool=True)
        entries["tool"]["settings"]["duplicate_tool"] = True
        startup = Mock()
        host = self.host()
        host.load(entries, replace(self.services, list_jobs=startup))

        startup.assert_not_called()
        self.assertEqual(host.tools, ())
        self.assertNotIn('/plugin-assets/', host.render_assets(PAGE))
        log = host.log_path.read_text(encoding="utf-8")
        self.assertIn("route plugin failed during registration: duplicate HTTP route", log)
        self.assertIn("tool plugin failed during registration: duplicate MCP tool name", log)
        self.assertIn("asset plugin failed during registration: duplicate static asset", log)

    def test_tool_names_are_reserved_only_after_successful_activation(self):
        source = '''
        HOST_API_VERSION = 1

        def register(host):
            host.add_mcp_tools({host.settings["suffix"]: lambda: host.settings["mode"]})
        '''
        failed = self.plugin("alpha", source)
        failed["settings"].update(suffix="beta_read", mode="fail")
        ready = self.plugin("alpha_beta", source)
        ready["settings"]["suffix"] = "read"
        activate = Mock(side_effect=RuntimeError("private activation failure"))

        def prepare(settings, services):
            return services, activate if settings["mode"] == "fail" else None

        host = self.host()
        host.load({"alpha": failed, "alpha_beta": ready}, self.services, prepare=prepare)

        activate.assert_called_once()
        self.assertEqual([name for name, _ in host.tools], ["alpha_beta_read"])
        self.assertEqual(host.tools[0][1](), "fixture")
        log = host.log_path.read_text(encoding="utf-8")
        self.assertIn("alpha plugin failed during startup: RuntimeError", log)
        self.assertNotIn("private activation failure", log)
        self.assertNotIn("alpha_beta plugin failed", log)

    def test_rejected_router_does_not_leave_validators(self):
        from fastapi import APIRouter
        from aichat.server.plugin_host import PluginRegistration, RegistrationError

        host = PluginRegistration("sample", None, {}, None, None, None)
        router = APIRouter()
        router.add_api_route("/one", lambda: "ok", methods=["GET"])
        router.add_api_websocket_route("/two", lambda: None)
        with self.assertRaises(RegistrationError):
            host.add_routes(router, service_auth={("GET", "/one"): lambda request: True})
        registration = host.finalize()
        self.assertEqual(registration.routes, ())
        self.assertEqual(registration.service_auth, ())

    def test_service_validator_uses_first_matching_route(self):
        source = '''
        from fastapi import APIRouter

        HOST_API_VERSION = 1

        def register(host):
            router = APIRouter()
            router.add_api_route("/items/{name}", lambda name: {"name": name})
            router.add_api_route("/items/status", lambda: {"service": True})
            host.add_routes(router, service_auth={("GET", "/items/status"): lambda request: True})
        '''
        host = self.host()
        host.load({"fixture": self.plugin("fixture", source)}, self.services)
        local = TestClient(self.web(host), base_url="http://127.0.0.1:8338", client=("127.0.0.1", 50300))
        url = "/api/plugins/fixture/items/status"

        self.assertEqual(local.get(url).status_code, 403)
        self.assertEqual(local.get(url, headers={"x-session-token": "browser-token"}).json(), {"name": "status"})

    def test_no_plugins_leaves_html_and_tool_registration_unchanged(self):
        empty = self.host()
        empty.load({}, self.services)
        self.assertEqual(empty.render_assets(PAGE), PAGE)
        self.assertFalse(empty.log_path.exists())
        self.assertEqual(empty.tools, ())
        self.assertFalse(any(route.path.startswith('/plugin-assets/') for route in self.web(empty).routes))

    def test_mcp_tool_is_available_on_the_http_server(self):
        host = self.host()
        host.load({'fixture': self.plugin('fixture')}, self.services)

        async def exercise_tools():
            server = mcp_bridge._create_server(8200, host.tools)
            self.assertIn('fixture_list_jobs', [tool.name for tool in await server.list_tools()])
            result = await server.call_tool('fixture_list_jobs', {})
            content = result[0] if isinstance(result, tuple) else result
            self.assertEqual(content[0].text, '[42]')

        asyncio.run(exercise_tools())
