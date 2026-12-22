"""Job archive expiry and attachment collection under the caller's Jobs lock."""

import hashlib
import json
import logging
import os
import sqlite3
import zipfile
from itertools import chain
from pathlib import Path

from aichat.common.attachment_storage import upload_references
from aichat.common.rotation import (
    ARCHIVE_READ_ERRORS, DAY, JOB_ARCHIVE_NAME, JOB_ARCHIVE_RETENTION_DAYS, archive_entries,
    archived_attachment_messages, check_archive_unchanged, job_expiry_journal, open_regular_file,
    regular_file, rotation_pending,
)
from aichat.jobs.job_lifecycle import CLOSED, validate_lifecycle

log = logging.getLogger("aichat.jobs.jobs")


def eligible_job_archives(directory, now):
    """Yield verified archive paths, stat snapshots, IDs, and upload references."""
    cutoff = now - JOB_ARCHIVE_RETENTION_DAYS * DAY
    for path in archive_entries(directory):
        if not JOB_ARCHIVE_NAME.fullmatch(path.name):
            continue
        try:
            info = regular_file(path)
            if info.st_nlink != 1:
                raise ValueError("Archive has multiple hard links")
            with open_regular_file(path, info) as stream:
                with zipfile.ZipFile(stream) as archive:
                    member = "jobs.json"
                    if archive.namelist() != [member, "manifest.json"]:
                        raise ValueError("Unexpected Job ZIP members")
                    manifest = json.loads(archive.read("manifest.json"))
                    if (manifest["product"] != "aichat" or manifest["kind"] != "jobs"
                            or type(manifest["rotation_version"]) is not int
                            or manifest["rotation_version"] != 1 or manifest["member"] != member):
                        raise ValueError("Unexpected rotation archive format")
                    if "rotated_at" not in manifest:
                        continue
                    created_at = manifest["rotated_at"]
                    if type(created_at) not in (int, float) or not 0 < created_at < 253402300800:
                        raise ValueError("Invalid archive creation time")
                    if created_at > cutoff:
                        continue
                    payload = archive.read(member)
                    if hashlib.sha256(payload).hexdigest() != manifest["sha256"]:
                        raise ValueError("Job archive checksum mismatch")
                    ids, messages = _verified_job_records(manifest, json.loads(payload))
                    paths = sorted(set(upload_references(messages, strict=True)))
            check_archive_unchanged(path, info)
        except ARCHIVE_READ_ERRORS:
            log.warning("Retained unreadable, malformed or unsafe Job ZIP %s", path.name)
            continue
        yield path, info, ids, paths


def _verified_job_records(manifest, records):
    ids, uids, messages = [], set(), []
    if not isinstance(records, list) or not records:
        raise ValueError("Expected a nonempty list of Job records")
    for job in records:
        job_id, uid = job["id"], job["uid"]
        lifecycle, thread = job["lifecycle"], job["messages"]
        validate_lifecycle(lifecycle)
        if (type(job_id) is not int or job_id < 1 or not isinstance(uid, str) or not uid
                or uid in uids or lifecycle["core_id"] != CLOSED or not isinstance(thread, list)
                or not all(isinstance(message, dict) for message in thread)):
            raise ValueError("Invalid archived Job record")
        ids.append(job_id)
        uids.add(uid)
        messages.extend(thread)
    expected = manifest["ids"]
    if (type(manifest["records"]) is not int or manifest["records"] != len(ids)
            or len(set(ids)) != len(ids) or not isinstance(expected, list)
            or any(type(job_id) is not int for job_id in expected) or sorted(ids) != expected):
        raise ValueError("Job archive identities do not match manifest")
    return expected, messages


class JobRetention:
    """Scope the live reference scan to a single locked repository operation."""

    def __init__(self, path, jobs, message_store, write_text):
        self._path = path
        self._jobs = jobs
        self._message_store = message_store
        self._write_text = write_text

    def expire_archives(self, now):
        directory = self._path.parent / "archive"
        if rotation_pending(self._path):
            log.warning("Deferred Job ZIP expiry while a rotation transaction is pending")
            return
        for journal in archive_entries(directory):
            if journal.name.startswith(".") and journal.name.endswith(".expiry.json"):
                name = journal.name[1:-len(".expiry.json")]
                if JOB_ARCHIVE_NAME.fullmatch(name) and not os.path.lexists(directory / name):
                    self._finish_archive_expiry(journal, name, retry=True)
        for archive, info, ids, paths in eligible_job_archives(directory, now):
            journal = job_expiry_journal(archive)
            try:
                if paths and self._message_store is not None:
                    if os.path.lexists(journal):
                        regular_file(journal)
                    self._write_text(journal, json.dumps({
                        "ids": ids, "paths": paths,
                        "upload_root": str(self._message_store.upload_dir.resolve()),
                    }))
                check_archive_unchanged(archive, info)
                archive.unlink()
            except ARCHIVE_READ_ERRORS:
                log.warning("Could not expire Job ZIP %s", archive.name)
                continue
            removed = 0
            if paths and self._message_store is not None:
                removed = self._finish_archive_expiry(journal, archive.name)
            log.warning("Expired Job ZIP %s (Job IDs %s, %d uploads removed)", archive.name, ids, removed)

    def _finish_archive_expiry(self, journal, archive_name, *, retry=False):
        """Retry cleanup only after the ZIP is gone, using current references."""
        removed = 0
        try:
            with open_regular_file(journal, regular_file(journal)) as stream:
                pending = json.load(stream)
            ids, paths = pending["ids"], pending["paths"]
            if (not isinstance(ids, list) or not ids or any(type(job_id) is not int or job_id < 1 for job_id in ids)
                    or not isinstance(paths, list) or not paths
                    or not all(isinstance(path, str) for path in paths)):
                raise ValueError("Invalid Job ZIP expiry journal")
            if (self._message_store is None
                    or str(self._message_store.upload_dir.resolve()) != pending["upload_root"]):
                raise ValueError("Upload directory changed since archive expiry")
            removed, complete = self._remove_upload_paths_locked(paths, strict=True)
            if complete:
                journal.unlink()
            if retry and removed:
                log.warning("Cleaned uploads for expired Job ZIP %s (Job IDs %s, %d uploads removed)",
                            archive_name, ids, removed)
        except (*ARCHIVE_READ_ERRORS, sqlite3.Error):
            log.warning("Deferred attachment cleanup for expired Job ZIP %s", archive_name)
        return removed

    def remove_unreferenced_uploads(self, removed_messages):
        """Collect uploads after persisting deletion, with Jobs locked before chat."""
        self._remove_upload_paths_locked(dict.fromkeys(upload_references(removed_messages)))

    def _remove_upload_paths_locked(self, removed_paths, *, strict=False):
        if not removed_paths or self._message_store is None:
            return 0, not removed_paths

        try:
            root = self._message_store.upload_dir.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            log.warning("Could not resolve upload directory for Job attachment cleanup: %s", exc)
            return 0, False

        def resolve_upload(relative_path, *, reference=False):
            relative = Path(relative_path)
            if relative.anchor or ":" in relative_path:
                return None
            candidate = root / relative
            try:
                resolved = candidate.resolve()
                if resolved != root and resolved.is_relative_to(root):
                    return candidate, resolved
            except (OSError, RuntimeError, ValueError):
                if strict and reference:
                    raise
            return None

        candidates = {}
        for relative_path in removed_paths:
            upload = resolve_upload(relative_path)
            if upload is None:
                log.warning("Refused to delete unsafe Job attachment path %r", relative_path)
            else:
                candidate, resolved = upload
                candidates[candidate] = resolved
        if not candidates:
            return 0, True

        job_messages = (msg for job in self._jobs for msg in job.get("messages", ()))
        removed, complete = 0, True
        with self._message_store.locked_attachment_messages() as chat_messages:
            archived_jobs = archived_attachment_messages(self._path.parent / "archive", "jobs")
            archived_chat = self._message_store.archived_attachment_messages()
            try:
                messages = chain(job_messages, chat_messages, archived_jobs, archived_chat)
                referenced = {
                    upload[1] for path in set(upload_references(messages, strict=strict))
                    if (upload := resolve_upload(path, reference=True)) is not None
                }
            except ARCHIVE_READ_ERRORS as exc:
                log.warning("Retained Job uploads because references could not be checked (%s)", type(exc).__name__)
                return 0, False
            for candidate, resolved in candidates.items():
                if resolved not in referenced:
                    try:
                        if strict:
                            if candidate != resolved:
                                raise ValueError("Linked or noncanonical upload path")
                            regular_file(candidate)
                        candidate.unlink()
                        removed += 1
                    except FileNotFoundError:
                        pass
                    except (OSError, ValueError) as exc:
                        complete = False
                        log.warning("Could not delete Job attachment %s (%s)", candidate.name, type(exc).__name__)
        return removed, complete
