"""Guard the dependency direction at the FastAPI router seam."""

import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
ROUTES = sorted((ROOT / "dchatroom/server/web_routes").glob("*.py"))
SERVICES = {
    "dchatroom.jobs.job_service", "dchatroom.jobs.job_watchdog", "dchatroom.server.router",
    "dchatroom.sessions.session_engine",
}
STORAGE = {
    "dchatroom.common.attachment_storage", "dchatroom.jobs.jobs", "dchatroom.server.rules",
    "dchatroom.server.schedules", "dchatroom.sessions.session_store", "dchatroom.server.store",
    "dchatroom.server.summaries",
}
TRANSPORT = {
    "dchatroom.server.app", "dchatroom.server.mcp_bridge", "dchatroom.wrappers.mcp_proxy",
    "dchatroom.server.readiness", "dchatroom.server.run", "dchatroom.server.web_routes",
    "fastapi", "mcp", "starlette",
}


class ImportDirectionTests(unittest.TestCase):
    def test_imports_point_down_from_transport_to_services_to_storage(self):
        self.assertTrue(ROUTES)
        checks = [(path, {"dchatroom.server.app", "dchatroom.server.run"}) for path in ROUTES]
        checks.extend(
            (ROOT / f"{module.replace('.', '/')}.py", TRANSPORT | STORAGE)
            for module in SERVICES
        )
        checks.extend(
            (ROOT / f"{module.replace('.', '/')}.py", TRANSPORT | SERVICES)
            for module in STORAGE
        )

        violations = []
        for path, forbidden in checks:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    # JobStore still consumes these pure persistence helpers from
                    # the legacy watchdog module until the Jobs storage slice.
                    if path.stem == "jobs" and node.module == "dchatroom.jobs.job_watchdog" and {
                        alias.name for alias in node.names
                    } <= {"WatchdogConflict", "eligible", "public_state", "reset_state"}:
                        continue
                    modules = [node.module, *(f"{node.module}.{alias.name}" for alias in node.names)]
                else:
                    continue

                for module in modules:
                    if any(module == name or module.startswith(name + ".") for name in forbidden):
                        violations.append(f"{path.relative_to(ROOT)}:{node.lineno} imports {module}")

        self.assertEqual(violations, [])
