"""Guard the dependency direction at the FastAPI router seam."""

import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
ROUTES = sorted((ROOT / "web_routes").glob("*.py"))
SERVICES = ("job_service", "job_watchdog", "router", "session_engine")
STORAGE = ("attachment_storage", "jobs", "rules", "schedules", "session_store", "store", "summaries")
TRANSPORT = {"app", "fastapi", "mcp", "mcp_bridge", "mcp_proxy", "readiness", "run", "starlette", "web_routes"}


class ImportDirectionTests(unittest.TestCase):
    def test_imports_point_down_from_transport_to_services_to_storage(self):
        checks = [(path, {"app", "run"}) for path in ROUTES]
        checks.extend(
            (ROOT / f"{module}.py", TRANSPORT | set(STORAGE))
            for module in SERVICES
        )
        checks.extend(
            (ROOT / f"{module}.py", TRANSPORT | set(SERVICES))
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
                    if path.stem == "jobs" and node.module == "job_watchdog" and {
                        alias.name for alias in node.names
                    } <= {"WatchdogConflict", "eligible", "public_state", "reset_state"}:
                        continue
                    modules = [node.module]
                else:
                    continue

                for module in modules:
                    if module.split(".", 1)[0] in forbidden:
                        violations.append(f"{path.relative_to(ROOT)}:{node.lineno} imports {module}")

        self.assertEqual(violations, [])
