import asyncio
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aichat.server import app, rules
from aichat.server.rules import RuleStore
from aichat.server.rules_text import StaleRulePreview
from aichat.server.security import SecurityMiddleware
from aichat.server.web_routes import sessions


BROWSER = {"x-session-token": "fixture-browser"}
AGENT = {"authorization": "Bearer fixture-agent"}
EXPORT = "/api/rules/export"
PREVIEW = "/api/rules/import/preview"
APPLY = "/api/rules/import/apply"


class RulesTextImportTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "rules.json"
        self.store = RuleStore(str(self.path))
        self.event = Mock()
        self.store.on_change(self.event)
        self.enterContext(patch.multiple(
            app, session_token="fixture-browser", config={"operator": {"identity": "Fixture Operator"}},
        ))
        api = FastAPI()
        api.state.rule_store = self.store
        api.include_router(sessions.build_router(
            app.session_handlers, missing_message=app._missing_message,
            broadcast=AsyncMock(), refresh_interval=lambda: 10, operator_for=app._browser_operator,
        ))
        api.add_middleware(
            SecurityMiddleware, port=8338, session_token="fixture-browser",
            resolve_agent=lambda token: token == "fixture-agent",
            ready_path="/ready", plugin_asset_prefix="/plugins/",
        )
        self.client = self.enterContext(TestClient(
            api, base_url="http://127.0.0.1:8338", client=("127.0.0.1", 50000),
        ))

    def seed(self, text, *, status="active", roles=()):
        row = self.store.propose(text, "Existing author", "Existing reason",
                                 initial_status=status, roles=list(roles))
        self.event.reset_mock()
        return row

    def preview(self, text):
        return self.client.post(PREVIEW, headers=BROWSER, json={"text": text})

    def apply(self, text, epoch):
        return self.client.post(APPLY, headers=BROWSER, json={"text": text, "epoch": epoch})

    def test_export_round_trip_with_bom_crlf_and_unicode_is_read_only(self):
        self.seed("Check 🧪", roles=["WoRkEr"])
        self.seed("Shared")
        self.seed("Draft", status="draft", roles=["Custom"])
        exported = self.client.get(EXPORT, headers=BROWSER)
        self.assertEqual(200, exported.status_code)
        self.assertEqual('attachment; filename="aichat-rules.txt"', exported.headers["content-disposition"])
        self.assertEqual("text/plain; charset=utf-8", exported.headers["content-type"])
        self.assertEqual("#worker Check 🧪\n#all Shared\n", exported.text)
        text = "\ufeff\r\n" + exported.text.replace("\n", "\r\n\r\n")
        before = self.path.read_bytes()
        preview = self.preview(text).json()
        self.assertEqual({"added": 0, "archived": 0, "changed": 0, "unchanged": 2}, preview["summary"])
        self.assertEqual({"epoch": 2, "active_count": 2, "changed": False}, self.apply(text, 2).json())
        self.assertEqual(before, self.path.read_bytes())
        self.event.assert_not_called()

    def test_profile_group_text_round_trip(self):
        self.seed("Check", roles=["Release Team"])
        self.assertEqual(self.client.get(EXPORT, headers=BROWSER).text, "#release%20team Check\n")

    def test_reorder_role_change_retirement_and_add_persist_in_one_write(self):
        first = self.seed("First", roles=["WoRkEr"])
        draft = self.seed("Draft", status="draft")
        moved = self.seed("Moved", roles=["Worker"])
        pending = self.seed("Pending", status="pending")
        retired = self.seed("Retire")
        history = self.seed("Prior history")
        self.store.deactivate(history["id"])
        history = self.store.get(history["id"])
        self.event.reset_mock()
        text = "#leader Moved\n#worker First\n#all Added"
        before = self.path.read_bytes()
        epoch = self.store.epoch
        preview = self.preview(text).json()
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual({"added": 1, "archived": 1, "changed": 2, "unchanged": 0}, preview["summary"])
        self.assertEqual([
            ("role", 2, 1, "#worker", "#leader"),
            ("reorder", 1, 2, "#worker", "#worker"),
            ("add", None, 3, None, "#all"),
            ("archive", 3, None, "#all", None),
        ], [tuple(change[key] for key in ("kind", "old_line", "new_line", "old_tag", "new_tag"))
            for change in preview["changes"]])
        with patch.object(rules, "write_json_document", wraps=rules.write_json_document) as write:
            self.assertEqual({"epoch": epoch + 1, "active_count": 3, "changed": True},
                             self.apply(text, preview["epoch"]).json())
            write.assert_called_once()

        restored = RuleStore(str(self.path))
        self.assertEqual(self.store.list_all(), restored.list_all())
        self.assertEqual(self.store.epoch, restored.epoch)
        self.assertEqual(dict(moved, roles=["leader"]), restored.get(moved["id"]))
        self.assertEqual(first, restored.get(first["id"]))
        self.assertEqual(draft, restored.get(draft["id"]))
        self.assertEqual(pending, restored.get(pending["id"]))
        self.assertEqual(history, restored.get(history["id"]))
        self.assertEqual("archived", restored.get(retired["id"])["status"])
        self.assertEqual("Fixture Operator", restored.get(history["id"] + 1)["author"])
        self.event.assert_called_once_with("import", {"rules": restored.list_all()})
        with patch.object(app, "_broadcast", new_callable=AsyncMock) as broadcast:
            asyncio.run(app.broadcast_rule(*self.event.call_args.args))
        self.assertEqual({"type": "rules", "data": restored.list_all()},
                         json.loads(broadcast.await_args.args[0]))
        active = self.client.get("/api/rules/active", headers=BROWSER)
        self.assertEqual(["Moved", "First", "Added"], active.json()["rules"])
        agent_active = self.client.get("/api/rules/active", headers=AGENT)
        self.assertEqual(["Added"], agent_active.json()["rules"])

    def test_insert_and_archive_do_not_report_moves_among_survivors(self):
        for text in ("One", "Retire", "Two"):
            self.seed(text)
        changes = self.preview("#all New\n#all One\n#all Two").json()["changes"]
        self.assertEqual(["add", "unchanged", "unchanged", "archive"], [row["kind"] for row in changes])

    def test_exact_tags_match_first_and_ambiguous_role_changes_do_not_reuse_ids(self):
        one = self.seed("Same", roles=["Worker"])
        other = self.seed("Same", roles=["Leader"])
        ambiguous = self.preview("#all Same").json()["changes"]
        self.assertEqual(["add", "archive", "archive"], [row["kind"] for row in ambiguous])
        text = "#leader Same\n#all Same"
        exact = self.preview(text).json()
        self.assertEqual(["reorder", "role"], [row["kind"] for row in exact["changes"]])
        self.assertTrue(self.apply(text, exact["epoch"]).json()["changed"])
        self.assertEqual(self.store.get(one["id"])["roles"], [])
        self.assertEqual(self.store.get(other["id"]), other)

    def test_validation_counts_unicode_code_points_and_reports_source_lines(self):
        exactly = "#all " + "🧪" * 159
        epoch = self.store.epoch
        self.assertEqual(200, self.preview(exactly).status_code)
        self.assertEqual(200, self.apply(exactly, epoch).status_code)
        before = self.path.read_bytes()
        self.event.reset_mock()
        text = f"\ufeff{exactly}\r\n\r\n{exactly}\n{exactly}🧪\nwrong Bad\n#leader \n#worker a\rb"
        preview = self.preview(text)
        self.assertEqual(422, preview.status_code)
        self.assertEqual([3, 4, 5, 6, 7], [err["line"] for err in preview.json()["errors"]])
        self.assertIn("160/159", preview.json()["errors"][1]["message"])
        for invalid in ("", "\ufeff\n  \r\n", "#all a\x00b", "#all a\u2028b", "#all \ud800"):
            with self.subTest(invalid=invalid):
                response = self.client.post(
                    PREVIEW, headers=BROWSER,
                    content=json.dumps({"text": invalid}, ensure_ascii=True).encode("ascii"),
                )
                self.assertEqual(422, response.status_code)
        self.assertEqual(422, self.apply(exactly, True).status_code)
        self.assertEqual(422, self.apply(text, self.store.epoch).status_code)
        self.assertEqual(before, self.path.read_bytes())
        self.event.assert_not_called()

    def test_unrepresentable_active_rules_identify_each_rule_without_mutation(self):
        serials = [
            self.seed("Multi", roles=["Worker", "Leader"]),
            self.seed("Custom", roles=["Observer"]),
            self.seed("x" * 160),
            self.seed("Duplicate"),
            self.seed("Duplicate"),
        ]
        before = self.path.read_bytes()
        attempts = (
            self.client.get(EXPORT, headers=BROWSER),
            self.preview("#all Replacement"),
            self.apply("#all Replacement", self.store.epoch),
        )
        for response in attempts:
            self.assertEqual(422, response.status_code)
            errors = response.json()["errors"]
            self.assertEqual([1, 3, 5], [entry["line"] for entry in errors])
            for entry in errors:
                self.assertIn(f"Active rule #{serials[entry['line'] - 1]['id']}:", entry["message"])
        self.assertEqual(before, self.path.read_bytes())
        self.event.assert_not_called()

    def test_previews_are_stale_after_edit_and_only_one_concurrent_import_commits(self):
        rule = self.seed("Before")
        old_epoch = self.preview("#all First").json()["epoch"]
        self.store.edit(rule["id"], "Edited")
        self.event.reset_mock()
        self.assertEqual(409, self.apply("#all First", old_epoch).status_code)
        self.event.assert_not_called()
        current_epoch = self.store.epoch

        def attempt(text):
            try:
                return self.store.apply_text(text, current_epoch, "Operator")["changed"]
            except StaleRulePreview:
                return False

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertEqual([False, True], sorted(executor.map(attempt, ("#all One", "#all Two"))))
        self.assertEqual(current_epoch + 1, self.store.epoch)
        self.event.assert_called_once()

    def test_write_failure_keeps_disk_state_epoch_and_next_id_and_allows_retry(self):
        old = self.seed("Old")
        before = self.path.read_bytes()
        epoch = self.store.epoch
        text = "#leader Replacement"
        with (patch("aichat.common.atomic_io.os.replace", side_effect=OSError("fixture write failure")),
              self.assertLogs("aichat.server.web_routes.rules", level="ERROR")):
            self.assertEqual(500, self.apply(text, epoch).status_code)
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual([old], self.store.list_all())
        self.assertEqual(epoch, self.store.epoch)
        self.assertEqual([self.path], list(self.path.parent.iterdir()))
        self.event.assert_not_called()
        self.assertTrue(self.apply(text, epoch).json()["changed"])
        self.assertEqual("Replacement", self.store.get(old["id"] + 1)["text"])

    def test_only_authenticated_browsers_and_agents_can_export(self):
        self.seed("Existing", roles=["Worker"])
        self.seed("Draft", status="draft")
        before = self.path.read_bytes()
        for headers in (BROWSER, AGENT):
            response = self.client.get(EXPORT, headers=headers)
            self.assertEqual(200, response.status_code)
            self.assertEqual("#worker Existing\n", response.text)
            self.assertEqual('attachment; filename="aichat-rules.txt"', response.headers["content-disposition"])
        self.assertEqual(403, self.client.get(EXPORT).status_code)
        self.assertEqual(403, self.client.get(EXPORT, headers={"authorization": "Bearer unknown"}).status_code)
        self.assertEqual(before, self.path.read_bytes())
        self.event.assert_not_called()

    def test_only_browser_operator_can_preview_or_apply(self):
        self.seed("Existing")
        before = self.path.read_bytes()
        for headers in ({}, AGENT, BROWSER | AGENT, BROWSER | {"x-agent-token": "fixture-agent"},
                        BROWSER | {"forwarded": "for=127.0.0.1"},
                        BROWSER | {"origin": "http://example.invalid"}):
            with self.subTest(headers=headers):
                self.assertEqual(403, self.client.post(PREVIEW, headers=headers, json={"text": "#all New"}).status_code)
                self.assertEqual(403, self.client.post(APPLY, headers=headers,
                                                      json={"text": "#all New", "epoch": 1}).status_code)
        query_token = {"token": BROWSER["x-session-token"]}
        self.assertEqual(403, self.client.post(PREVIEW, params=query_token, json={"text": "#all New"}).status_code)
        self.assertEqual(403, self.client.post(APPLY, params=query_token,
                                              json={"text": "#all New", "epoch": 1}).status_code)
        self.assertEqual(before, self.path.read_bytes())
        self.event.assert_not_called()
