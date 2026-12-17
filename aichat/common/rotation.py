"""Verified operational archives and periodic store maintenance."""

from aichat.paths import logs_dir
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import lzma
import os
from pathlib import Path
import re
import shutil
import stat
import threading
import time
from uuid import uuid4
import zipfile
import zlib

from aichat.common.atomic_io import atomic_write_text

log = logging.getLogger(__name__)
DAY = 86400
CHECK_INTERVAL = 3600
SERVER_OUTPUT = ("server-startup.stdout.log", "server-startup.stderr.log")
TEAM_OUTPUT = "team-server.log"
PLUGIN_OUTPUT = "plugins.log"
SERVER_LOGS = (*SERVER_OUTPUT, TEAM_OUTPUT, PLUGIN_OUTPUT)
log_write_lock = threading.RLock()
history_maintenance_lock = threading.Lock()
JOB_ARCHIVE_NAME = re.compile(r"jobs-[0-9]{8}-[0-9]{8}-[0-9]{6,}\.zip")
JOB_ARCHIVE_RETENTION_DAYS = 30
ARCHIVE_READ_ERRORS = (AttributeError, EOFError, OSError, KeyError, RuntimeError,
                       TypeError, ValueError, zipfile.BadZipFile, zlib.error, lzma.LZMAError)


@dataclass(frozen=True)
class RotationLimits:
    max_bytes: int = 10 * 1024 * 1024
    max_days: int = 7
    server_retention_days: int = 30
    job_zip_retention_days: int = 0

    @classmethod
    def from_config(cls, config):
        section = config.get("rotation", {})
        if not isinstance(section, dict):
            raise ValueError("rotation must be a config table")
        defaults = cls()
        values = {}
        for key in ("max_bytes", "max_days", "server_retention_days"):
            value = section.get(key, getattr(defaults, key))
            if type(value) is not int or value < 1:
                raise ValueError(f"rotation.{key} must be a positive integer")
            values[key] = value
        retention = section.get("job_zip_retention_days", defaults.job_zip_retention_days)
        if type(retention) is not int or retention not in (0, JOB_ARCHIVE_RETENTION_DAYS):
            raise ValueError("rotation.job_zip_retention_days must be 0 (Off) or 30")
        return cls(**values, job_zip_retention_days=retention)


def _utc(epoch, fmt):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime(fmt)


def _digest(stream):
    return hashlib.file_digest(stream, "sha256").hexdigest()


def _verified_zip(temp, member, write_payload, metadata):
    with zipfile.ZipFile(temp, "x", zipfile.ZIP_DEFLATED) as archive:
        with archive.open(member, "w", force_zip64=True) as stream:
            expected = write_payload(stream)
        manifest = dict(metadata, product="dchatroom", rotation_version=1,
                        member=member, sha256=expected)
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
    with temp.open("r+b") as stream:
        os.fsync(stream.fileno())
    _verify_written_zip(temp, member, manifest)


def _verify_written_zip(temp, member, manifest):
    with zipfile.ZipFile(temp) as archive:
        if _read_archive_manifest(archive, member) != manifest:
            raise ValueError("Rotation archive entries failed verification")
        _verify_archive_payload(archive, member, manifest)


def _read_archive_manifest(archive, member):
    if archive.namelist() != [member, "manifest.json"]:
        raise ValueError("Rotation archive entries failed verification")
    return json.loads(archive.read("manifest.json"))


def _verify_archive_payload(archive, member, manifest):
    with archive.open(member) as stream:
        if _digest(stream) != manifest["sha256"]:
            raise ValueError("Rotation archive payload failed verification")


def _write_chunks(stream, chunks):
    digest = hashlib.sha256()
    for chunk in chunks:
        digest.update(chunk)
        stream.write(chunk)
    return digest.hexdigest()


def _pending_path(source):
    return source.with_name(f".{source.name}.rotation")


def rotation_pending(source):
    return os.path.lexists(_pending_path(source))


class RotationJournalError(ValueError):
    """Recovery could not establish the transaction state."""


def _read_rotation_journal(pending, source):
    try:
        transaction = json.loads(pending.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeError):
        raise RotationJournalError("Invalid rotation journal JSON") from None
    if not isinstance(transaction, dict):
        raise RotationJournalError("Invalid rotation journal record")

    archive_name = transaction.get("archive")
    temp_name = transaction.get("temp")
    original = transaction.get("original_sha256")
    live = transaction.get("live_sha256")
    if not isinstance(archive_name, str) or any(char in archive_name for char in "/\\:\x00"):
        raise RotationJournalError("Invalid rotation journal archive name")
    if live is None:
        archive_pattern = rf"{re.escape(source.name)}-\d{{8}}T\d{{6}}Z-[0-9a-f]{{8}}\.zip"
    else:
        archive_pattern = r"(?:messages|jobs)-\d{8}-\d{8}-\d{6,}\.zip"
    if not re.fullmatch(archive_pattern, archive_name):
        raise RotationJournalError("Invalid rotation journal archive name")
    if not isinstance(temp_name, str) or not re.fullmatch(
        rf"\.{re.escape(archive_name)}\.[0-9a-f]{{32}}\.tmp", temp_name,
    ):
        raise RotationJournalError("Invalid rotation journal temporary name")
    if ("live_sha256" not in transaction or not isinstance(original, str)
            or not re.fullmatch(r"[0-9a-f]{64}", original)
            or (live is not None and (not isinstance(live, str) or not re.fullmatch(r"[0-9a-f]{64}", live)))
            or original == live):
        raise RotationJournalError("Invalid rotation journal digest")
    return archive_name, temp_name, original, live


def _verify_published_archive(path, source, live_digest):
    if live_digest is None:
        kind, member = "server-log", source.name
    elif path.name.startswith("messages-"):
        kind, member = "messages", "messages.jsonl"
    else:
        kind, member = "jobs", "jobs.json"
    with open_regular_file(path, regular_file(path)) as stream, zipfile.ZipFile(stream) as archive:
        manifest = _read_archive_manifest(archive, member)
        if not isinstance(manifest, dict) or any(
            manifest.get(key) != value for key, value in {
                "kind": kind, "member": member, "product": "dchatroom", "rotation_version": 1,
            }.items()
        ):
            raise ValueError("Rotation archive manifest failed verification")
        _verify_archive_payload(archive, member, manifest)


def recover_rotation(source, directory, *, allow_live_changes=True):
    """Finish an interrupted archive publication before further writes."""
    pending = _pending_path(source)
    try:
        regular_file(pending)
    except FileNotFoundError:
        return
    except ValueError:
        raise RotationJournalError("Rotation journal is not a regular file") from None
    archive_name, temp_name, original, live = _read_rotation_journal(pending, source)
    if source.exists():
        with source.open("rb") as stream:
            current = _digest(stream)
    else:
        current = None
    archive = directory / archive_name
    recovered_later_writes = False
    if current == original:
        archive.unlink(missing_ok=True)
    elif current == live:
        if not archive.is_file():
            raise RotationJournalError("Missing committed rotation archive")
    elif not allow_live_changes or current is None:
        raise RotationJournalError("Live file does not match either rotation journal digest")
    else:
        # A failed journal unlink can leave a valid archive followed by more live writes.
        try:
            _verify_published_archive(archive, source, live)
        except ARCHIVE_READ_ERRORS:
            raise RotationJournalError("Changed live file without a verified rotation archive") from None
        recovered_later_writes = True
    (directory / temp_name).unlink(missing_ok=True)
    pending.unlink()
    if recovered_later_writes:
        log.info("Recovered committed rotation with later writes for %s (%s)", source.name, archive.name)


def _publish(source, destination, member, write_payload, metadata, live_digest, commit):
    directory = destination.parent
    directory.mkdir(parents=True, exist_ok=True)
    temp = directory / f".{destination.name}.{uuid4().hex}.tmp"
    pending = _pending_path(source)
    with source.open("rb") as stream:
        original_digest = _digest(stream)
    atomic_write_text(pending, json.dumps({"archive": destination.name, "temp": temp.name,
                                           "live_sha256": live_digest,
                                           "original_sha256": original_digest}))
    try:
        _verified_zip(temp, member, write_payload, metadata)
        os.replace(temp, destination)
        commit()
    except Exception:
        recover_rotation(source, directory, allow_live_changes=False)
        raise
    try:
        pending.unlink()
    except OSError as error:
        # Live replacement committed. Leave the journal for the next operation.
        log.warning("Could not remove committed rotation journal %s (%s)", pending.name,
                    type(error).__name__)
    return destination


def _record_archive_destination(directory, kind, timestamps, now):
    first = _utc(min(timestamps, default=now), "%Y%m%d")
    last = _utc(max(timestamps, default=now), "%Y%m%d")
    stem = f"{kind}-{first}-{last}"
    sequence = 1
    while True:
        destination = directory / f"{stem}-{sequence:06d}.zip"
        if not os.path.lexists(destination) and (
            kind != "jobs" or not os.path.lexists(job_expiry_journal(destination))
        ):
            return destination
        sequence += 1


def archive_records(source, kind, timestamps, record_ids, chunks, live_lines, commit, now, *,
                    system_event_uids=(), system_message_ids=()):
    directory = source.parent / "archive"
    _check_archive_directory(directory)
    destination = _record_archive_destination(directory, kind, timestamps, now)
    member = "messages.jsonl" if kind == "messages" else "jobs.json"
    digest = hashlib.sha256()
    for line in live_lines():
        digest.update(line.encode("utf-8"))
    metadata = {"kind": kind, "records": len(record_ids), "ids": sorted(set(record_ids))}
    if system_event_uids:
        metadata["system_event_uids"] = sorted(system_event_uids)
    if system_message_ids:
        metadata["system_message_ids"] = sorted(system_message_ids)
    if kind == "jobs":
        metadata["rotated_at"] = now
    return _publish(
        source, destination, member, lambda stream: _write_chunks(stream, chunks()),
        metadata, digest.hexdigest(), commit,
    )


def archived_id(directory, kind, record_id):
    for path in sorted(directory.glob(f"{kind}-*.zip"), reverse=True):
        try:
            with zipfile.ZipFile(path) as archive:
                manifest = json.loads(archive.read("manifest.json"))
            if manifest.get("kind") == kind and record_id in manifest["ids"]:
                return path
        except (AttributeError, OSError, KeyError, RuntimeError, TypeError, ValueError, zipfile.BadZipFile):
            log.warning("Could not read rotation archive index %s", path)
    return None


def archived_system_index(directory):
    """Index retained system message IDs and event keys using the archive manifests."""
    event_paths, message_ids = {}, set()
    for path in sorted(directory.glob("messages-*.zip")):
        try:
            with open_regular_file(path, regular_file(path)) as stream, zipfile.ZipFile(stream) as archive:
                manifest = _read_archive_manifest(archive, "messages.jsonl")
                if manifest.get("kind") == "messages":
                    message_ids.update(msg_id for msg_id in manifest.get("system_message_ids", ()) if type(msg_id) is int)
                    for uid in manifest.get("system_event_uids", ()):
                        if isinstance(uid, str):
                            event_paths[uid] = path
        except (OSError, RuntimeError, TypeError, ValueError, zipfile.BadZipFile):
            log.warning("Could not read system event archive index %s", path.name)
    return event_paths, message_ids


def archived_system_event(path, uid):
    if not path.exists():
        return None
    with open_regular_file(path, regular_file(path)) as stream, zipfile.ZipFile(stream) as archive:
        manifest = _read_archive_manifest(archive, "messages.jsonl")
        _verify_archive_payload(archive, "messages.jsonl", manifest)
        with archive.open("messages.jsonl") as records:
            for line in records:
                message = json.loads(line)
                if message.get("uid") == uid and isinstance(message.get("system_event"), dict):
                    return message
    return None


def missing_record(store, kind, record_id, fallback=None):
    lookup = getattr(store, "archive_for_id", None)
    archive = lookup(record_id) if lookup is not None and type(record_id) is int else None
    if isinstance(archive, Path):
        return f"{kind} #{record_id} is archived in {archive.name}."
    return fallback or f"{kind} #{record_id} not found."


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def regular_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or _is_link(info):
        raise ValueError(f"Expected a regular file: {path}")
    return info


def _check_archive_directory(directory):
    directory = directory.absolute()
    try:
        for parent in (*reversed(directory.parents), directory):
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode) or _is_link(info):
                raise ValueError(f"Unsafe rotation archive directory: {parent}")
    except FileNotFoundError:
        return False
    return True


def archive_entries(directory):
    """List entries without traversing linked directories, or raise if uncertain."""
    return sorted(directory.iterdir()) if _check_archive_directory(directory) else []


def _archive_stat_signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def check_archive_unchanged(path, original):
    if _archive_stat_signature(regular_file(path)) != _archive_stat_signature(original):
        raise ValueError(f"Rotation archive changed during expiry: {path}")


@contextmanager
def open_regular_file(path, original):
    with open(path, "rb", opener=lambda name, flags: os.open(
        name, flags | getattr(os, "O_NOFOLLOW", 0)
    )) as stream:
        if _archive_stat_signature(os.fstat(stream.fileno())) != _archive_stat_signature(original):
            raise ValueError(f"Rotation file changed before opening: {path}")
        yield stream


def job_expiry_journal(path):
    return path.with_name(f".{path.name}.expiry.json")


def eligible_job_archives(directory, now):
    """Yield verified archive paths, stat snapshots, IDs, and upload references."""
    from aichat.common.attachment_storage import upload_references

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
                    if (manifest["product"] != "dchatroom" or manifest["kind"] != "jobs"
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
    from aichat.jobs.job_lifecycle import CLOSED, validate_lifecycle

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


def archived_attachment_messages(directory, kind):
    """Read archived references, raising on corruption so cleanup retains uploads."""
    member = "messages.jsonl" if kind == "messages" else "jobs.json"
    for path in archive_entries(directory):
        if not path.name.lower().startswith(f"{kind}-") or path.suffix.lower() != ".zip":
            continue
        with open_regular_file(path, regular_file(path)) as source, zipfile.ZipFile(source) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            if (manifest["kind"] != kind or manifest["member"] != member
                    or archive.namelist() != [member, "manifest.json"]):
                raise ValueError(f"Unexpected archived attachment source: {path}")
            with archive.open(member) as stream:
                if _digest(stream) != manifest["sha256"]:
                    raise ValueError(f"Archive checksum mismatch: {path}")
            with archive.open(member) as stream:
                if kind == "messages":
                    for line in stream:
                        message = json.loads(line)
                        if not isinstance(message, dict):
                            raise ValueError(f"Invalid archived chat record: {path}")
                        yield message
                else:
                    jobs = json.load(stream)
                    if not isinstance(jobs, list):
                        raise ValueError(f"Invalid archived Job list: {path}")
                    for job in jobs:
                        thread = job["messages"]
                        if not isinstance(thread, list) or not all(isinstance(msg, dict) for msg in thread):
                            raise ValueError(f"Invalid archived Job thread: {path}")
                        yield from thread


def _windows_log_available(path):
    if os.name != "nt":
        return True
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                          wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    open_file.restype = wintypes.HANDLE
    if (handle := open_file(str(path.resolve()), 0x80000000, 0, None, 3, 0, None)) == wintypes.HANDLE(-1).value:
        error = ctypes.get_last_error()
        if error in (32, 33):  # sharing or lock violation
            return False
        raise ctypes.WinError(error)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle(handle)
    return True


def _rotate_log(path, directory, limits, now):
    with log_write_lock:
        recover_rotation(path, directory)
        age_file = path.with_name(f".{path.name}.started")
        if not path.is_file():
            age_file.unlink(missing_ok=True)
            return
        stat = path.stat()
        # On Windows st_ctime is creation time. On Unix our writer preserves
        # birth time when available and otherwise records first-write time.
        started = getattr(stat, "st_birthtime", stat.st_ctime)
        if age_file.exists() and age_file.stat().st_mtime <= stat.st_mtime:
            started = age_file.stat().st_mtime
        if not stat.st_size or (stat.st_size < limits.max_bytes and now - started < limits.max_days * DAY):
            return
        if not _windows_log_available(path):
            return

        def write_payload(target):
            with path.open("rb") as source:
                expected = _digest(source)
                source.seek(0)
                shutil.copyfileobj(source, target)
            return expected

        def remove_source():
            current = path.stat()
            if (current.st_size, current.st_mtime_ns, current.st_ino) != (
                stat.st_size, stat.st_mtime_ns, stat.st_ino
            ) or not _windows_log_available(path):
                raise OSError(f"Log changed or is in use: {path}")
            path.unlink()

        stamp = _utc(now, "%Y%m%dT%H%M%SZ")
        destination = directory / f"{path.name}-{stamp}-{uuid4().hex[:8]}.zip"
        _publish(path, destination, path.name, write_payload,
                 {"kind": "server-log", "rotated_at": now}, None, remove_source)
        age_file.unlink(missing_ok=True)


def maintain_logs(data_dir, limits, now):
    directory = logs_dir(data_dir)
    paths = [directory / name for name in SERVER_LOGS]
    for path in paths:
        try:
            _rotate_log(path, directory, limits, now)
        except RotationJournalError as error:
            log.warning("Could not recover log rotation for %s: %s; journal retained", path.name, error)
        except (OSError, ValueError, zipfile.BadZipFile) as error:
            log.warning("Could not rotate server log %s (%s)", path.name, type(error).__name__)
    pending_prefixes = tuple(f"{path.name}-" for path in paths if rotation_pending(path))
    for path in directory.glob("*.zip"):
        if path.name.startswith(pending_prefixes) or not any(
            path.name.startswith(f"{name}-") for name in SERVER_LOGS
        ):
            continue
        try:
            with zipfile.ZipFile(path) as archive:
                manifest = json.loads(archive.read("manifest.json"))
            if manifest.get("kind") == "server-log" and now - manifest["rotated_at"] > limits.server_retention_days * DAY:
                path.unlink()
        except (AttributeError, OSError, KeyError, RuntimeError, TypeError, ValueError, zipfile.BadZipFile):
            log.exception("Could not check server log expiry for %s", path)


class ServerLogStream:
    """Open for each write so the active Windows log can be rotated in place."""

    encoding = "utf-8"
    errors = "backslashreplace"

    def __init__(self, path):
        self.path = path

    def write(self, text):
        if not text:
            return 0
        with log_write_lock:
            recover_rotation(self.path, self.path.parent)
            new = not self.path.exists()
            if new:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                marker = self.path.with_name(f".{self.path.name}.started")
                marker.touch()
            with self.path.open("a", encoding=self.encoding, errors=self.errors) as stream:
                return stream.write(text)

    def flush(self):
        pass

    def isatty(self):
        return False


def maintain(data_dir, messages, jobs, limits):
    now = time.time()
    maintain_logs(data_dir, limits, now)
    if history_maintenance_lock.acquire(blocking=False):
        try:
            for store in (messages, jobs):
                try:
                    store.rotate(limits, now)
                except RotationJournalError as error:
                    log.warning("Could not recover rotation for %s: %s; journal retained",
                                type(store).__name__, error)
                except (OSError, ValueError, zipfile.BadZipFile) as error:
                    log.warning("Could not rotate %s (%s)", type(store).__name__, type(error).__name__)
            if limits.job_zip_retention_days:
                try:
                    jobs.expire_archives(now)
                except ARCHIVE_READ_ERRORS:
                    log.exception("Could not expire closed Job ZIPs")
        finally:
            history_maintenance_lock.release()
