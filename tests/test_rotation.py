import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from fastapi.testclient import TestClient

from aichat.server import app
from aichat.jobs.job_service import JobService
from aichat.jobs.read_gateway import JobReadGateway
from aichat.jobs.jobs import JobStore
from aichat.server import mcp_bridge
from aichat.common import rotation
from aichat.server import run
from aichat.common.rotation import (
    DAY, SERVER_OUTPUT, RotationLimits, ServerLogStream, job_expiry_journal, maintain, maintain_logs,
)
from aichat.jobs.retention import eligible_job_archives
from aichat.server.store import MessageStore


NOW = 1_800_000_000


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "logs").mkdir()
        self.chat_path = self.root / "messages.jsonl"
        self.jobs_path = self.root / "jobs.json"
        self.chat = MessageStore(str(self.chat_path))
        self.jobs = JobStore(str(self.jobs_path), message_store=self.chat)

    def add_chat(self, text, age=0, **fields):
        return self.chat.add("tester", text, timestamp=NOW - age * DAY, **fields)

    def job(self, status, age, body=""):
        with patch("aichat.jobs.jobs.time.time", return_value=NOW - age * DAY):
            return self.jobs.create(status, "job", "general", "tester", status=status, body=body)

    def read_archive(self, path, member):
        with zipfile.ZipFile(path) as archive:
            self.assertEqual(set(archive.namelist()), {member, "manifest.json"})
            manifest = json.loads(archive.read("manifest.json"))
            payload = archive.read(member)
        self.assertEqual(manifest["product"], "aichat")
        self.assertEqual(manifest["sha256"], hashlib.sha256(payload).hexdigest())
        return payload

    def test_chat_age_keeps_ids_and_pages_live_history_after_restart(self):
        old = self.add_chat("archive me", age=8)
        kept = [self.add_chat(f"live {idx}", age=idx) for idx in (3, 2, 1)]
        path = self.chat.rotate(RotationLimits(), NOW)
        self.assertRegex(path.name, r"^messages-\d{8}-\d{8}-000001\.zip$")
        self.assertEqual(json.loads(self.read_archive(path, "messages.jsonl")), old)
        self.assertEqual(self.chat.get_before(kept[-1]["id"], 1), ([kept[1]], True))

        chat = MessageStore(str(self.chat_path))
        self.assertEqual(chat.get_before(kept[1]["id"], 1), ([kept[0]], False))
        self.assertEqual(chat.archive_for_id(old["id"]), path)
        self.assertEqual(chat.add("tester", "next")["id"], kept[-1]["id"] + 1)

    def test_chat_size_archives_oldest_until_at_most_half_the_limit(self):
        limits = RotationLimits(max_bytes=1400)
        messages = [self.add_chat("🔧" * 100, age=age) for age in (3, 2, 1, 0)]
        path = self.chat.rotate(limits, NOW)
        archived = [json.loads(line) for line in self.read_archive(path, "messages.jsonl").splitlines()]
        self.assertEqual(archived, messages[:-1])
        self.assertEqual(self.chat.get_recent(), messages[-1:])
        self.assertLessEqual(self.chat_path.stat().st_size, limits.max_bytes // 2)

    def test_both_triggers_archive_old_and_trim_recent_chat(self):
        limits = RotationLimits(max_bytes=1300)
        messages = [self.add_chat("x" * 300, age=age) for age in (9, 4, 3, 2, 1)]
        path = self.chat.rotate(limits, NOW)
        self.assertEqual([json.loads(line) for line in self.read_archive(path, "messages.jsonl").splitlines()],
                         messages[:-1])
        self.assertEqual(self.chat.get_recent(), messages[-1:])

    def test_jobs_apply_both_triggers_and_keep_active_and_todo(self):
        todo = self.job("open", 30)
        active = self.job("done", 30, "a" * 900)
        older = self.job("archived", 8)
        newer = self.job("archived", 1, "x" * 900)
        path = self.jobs.rotate(RotationLimits(max_bytes=1300), NOW)
        records = json.loads(self.read_archive(path, "jobs.json"))
        self.assertEqual([job["id"] for job in records], [older["id"], newer["id"]])
        reloaded = JobStore(str(self.jobs_path))
        self.assertEqual({job["id"] for job in reloaded.list_all()}, {active["id"], todo["id"]})
        self.assertEqual(reloaded.archive_for_id(newer["id"]), path)
        self.assertGreater(reloaded.create("next", "job", "general", "tester")["id"], newer["id"])

    def test_job_rotation_skips_existing_zip_and_reserved_expiry_name(self):
        job = self.job("archived", 8)
        directory = self.root / "archive"
        directory.mkdir()
        occupied = directory / "jobs-20270107-20270107-000001.zip"
        occupied.write_bytes(b"existing archive fixture")
        reserved = job_expiry_journal(directory / "jobs-20270107-20270107-000002.zip")
        reserved.write_text("expiry journal fixture", encoding="utf-8")

        published = self.jobs.rotate(RotationLimits(), NOW)

        self.assertEqual(published.name, "jobs-20270107-20270107-000003.zip")
        records = json.loads(self.read_archive(published, "jobs.json"))
        self.assertEqual([record["id"] for record in records], [job["id"]])
        self.assertEqual(occupied.read_bytes(), b"existing archive fixture")
        self.assertEqual(reserved.read_text(encoding="utf-8"), "expiry journal fixture")

    def test_age_uses_last_job_update_and_never_expires_operational_archives(self):
        recent = self.job("archived", 10)
        with patch("aichat.jobs.jobs.time.time", return_value=NOW):
            self.jobs.add_message(recent["id"], "tester", "fresh update")
        self.assertIsNone(self.jobs.rotate(RotationLimits(), NOW))
        old = self.job("archived", 10)
        job_zip = self.jobs.rotate(RotationLimits(), NOW)
        self.assertEqual(self.jobs.archive_for_id(old["id"]), job_zip)
        self.add_chat("old", age=10)
        chat_zip = self.chat.rotate(RotationLimits(), NOW)
        maintain_logs(self.root, RotationLimits(), NOW + 90 * DAY)
        self.assertTrue(job_zip.is_file())
        self.assertTrue(chat_zip.is_file())

    def test_failed_zip_verification_and_live_replace_leave_live_data_untouched(self):
        msg = self.add_chat("old", age=8)
        job = self.job("archived", 8)
        original_chat = self.chat_path.read_bytes()
        original_jobs = self.jobs_path.read_bytes()

        def bad_zip(path, *_):
            path.write_bytes(b"partial")
            raise zipfile.BadZipFile("fixture")

        with patch("aichat.common.rotation._verified_zip", side_effect=bad_zip):
            for store in (self.chat, self.jobs):
                with self.assertRaises(zipfile.BadZipFile):
                    store.rotate(RotationLimits(), NOW)
        with patch.object(self.chat, "_rewrite", side_effect=OSError("fixture")):
            with self.assertRaises(OSError):
                self.chat.rotate(RotationLimits(), NOW)
        self.assertEqual(self.chat_path.read_bytes(), original_chat)
        self.assertEqual(self.jobs_path.read_bytes(), original_jobs)
        self.assertEqual(self.chat.get_by_id(msg["id"]), msg)
        self.assertEqual(self.jobs.get(job["id"]), job)
        self.assertFalse(list((self.root / "archive").iterdir()))
        self.assertFalse(list(self.root.glob(".*.rotation")))
        self.assertIsNotNone(self.chat.rotate(RotationLimits(), NOW))

    def test_process_interruption_recovers_before_writes(self):
        self.add_chat("old", age=8)
        original = self.chat_path.read_bytes()
        with patch.object(self.chat, "_rewrite", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.chat.rotate(RotationLimits(), NOW)
        self.assertEqual(self.chat_path.read_bytes(), original)
        self.assertEqual(len(list((self.root / "archive").glob("*.zip"))), 1)
        chat = MessageStore(str(self.chat_path))
        self.assertEqual(chat.get_recent()[0]["text"], "old")
        self.assertFalse(list((self.root / "archive").iterdir()))

    def test_checksum_verification_failure_rolls_back_publication(self):
        self.add_chat("old", age=8)
        original = self.chat_path.read_bytes()
        write_chunks = rotation._write_chunks

        def write_with_wrong_digest(stream, chunks):
            write_chunks(stream, chunks)
            return "0" * 64

        with patch("aichat.common.rotation._write_chunks", side_effect=write_with_wrong_digest):
            with self.assertRaisesRegex(ValueError, "Rotation archive payload failed verification"):
                self.chat.rotate(RotationLimits(), NOW)

        self.assertEqual(self.chat_path.read_bytes(), original)
        self.assertFalse(rotation.rotation_pending(self.chat_path))
        self.assertEqual(list((self.root / "archive").iterdir()), [])

    def test_committed_archive_survives_interruption_before_journal_cleanup(self):
        archived = self.add_chat("old", age=8)
        retained = self.add_chat("live")
        pending = self.chat_path.with_name(f".{self.chat_path.name}.rotation")
        unlink = Path.unlink

        def interrupt_journal_cleanup(path, *args, **kwargs):
            if path == pending:
                raise KeyboardInterrupt
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", interrupt_journal_cleanup):
            with self.assertRaises(KeyboardInterrupt):
                self.chat.rotate(RotationLimits(), NOW)

        self.assertTrue(rotation.rotation_pending(self.chat_path))
        (published,) = (self.root / "archive").iterdir()
        self.assertEqual(json.loads(self.read_archive(published, "messages.jsonl")), archived)
        self.assertEqual(MessageStore(str(self.chat_path)).get_recent(), [retained])
        self.assertFalse(rotation.rotation_pending(self.chat_path))
        self.assertEqual(list(published.parent.iterdir()), [published])

    def test_committed_archive_recovers_after_cleanup_failure_and_later_write(self):
        archived = self.add_chat("old", age=8)
        retained = self.add_chat("retained")
        pending = self.chat_path.with_name(f".{self.chat_path.name}.rotation")
        unlink = Path.unlink

        def fail_journal_unlink(path, *args, **kwargs):
            if path == pending:
                raise PermissionError("temporary lock")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail_journal_unlink), self.assertLogs("aichat.common.rotation", level="WARNING"):
            published = self.chat.rotate(RotationLimits(), NOW)
        self.assertTrue(pending.is_file())
        later = self.add_chat("later")
        live_before = self.chat_path.read_bytes()
        archive_before = published.read_bytes()
        with self.assertLogs("aichat.common.rotation", level="INFO") as logged:
            rotation.recover_rotation(self.chat_path, published.parent)
        self.assertIn("Recovered committed rotation with later writes", logged.output[0])
        self.assertFalse(pending.exists())
        self.assertEqual(self.chat_path.read_bytes(), live_before)
        self.assertEqual(published.read_bytes(), archive_before)
        self.assertEqual(MessageStore(str(self.chat_path)).get_recent(), [retained, later])
        self.assertEqual(json.loads(self.read_archive(published, "messages.jsonl")), archived)

    def test_invalid_or_unresolved_journal_keeps_live_and_archive_evidence(self):
        self.add_chat("live")
        live = self.chat_path.read_bytes()
        directory = self.root / "archive"
        directory.mkdir()
        archive = directory / "messages-20261201-20261201-000001.zip"
        temp = directory / f".{archive.name}.{'1' * 32}.tmp"
        archive.write_bytes(b"published candidate")
        temp.write_bytes(b"temporary candidate")
        pending = self.chat_path.with_name(f".{self.chat_path.name}.rotation")
        record = {"archive": archive.name, "temp": temp.name,
                  "original_sha256": "a" * 64, "live_sha256": "b" * 64}

        for journal in (b"{}", b"[]", b"\xff", b'{"message":"private fixture data"',
                        json.dumps({**record, "archive": "..\\outside.zip"}).encode(),
                        json.dumps({**record, "live_sha256": "bad hash"}).encode(),
                        json.dumps(record).encode()):
            with self.subTest(journal=journal):
                pending.write_bytes(journal)
                with self.assertRaises(rotation.RotationJournalError):
                    MessageStore(str(self.chat_path))
                self.assertEqual(self.chat_path.read_bytes(), live)
                self.assertEqual(pending.read_bytes(), journal)
                self.assertEqual(archive.read_bytes(), b"published candidate")
                self.assertEqual(temp.read_bytes(), b"temporary candidate")

        pending.write_bytes(b'{"message":"private fixture data"')
        old_job = self.job("archived", 8)
        with (
            patch("aichat.common.rotation.time.time", return_value=NOW),
            self.assertLogs("aichat.common.rotation", level="WARNING") as logged,
        ):
            maintain(self.root, self.chat, self.jobs, RotationLimits())
        self.assertIn("MessageStore", logged.output[0])
        self.assertIn("journal retained", logged.output[0])
        self.assertNotIn("private fixture data", logged.output[0])
        self.assertEqual(pending.read_bytes(), b'{"message":"private fixture data"')
        job_archive = self.jobs.archive_for_id(old_job["id"])
        self.assertIsNotNone(job_archive)
        archived, = json.loads(self.read_archive(job_archive, "jobs.json"))
        self.assertEqual(archived["id"], old_job["id"])
        self.assertEqual(archived["lifecycle"], old_job["lifecycle"])

    def test_log_expiry_leaves_archives_with_unresolved_rotation(self):
        path = self.root / "logs" / SERVER_OUTPUT[0]
        path.write_bytes(b"live")
        pending = path.with_name(f".{path.name}.rotation")
        pending.write_bytes(b"{}")
        directory = self.root / "logs"
        archive = directory / f"{path.name}-20261201T120000Z-1234abcd.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("manifest.json", json.dumps({"kind": "server-log", "rotated_at": NOW - 31 * DAY}))
        original_archive = archive.read_bytes()

        with self.assertLogs("aichat.common.rotation", level="WARNING"):
            maintain_logs(self.root, RotationLimits(), NOW)

        self.assertEqual(path.read_bytes(), b"live")
        self.assertEqual(pending.read_bytes(), b"{}")
        self.assertEqual(archive.read_bytes(), original_archive)

    def test_lookup_endpoints_and_mcp_name_the_archives(self):
        msg = self.add_chat("old", age=8)
        job = self.job("archived", 8)
        chat_zip = self.chat.rotate(RotationLimits(), NOW)
        job_zip = self.jobs.rotate(RotationLimits(), NOW)
        reading_service = JobService(self.jobs, Mock(), None, Mock())
        with (
            patch.multiple(app, store=self.chat, jobs=self.jobs),
            patch.object(app.app.state, "job_service", reading_service, create=True),
            patch.object(app.app.state, "job_gateway", JobReadGateway(reading_service), create=True),
            patch.multiple(mcp_bridge, store=self.chat, jobs=self.jobs),
            TestClient(app.app, base_url="http://127.0.0.1:8338", client=("127.0.0.1", 50300)) as client,
        ):
            headers = {"X-Session-Token": app.session_token}
            for endpoint, path in ((f"/api/messages/{msg['id']}", chat_zip), (f"/api/jobs/{job['id']}", job_zip)):
                response = client.get(endpoint, headers=headers)
                self.assertEqual(response.status_code, 404)
                self.assertIn(path.name, response.json()["error"])
            self.assertIn(job_zip.name, mcp_bridge.chat_read(job_id=job["id"]))

    def test_server_log_size_age_expiry_and_new_output(self):
        large = self.root / "logs" / SERVER_OUTPUT[0]
        old = self.root / "logs" / SERVER_OUTPUT[1]
        stdout, stderr = ServerLogStream(large), ServerLogStream(old)
        stdout.write("large" * 4)
        stderr.write("old\n")
        marker = old.with_name(f".{old.name}.started")
        os.utime(marker, (NOW - 8 * DAY, NOW - 8 * DAY))
        os.utime(old, (NOW - DAY, NOW - DAY))
        limits = RotationLimits(max_bytes=20)
        maintain_logs(self.root, limits, NOW)
        paths = sorted((self.root / "logs").glob("*.zip"))
        self.assertEqual(len(paths), 2)
        for log, output in ((large, b"large" * 4), (old, b"old")):
            path = next(path for path in paths if path.name.startswith(log.name))
            self.assertEqual(self.read_archive(path, log.name).strip(), output)
            self.assertFalse(log.exists())
        self.assertFalse(marker.exists())
        stdout.write("new")
        self.assertEqual(large.read_text(), "new")

        maintain_logs(self.root, limits, NOW + 30 * DAY)
        self.assertTrue(all(path.is_file() for path in paths))
        maintain_logs(self.root, limits, NOW + 31 * DAY)
        self.assertTrue(all(not path.exists() for path in paths))

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_windows_writer_handle_defers_rotation_without_losing_output(self):
        log = self.root / "logs" / SERVER_OUTPUT[0]
        limits = RotationLimits(max_bytes=1)
        with log.open("w", encoding="utf-8") as writer:
            writer.write("first")
            writer.flush()
            maintain_logs(self.root, limits, NOW)
            self.assertTrue(log.is_file())
            writer.write(" second")
        maintain_logs(self.root, limits, NOW)
        path, = (self.root / "logs").glob("*.zip")
        self.assertEqual(self.read_archive(path, log.name), b"first second")

    def test_config_overrides_all_three_limits(self):
        config = {"rotation": {"max_bytes": 100, "max_days": 2, "server_retention_days": 5}}
        self.assertEqual(RotationLimits.from_config(config), RotationLimits(100, 2, 5))
        with self.assertRaisesRegex(ValueError, "max_bytes"):
            RotationLimits.from_config({"rotation": {"max_bytes": False}})

    def test_job_zip_retention_uses_only_off_or_thirty_days(self):
        self.assertEqual(RotationLimits.from_config({}).job_zip_retention_days, 0)
        for value in (0, 30):
            self.assertEqual(RotationLimits.from_config(
                {"rotation": {"job_zip_retention_days": value}}
            ).job_zip_retention_days, value)
        for invalid in (False, 29, 30.0, "30"):
            with self.assertRaisesRegex(ValueError, "job_zip_retention_days"):
                RotationLimits.from_config({"rotation": {"job_zip_retention_days": invalid}})

    def test_local_config_can_enable_retention_without_overwriting_rotation_limits(self):
        from aichat.common.config_loader import load_config

        (self.root / "config.toml").write_text("[rotation]\nmax_days = 5\n", encoding="utf-8")
        (self.root / "config.local.toml").write_text("[rotation]\njob_zip_retention_days = 30\n",
                                                     encoding="utf-8")
        self.assertEqual(RotationLimits.from_config(load_config(self.root)),
                         RotationLimits(max_days=5, job_zip_retention_days=30))

    def rewrite_job_zip(self, path, change, *, update_checksum=True):
        with zipfile.ZipFile(path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            records = json.loads(archive.read("jobs.json"))
        change(manifest, records)
        payload = json.dumps(records).encode()
        if update_checksum:
            manifest["sha256"] = hashlib.sha256(payload).hexdigest()
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("jobs.json", payload)
            archive.writestr("manifest.json", json.dumps(manifest))

    def test_preview_and_off_are_read_only_and_cutoff_uses_zip_creation(self):
        older = self.job("archived", 60)
        newer = self.job("archived", 1, "x" * 900)
        closed_zip = self.jobs.rotate(RotationLimits(max_bytes=1300), NOW)
        self.assertEqual([job["id"] for job in json.loads(self.read_archive(closed_zip, "jobs.json"))],
                         [older["id"], newer["id"]])
        self.job("archived", 70)
        recent_zip = self.jobs.rotate(RotationLimits(), NOW + DAY)
        os.utime(recent_zip, (NOW - 90 * DAY, NOW - 90 * DAY))
        os.utime(closed_zip, (NOW + 80 * DAY, NOW + 80 * DAY))
        cutoff = NOW + 30 * DAY
        directory = self.root / "archive"
        self.assertEqual(list(eligible_job_archives(directory, cutoff - 0.001)), [])
        originals = {path: path.read_bytes() for path in directory.iterdir()}
        with patch("aichat.common.rotation.time.time", return_value=cutoff):
            maintain(self.root, self.chat, self.jobs, RotationLimits())
            with patch("aichat.common.config_loader.load_config", return_value={"server": {"data_dir": str(self.root)}}), \
                 patch.object(sys, "argv", ["run.py", "--preview-job-zip-expiry"]), patch("builtins.print") as output:
                run.main()
            self.assertEqual(output.call_args_list[0].args, ("Closed Job ZIP retention is Off.",))
            self.assertEqual(output.call_args_list[1].args, (f"Eligible at 30 days: 1 ({directory})",))
            self.assertEqual({path: path.read_bytes() for path in directory.iterdir()}, originals)
            with self.assertLogs("aichat.jobs.jobs", "WARNING") as logs:
                maintain(self.root, self.chat, self.jobs, RotationLimits(job_zip_retention_days=30))
        self.assertIn(f"Job IDs [{older['id']}, {newer['id']}], 0 uploads removed", logs.output[0])
        self.assertFalse(closed_zip.exists())
        self.assertTrue(recent_zip.exists())

    def test_expiry_skips_legacy_invalid_and_other_archives(self):
        for age in (8, 10, 12, 14, 16, 18):
            self.job("archived", age)
            self.jobs.rotate(RotationLimits(), NOW)
        legacy, wrong_kind, bad_ids, bad_checksum, damaged, valid = sorted(
            (self.root / "archive").glob("jobs-*.zip")
        )
        self.rewrite_job_zip(legacy, lambda manifest, _: manifest.pop("rotated_at"))
        self.rewrite_job_zip(wrong_kind, lambda manifest, _: manifest.update(kind="messages"))
        self.rewrite_job_zip(bad_ids, lambda manifest, _: manifest.update(ids=[9999]))
        self.rewrite_job_zip(bad_checksum, lambda _, records: records[0].update(title="modified"),
                             update_checksum=False)
        damaged.write_bytes(b"not a zip")
        self.add_chat("archive", age=12)
        chat_zip = self.chat.rotate(RotationLimits(), NOW)
        manual = valid.with_name("manual-export.zip")
        manual.write_bytes(valid.read_bytes())
        unsafe = valid.with_name("jobs-20010101-20010101-000001.zip")
        unsafe.mkdir()
        log_zip = valid.with_name("server-startup.stdout.log-copy.zip")
        log_zip.write_bytes(valid.read_bytes())
        active = self.job("done", 90)

        with self.assertLogs("aichat.jobs.jobs", "WARNING") as warnings:
            self.jobs.expire_archives(NOW + 30 * DAY)
        self.assertEqual(sum("Retained unreadable" in line for line in warnings.output), 5)
        self.assertFalse(valid.exists())
        for path in (legacy, wrong_kind, bad_ids, bad_checksum, damaged, chat_zip, manual, unsafe, log_zip):
            self.assertTrue(path.exists(), path.name)
        self.assertIsNotNone(self.jobs.get(active["id"]))

    def test_expiry_refuses_symlink_zip_and_archive_directory(self):
        self.job("archived", 8)
        archive = self.jobs.rotate(RotationLimits(), NOW)
        outside = self.root / "outside.zip"
        archive.rename(outside)
        try:
            archive.symlink_to(outside)
        except OSError as exc:
            self.skipTest(f"Cannot create test symlink: {exc}")
        with self.assertLogs("aichat.common.rotation", "WARNING"):
            self.assertEqual(list(eligible_job_archives(archive.parent, NOW + 30 * DAY)), [])
        self.assertTrue(archive.is_symlink())
        self.assertTrue(outside.is_file())
        alias = self.root / "linked-archive"
        alias.symlink_to(archive.parent, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Unsafe rotation archive directory"):
            list(eligible_job_archives(alias, NOW + 30 * DAY))

    @unittest.skipUnless(os.name == "nt", "Windows directory junctions")
    def test_maintenance_refuses_archive_directory_junction(self):
        import _winapi

        outside = self.root / "outside"
        outside.mkdir()
        directory = self.root / "archive"
        _winapi.CreateJunction(str(outside), str(directory))
        self.addCleanup(directory.rmdir)
        job = self.job("archived", 40)
        with self.assertRaisesRegex(ValueError, "Unsafe rotation archive directory"):
            self.jobs.rotate(RotationLimits(), NOW)
        with self.assertRaisesRegex(ValueError, "Unsafe rotation archive directory"):
            self.jobs.expire_archives(NOW)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertIsNotNone(self.jobs.get(job["id"]))
