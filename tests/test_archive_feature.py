import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aichat.server import app
from aichat.server import archive
from aichat.jobs.jobs import JobStore
from aichat.server.registry import RuntimeRegistry
from aichat.server.rules import RuleStore
from aichat.server.security import SecurityMiddleware
from aichat.server.store import MessageStore
from aichat.server.summaries import SummaryStore


def make_stores(root: Path):
    return (
        MessageStore(str(root / "messages.jsonl")),
        JobStore(str(root / "jobs.json")),
        RuleStore(str(root / "rules.json")),
        SummaryStore(str(root / "summaries.json")),
    )


def seed_history(store: MessageStore, jobs: JobStore, rules: RuleStore, summaries: SummaryStore):
    root = store.add(
        "ben",
        "Need a tighter review loop.",
        channel="planning",
        uid="msg-root",
        timestamp=100.0,
        time_str="00:01:40",
    )
    store.add(
        "codex",
        "Start with archive round-trip coverage.",
        channel="planning",
        reply_to=root["id"],
        uid="msg-reply",
        timestamp=101.0,
        time_str="00:01:41",
        metadata={"source": "test"},
        sender_kind="agent",
        sender_identity="recorded-agent-identity",
        sender_base="codex",
    )

    job = jobs.create(
        title="Review archive import",
        job_type="job",
        channel="planning",
        created_by="ben",
        assignee="codex",
        body="Check merge behavior and dedup.",
        uid="job-1",
        status="archived",
        created_at=200.0,
        updated_at=250.0,
    )
    jobs.add_message(
        job["id"],
        sender="codex",
        text="Imported job messages should keep identity.",
        uid="job-msg-1",
        timestamp=201.0,
        time_str="00:03:21",
    )
    # Restore updated_at (add_message bumps it to now)
    with jobs._lock:
        for j in jobs._jobs:
            if j["id"] == job["id"]:
                j["updated_at"] = 250.0
                jobs._save()
                break

    active = rules.propose("Keep archive imports merge-only.", "ben", "Avoid destructive merges.", roles=["Architect"])
    rules.activate(active["id"])
    archived = rules.propose("Archive stale imported proposals.", "ben", "Keep the active set tight.")
    rules.activate(archived["id"])
    rules.deactivate(archived["id"])

    summaries.write(
        "general",
        "General summary.",
        "ben",
        uid="summary-general",
        updated_at=300.0,
    )
    summaries.write(
        "planning",
        "Planning summary.",
        "ben",
        uid="summary-planning",
        updated_at=301.0,
    )


class ArchiveRoundTripTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source_store, self.source_jobs, self.source_rules, self.source_summaries = make_stores(self.root / "source")
        self.target_store, self.target_jobs, self.target_rules, self.target_summaries = make_stores(self.root / "target")

    def test_round_trip_preserves_distinct_expanded_channel_names(self):
        long_name = 'x' * 99 + 'z'
        names = ['.config', 'release.v2', 'release_v2', 'release-v2', long_name, 'legacy-' + 'y' * 22]
        for name in [*names, 'RELEASE.V2']:
            self.source_store.add('Ben', f'Message on {name}', channel=name)
            self.source_jobs.create(title='Review', job_type='job', channel=name, created_by='Ben')
            self.source_summaries.write(name, f'Summary for {name}', 'Ben')

        blob = archive.build_export(
            self.source_store, self.source_jobs, self.source_rules, self.source_summaries, app_version='test',
        )
        channels = ['general']
        report = archive.import_archive(
            blob, self.target_store, self.target_jobs, self.target_rules, self.target_summaries,
            channels, max_channels=10, can_restore_jobs=lambda: True,
        )

        self.assertTrue(report['ok'])
        self.assertEqual(channels, ['general', *names])
        self.assertEqual(report['channels']['remapped'], [])
        for name in names:
            with self.subTest(name=name):
                self.assertIn(f'Message on {name}', [
                    record['text'] for record in self.target_store.get_recent(10, channel=name)
                ])
                self.assertIn(name, [job['channel'] for job in self.target_jobs.list_all()])
                self.assertTrue(self.target_summaries.get(name)['text'].startswith('Summary for '))
        self.assertEqual(len(self.target_store.get_recent(10, channel='release.v2')), 2)
        self.assertIsNone(self.target_summaries.get('RELEASE.V2'))

    def test_malformed_rule_cannot_broaden_audience_or_block_next_record(self):
        blob = archive.build_export(
            self.source_store, self.source_jobs, self.source_rules, self.source_summaries, app_version="test",
        )
        output = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(blob)) as source, zipfile.ZipFile(output, "w") as target:
            for name in source.namelist():
                if name != "rules.json":
                    target.writestr(name, source.read(name))
            target.writestr("rules.json", json.dumps([
                {"uid": "bad", "text": "Restricted", "status": "active", "roles": "Leader"},
                {"uid": "ok", "text": "Valid", "status": "active", "roles": ["Leader"]},
            ]))
        report = archive.import_archive(
            output.getvalue(), self.target_store, self.target_jobs, self.target_rules, self.target_summaries,
            ["general"], can_restore_jobs=lambda: True,
        )
        self.assertEqual(report["sections"]["rules"]["conflicts"], 1)
        self.assertEqual(self.target_rules.active_list()["rules"], ["Valid"])
        self.assertEqual(self.target_rules.list_all()[0]["roles"], ["Leader"])

    def test_round_trip_preserves_identity_status_and_dedup(self):
        seed_history(self.source_store, self.source_jobs, self.source_rules, self.source_summaries)

        blob = archive.build_export(
            self.source_store,
            self.source_jobs,
            self.source_rules,
            self.source_summaries,
            app_version="test",
        )

        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            self.assertEqual(
                set(zf.namelist()),
                {"manifest.json", "messages.jsonl", "jobs.json", "rules.json", "summaries.json"},
            )
            manifest = json.loads(zf.read("manifest.json"))

        self.assertEqual(manifest["schema_version"], archive.SCHEMA_VERSION)
        self.assertEqual(manifest["product"], "dchatroom")
        self.assertEqual(
            manifest["counts"],
            {"messages": 2, "jobs": 1, "rules": 2, "summaries": 2},
        )

        channel_list = ["general"]
        report = archive.import_archive(
            blob,
            self.target_store,
            self.target_jobs,
            self.target_rules,
            self.target_summaries,
            channel_list,
            max_channels=8,
            can_restore_jobs=lambda: True,
        )

        self.assertTrue(report["ok"])
        self.assertEqual(report["sections"]["messages"]["created"], 2)
        self.assertEqual(report["sections"]["jobs"]["created"], 1)
        self.assertEqual(report["sections"]["rules"]["created"], 2)
        self.assertEqual(report["sections"]["summaries"]["created"], 2)
        self.assertIn("planning", channel_list)
        self.assertIn("planning", report["channels"]["created"])

        imported_messages = self.target_store.get_recent(10)
        self.assertEqual(imported_messages[0]["uid"], "msg-root")
        self.assertEqual(imported_messages[0]["timestamp"], 100.0)
        self.assertNotIn("sender_kind", imported_messages[0])
        self.assertEqual(imported_messages[1]["uid"], "msg-reply")
        self.assertEqual(imported_messages[1]["reply_to"], imported_messages[0]["id"])
        self.assertEqual(imported_messages[1]["metadata"]["source"], "test")
        self.assertEqual(imported_messages[1]["sender_kind"], "agent")
        self.assertEqual(imported_messages[1]["sender_identity"], "recorded-agent-identity")
        self.assertEqual(imported_messages[1]["sender_base"], "codex")

        imported_jobs = self.target_jobs.list_all()
        self.assertEqual(len(imported_jobs), 1)
        self.assertEqual(imported_jobs[0]["uid"], "job-1")
        self.assertEqual(imported_jobs[0]["status"], "archived")
        self.assertEqual(imported_jobs[0]["updated_at"], 250.0)
        self.assertEqual(imported_jobs[0]["messages"][0]["uid"], "job-msg-1")
        self.assertEqual(imported_jobs[0]["messages"][0]["timestamp"], 201.0)

        imported_rules = {rule["text"]: rule for rule in self.target_rules.list_all()}
        self.assertEqual(imported_rules["Keep archive imports merge-only."]["status"], "active")
        self.assertEqual(imported_rules["Archive stale imported proposals."]["status"], "archived")
        self.assertEqual(imported_rules["Keep archive imports merge-only."]["roles"], ["Architect"])
        self.assertEqual({r["uid"] for r in self.source_rules.list_all()},
                         {r["uid"] for r in self.target_rules.list_all()})
        self.assertGreater(self.target_rules.epoch, 0)

        planning_summary = self.target_summaries.get("planning")
        self.assertIsNotNone(planning_summary)
        self.assertEqual(planning_summary["uid"], "summary-planning")
        self.assertEqual(planning_summary["updated_at"], 301.0)

        epoch_before = self.target_rules.epoch
        second_report = archive.import_archive(
            blob,
            self.target_store,
            self.target_jobs,
            self.target_rules,
            self.target_summaries,
            channel_list,
            max_channels=8,
            can_restore_jobs=lambda: True,
        )
        self.assertTrue(second_report["ok"])
        self.assertEqual(second_report["sections"]["messages"]["duplicates"], 2)
        self.assertEqual(second_report["sections"]["jobs"]["duplicates"], 1)
        self.assertEqual(second_report["sections"]["rules"]["duplicates"], 2)
        self.assertEqual(self.target_rules.epoch, epoch_before)

    def test_remaps_imported_breadcrumb_for_existing_job_uuid(self):
        source_job = self.source_jobs.create("Shared", "job", "general", "ben", uid="shared-job")
        unrelated = self.target_jobs.create("Unrelated", "job", "general", "ben")
        target_job = self.target_jobs.create("Shared", "job", "general", "ben", uid="shared-job")
        self.assertEqual(unrelated["id"], source_job["id"])
        self.assertNotEqual(target_job["id"], source_job["id"])
        self.source_store.add("system", "Shared job", "job_created", uid="shared-breadcrumb",
                              metadata={"job_id": source_job["id"]})
        self.target_store.add("system", "Local job", "job_created", uid="local-breadcrumb",
                              metadata={"job_id": unrelated["id"]})

        blob = archive.build_export(self.source_store, self.source_jobs, self.source_rules,
                                    self.source_summaries, app_version="test")
        report = archive.import_archive(blob, self.target_store, self.target_jobs,
                                        self.target_rules, self.target_summaries, ["general"], can_restore_jobs=lambda: True)

        self.assertTrue(report["ok"])
        self.assertEqual(report["sections"]["jobs"]["duplicates"], 1)
        self.assertEqual(len(self.target_jobs.list_all()), 2)
        reloaded = MessageStore(str(self.root / "target" / "messages.jsonl"))
        links = {msg["uid"]: msg["metadata"]["job_id"] for msg in reloaded.get_recent()}
        self.assertEqual(links, {"local-breadcrumb": unrelated["id"],
                                 "shared-breadcrumb": target_job["id"]})

    def test_imported_breadcrumb_without_a_matching_job_does_not_link_to_local_job(self):
        unrelated = self.target_jobs.create("Unrelated", "job", "general", "ben")
        self.source_store.add("system", "Deleted job", "job_created", uid="deleted-breadcrumb",
                              metadata={"job_id": unrelated["id"], "source": "archive"})

        blob = archive.build_export(self.source_store, self.source_jobs, self.source_rules,
                                    self.source_summaries, app_version="test")
        archive.import_archive(blob, self.target_store, self.target_jobs,
                               self.target_rules, self.target_summaries, ["general"], can_restore_jobs=lambda: True)

        reloaded = MessageStore(str(self.root / "target" / "messages.jsonl"))
        self.assertEqual(reloaded.get_recent()[0]["metadata"], {"source": "archive"})

    def test_restore_preserves_custom_job_order_and_keeps_local_order(self):
        first = self.source_jobs.create("First", "job", "general", "ben")
        second = self.source_jobs.create("Second", "job", "general", "ben")
        self.source_jobs.reorder("open", [first["id"], second["id"]])
        local_first = self.target_jobs.create("Local first", "job", "general", "ben")
        local_second = self.target_jobs.create("Local second", "job", "general", "ben")
        self.target_jobs.reorder("open", [local_first["id"], local_second["id"]])

        blob = archive.build_export(self.source_store, self.source_jobs, self.source_rules,
                                    self.source_summaries, app_version="test")
        for _ in range(2):
            archive.import_archive(blob, self.target_store, self.target_jobs,
                                   self.target_rules, self.target_summaries, ["general"], can_restore_jobs=lambda: True)

        jobs = JobStore(str(self.root / "target" / "jobs.json")).list_all(status="open")
        self.assertEqual([job["title"] for job in sorted(jobs, key=lambda job: -job["sort_order"])],
                         ["First", "Second", "Local first", "Local second"])

    def test_restore_keeps_suggestion_resolution_from_job_endpoint(self):
        job = self.source_jobs.create("Review", "job", "general", "ben")
        resolved = ("dismissed", "accepted")
        with patch.object(app, "jobs", self.source_jobs):
            for resolution in resolved:
                message = self.source_jobs.add_message(job["id"], "codex", resolution, msg_type="suggestion")
                request = Mock(json=AsyncMock(return_value={"resolution": resolution}))
                self.assertEqual(asyncio.run(app.job_write_handlers.resolve_job_message(job["id"], message["id"], request)),
                                 {"ok": True, "resolution": resolution})
        self.source_jobs.add_message(job["id"], "codex", "Pending", msg_type="suggestion")

        blob = archive.build_export(self.source_store, self.source_jobs, self.source_rules,
                                    self.source_summaries, app_version="test")
        archive.import_archive(blob, self.target_store, self.target_jobs,
                               self.target_rules, self.target_summaries, ["general"], can_restore_jobs=lambda: True)

        restored = JobStore(str(self.root / "target" / "jobs.json")).list_all()[0]["messages"]
        self.assertEqual([message.get("resolved") for message in restored], [*resolved, None])
        self.assertTrue(all(message["type"] == "suggestion" for message in restored))

    def test_rejects_newer_schema_version(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "manifest.json",
                json.dumps(
                    {
                        "schema_version": archive.SCHEMA_VERSION + 1,
                        "archive_id": "future-archive",
                        "created_at": "2099-01-01T00:00:00Z",
                    }
                ),
            )

        report = archive.import_archive(
            buf.getvalue(),
            self.target_store,
            self.target_jobs,
            self.target_rules,
            self.target_summaries,
            ["general"],
            max_channels=8,
        )

        self.assertFalse(report["ok"])
        self.assertIn("unsupported archive schema_version", report["error"])


class ImportExportApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store, self.jobs, self.rules, self.summaries = make_stores(self.root / "appdata")
        # Don't seed — import target should be empty so imported records are new

        self._saved = {
            "store": getattr(app, "store", None),
            "jobs": getattr(app, "jobs", None),
            "rules": getattr(app, "rules", None),
            "summaries": getattr(app, "summaries", None),
            "config": getattr(app, "config", None),
            "room_settings": dict(getattr(app, "room_settings", {})),
        }

        app.store = self.store
        app.jobs = self.jobs
        app.rules = self.rules
        app.summaries = self.summaries
        app.config = {"server": {"data_dir": str(self.root / "appdata"), "version": "test"}}
        app.room_settings = {
            "title": "aiChat",
            "username": "user",
            "font": "sans",
            "channels": ["general"],
            "history_limit": "all",
            "contrast": "normal",
            "custom_roles": [],
        }

        def restore():
            app.store = self._saved["store"]
            app.jobs = self._saved["jobs"]
            app.rules = self._saved["rules"]
            app.summaries = self._saved["summaries"]
            app.config = self._saved["config"]
            app.room_settings = self._saved["room_settings"]

        self.addCleanup(restore)
        api = FastAPI()
        api.include_router(app.messaging_router)
        self.lifecycle = Mock()
        self.registry = RuntimeRegistry(str(self.root / "registry"), record_lifecycle=self.lifecycle)
        self.registry.seed({"codex": {}})
        self.enterContext(patch.object(app, "registry", self.registry))
        self.reload = self.enterContext(patch.object(app, "_broadcast", new_callable=AsyncMock))
        self.enterContext(patch.object(app, "broadcast_settings", new_callable=AsyncMock))
        self.settings_save = self.enterContext(patch.object(app, "_save_settings"))
        self.store_events = Mock()
        self.store.on_message(self.store_events)
        self.jobs.on_change(self.store_events)
        self.rules.on_change(self.store_events)
        api.add_middleware(
            SecurityMiddleware, port=80, session_token="fixture-browser",
            resolve_agent=self.registry.resolve_token, ready_path="/ready", plugin_asset_prefix="/plugins/",
            archive_job_authorizer=app._archive_job_authorizer,
        )
        self.client = self.enterContext(TestClient(
            api, base_url="http://localhost", client=("127.0.0.1", 50000),
        ))
        self.browser = {"X-Session-Token": "fixture-browser"}

    def register_leader(self, name="fixture-leader"):
        registration = self.registry.register("codex", requested_name=name)
        self.set_authority(registration, True)
        return registration

    def set_authority(self, registration, enabled):
        self.registry.set_leader_authority(
            registration["name"], registration["identity_id"], enabled, role="Leader",
        )

    @staticmethod
    def bearer(registration):
        return {"Authorization": f"Bearer {registration['token']}"}

    def archive_file(self, *, include_jobs=True):
        source = make_stores(self.root / "source")
        seed_history(*source)
        store, jobs, rules, summaries = source
        blob = archive.build_export(store, jobs if include_jobs else None, rules, summaries, app_version="test")
        return {"file": ("history.zip", blob)}

    def snapshot(self):
        return {
            path.relative_to(self.root): path.read_bytes()
            for folder in ("appdata", "registry")
            for path in (self.root / folder).rglob("*") if path.is_file()
        }

    def assert_denied_without_effects(self, files, headers):
        before = self.snapshot()
        jobs_before = self.jobs.list_all()
        with self.registry._lock:
            last_seen = {name: instance.last_seen for name, instance in self.registry._instances.items()}
        channels = list(app.room_settings["channels"])
        self.lifecycle.reset_mock()
        response = self.client.post("/api/import", files=files, headers=headers)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.snapshot(), before)
        with self.registry._lock:
            self.assertEqual({name: instance.last_seen for name, instance in self.registry._instances.items()},
                             last_seen)
        self.assertEqual(self.store.get_recent(), [])
        self.assertEqual(self.jobs.list_all(), jobs_before)
        self.assertEqual(self.rules.list_all(), [])
        self.assertEqual(self.summaries.get_all(), {})
        self.assertEqual(app.room_settings["channels"], channels)
        self.lifecycle.assert_not_called()
        self.store_events.assert_not_called()
        self.settings_save.assert_not_called()
        self.reload.assert_not_awaited()

    def test_export_endpoint_returns_zip_with_manifest(self):
        seed_history(self.store, self.jobs, self.rules, self.summaries)
        response = self.client.get("/api/export", headers=self.browser)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "application/zip")
        self.assertRegex(response.headers["Content-Disposition"],
                         r'^attachment; filename="dchatroom-export-\d{8}-\d{6}\.zip"$')

        with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
            manifest = json.loads(zf.read("manifest.json"))

        self.assertEqual(manifest["counts"]["messages"], 2)
        self.assertEqual(manifest["counts"]["jobs"], 1)

    def test_leader_import_merges_archive_and_retries_by_uid(self):
        files = self.archive_file()
        headers = self.bearer(self.register_leader())
        response = self.client.post("/api/import", files=files, headers=headers)

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertIn("planning", app.room_settings["channels"])
        self.assertEqual(payload["sections"]["messages"]["created"], 2)
        self.assertEqual(payload["sections"]["jobs"]["created"], 1)

        retry = self.client.post("/api/import", files=files, headers=headers)
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(retry.json()["sections"]["jobs"]["duplicates"], 1)
        self.assertEqual(len(self.jobs.list_all()), 1)

    def test_job_archive_denies_insufficient_credentials_without_effects(self):
        files = self.archive_file()
        worker = self.registry.register("codex", requested_name="fixture-worker")
        pending = self.register_leader("fixture-pending")
        with self.registry._lock:
            self.registry._instances[pending["name"]].state = "pending"
        revoked = self.register_leader("fixture-revoked")
        self.set_authority(revoked, False)
        retired = self.register_leader("fixture-retired")
        self.registry.retire_authenticated(retired["token"])
        reclaimable = self.register_leader("fixture-reclaimable")
        self.registry.deregister(reclaimable["name"], reclaimable=True)

        for label, headers in [
            ("browser", self.browser),
            ("worker with browser", {**self.browser, **self.bearer(worker)}),
            ("pending", self.bearer(pending)),
            ("revoked", self.bearer(revoked)),
            ("retired", self.bearer(retired)),
            ("reclaimable", self.bearer(reclaimable)),
            ("invalid token", {"Authorization": "Bearer fixture-invalid"}),
        ]:
            with self.subTest(label=label):
                self.assert_denied_without_effects(files, headers)
        self.assertFalse(self.registry.is_active_identity(reclaimable["identity_id"]))

        # Existing agent routes still resolve reclaimable tokens in the usual way.
        response = self.client.get("/api/messages", headers=self.bearer(reclaimable))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.registry.is_active_identity(reclaimable["identity_id"]))
        self.assertEqual(self.client.get("/api/export", headers=self.bearer(reclaimable)).status_code, 403)

    def test_invalid_bearer_is_denied_before_request_form_parsing(self):
        with patch.object(Request, "form", side_effect=AssertionError("unexpected form parsing")) as parse_form:
            self.assert_denied_without_effects(
                self.archive_file(), {"Authorization": "Bearer fixture-invalid"},
            )
        parse_form.assert_not_called()

    def test_known_job_uid_still_requires_leader(self):
        self.jobs.create("Already here", "job", "general", "user", uid="job-1")
        self.store_events.reset_mock()
        self.assert_denied_without_effects(self.archive_file(), self.browser)

    def test_job_free_archive_keeps_browser_authentication(self):
        files = self.archive_file(include_jobs=False)
        headers = self.bearer(self.register_leader())
        self.assert_denied_without_effects(files, headers)
        response = self.client.post("/api/import", files=files, headers=self.browser)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["sections"]["messages"]["created"], 2)
        self.assertEqual(self.jobs.list_all(), [])

    def test_import_admission_is_ordered_against_revocation(self):
        files = self.archive_file()
        for revoke_first, expected_status in ((True, 403), (False, 200)):
            with self.subTest(revoke_first=revoke_first):
                leader = self.register_leader(f"fixture-race-{expected_status}")
                headers = self.bearer(leader)
                boundary = Barrier(2, timeout=5)
                resume = Barrier(2, timeout=5)
                lookup = self.registry.resolve_archive_leader

                def pause_at_admission(token, *, expected_identity=None):
                    if expected_identity is None:
                        return lookup(token)
                    if revoke_first:
                        boundary.wait()
                        resume.wait()
                        return lookup(token, expected_identity=expected_identity)
                    admitted = lookup(token, expected_identity=expected_identity)
                    boundary.wait()
                    resume.wait()
                    return admitted

                with (
                    patch.object(self.registry, "resolve_archive_leader", side_effect=pause_at_admission),
                    ThreadPoolExecutor(max_workers=1) as pool,
                ):
                    before = self.snapshot()
                    request = pool.submit(self.client.post, "/api/import", files=files, headers=headers)
                    boundary.wait()
                    self.set_authority(leader, False)
                    resume.wait()
                    response = request.result(timeout=5)

                self.assertEqual(response.status_code, expected_status, response.text)
                if revoke_first:
                    # The deliberate revocation is the only expected disk change.
                    self.assertEqual(
                        {path: content for path, content in self.snapshot().items() if path.parts[0] == "appdata"},
                        {path: content for path, content in before.items() if path.parts[0] == "appdata"},
                    )
                    self.assertEqual(app.room_settings["channels"], ["general"])
                    self.assertEqual(self.store.get_recent(), [])
                    self.assertEqual(self.jobs.list_all(), [])
                    self.assertEqual(self.rules.list_all(), [])
                    self.assertEqual(self.summaries.get_all(), {})
                    self.store_events.assert_not_called()
                    self.settings_save.assert_not_called()
                    self.reload.assert_not_awaited()
                else:
                    self.assertEqual(response.json()["sections"]["jobs"]["created"], 1)

    def test_archive_service_denies_job_restore_by_default(self):
        files = self.archive_file()
        before = self.snapshot()
        channels = ["general"]
        with self.assertRaises(archive.ArchiveImportDenied):
            archive.import_archive(files["file"][1], self.store, self.jobs, self.rules, self.summaries, channels)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(channels, ["general"])
        self.store_events.assert_not_called()

    def test_import_endpoint_rejects_wrong_extension(self):
        response = self.client.post("/api/import", files={"file": ("history.txt", b"nope")}, headers=self.browser)

        self.assertEqual(response.status_code, 400)
        payload = response.json()
        self.assertIn("expected .zip", payload["error"])


if __name__ == "__main__":
    unittest.main()
