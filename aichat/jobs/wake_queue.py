"""File queue contract for server publishers and standalone terminal consumers."""

import hashlib
import json
import logging
import os
from pathlib import Path
import stat
import time
import uuid

from aichat.common.atomic_io import atomic_write_text, quota_wake_lock
from aichat.common.quota_retirements import read_quota_retirements
from aichat.jobs.job_lifecycle import TODO
from aichat.paths import config_dir

log = logging.getLogger(__name__)
# Allow the Windows console's 30-second input drain, plus wrapper lookups and acknowledgment.
WAKE_CLAIM_SECONDS = 60
WATCHDOG_WAKE_PREFIX = "watchdog-"
GUARDED_WAKE_PREFIX = "guarded-"
_RETAINED_WAKE_PREFIXES = (WATCHDOG_WAKE_PREFIX, GUARDED_WAKE_PREFIX)


def watchdog_wake_name(alert_uid: str) -> str:
    return WATCHDOG_WAKE_PREFIX + hashlib.sha256(alert_uid.encode()).hexdigest()


def _wake_key(payload: str, default_kind: str) -> tuple | None:
    try:
        entry = json.loads(payload)
    except json.JSONDecodeError:
        return None
    if not isinstance(entry, dict):
        return None
    prompt = entry.get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        return None
    return (entry.get("channel", "general"), entry.get("job_id"), entry.get("kind", default_kind),
            entry.get("invitation_id"), entry.get("quota_assignment_id"), entry.get("job_version"))


def receipt_keys(payload):
    try:
        entry = json.loads(payload)
    except ValueError:
        return []
    keys = entry.get("receipts") if isinstance(entry, dict) else None
    return keys if isinstance(keys, list) else []


def recent_wake_claims(queue):
    cutoff = time.time() - WAKE_CLAIM_SECONDS
    for path in queue.glob("*.claimed"):
        try:
            if path.stat().st_mtime >= cutoff:
                yield path
            else:
                path.unlink()
        except FileNotFoundError:
            continue


def _claim_wake(path, payload):
    if receipt_keys(payload):
        os.utime(path, None)
        path.rename(path.with_suffix(".claimed"))
    else:
        path.unlink()


def jobs_paused(data_dir):
    """Standalone wrappers share the room's persisted capability switch."""
    try:
        settings = json.loads((config_dir(data_dir) / "settings.json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return isinstance(settings, dict) and settings.get("jobs_enabled") is False


def _job_entry(entry):
    return isinstance(entry, dict) and (
        entry.get("job_id") is not None
        or entry.get("kind") in ("job_invitation", "suggestion_accepted")
        or "quota_assignment_id" in entry
    )


def _take_spooled_trigger(queue: Path, default_kind: str | None = None, *, paused=False,
                          allowed=lambda _entry: True, managed=False, direct_only=False) -> str | None:
    paths = iter(sorted(queue.glob("*.json")))
    for path in paths:
        try:
            payload = path.read_text(encoding="utf-8")
            # Unlike a stale quota offer, a disabled wake must remain unclaimed.
            # Watchdog escalations target a channel and can lack a job_id.
            if paused and (path.name.startswith(WATCHDOG_WAKE_PREFIX) or _job_entry(json.loads(payload))):
                continue
            if direct_only and "human_message_id" not in json.loads(payload):
                continue
            if not allowed(payload):
                if path.name.startswith(_RETAINED_WAKE_PREFIXES):
                    path.rename(path.with_suffix(".delivered"))
                else:
                    path.unlink()
                continue
            if path.name.startswith(_RETAINED_WAKE_PREFIXES):
                # Keep the publication proof after the wrapper claims the queue entry.
                path.rename(path.with_suffix(".delivered"))
                return payload
            _claim_wake(path, payload)
        except FileNotFoundError:
            continue
        if receipt_keys(payload):
            try:
                list(recent_wake_claims(queue))
            except OSError:
                log.warning("Could not prune expired mention wake claims")
        if managed and "human_message_id" in json.loads(payload):
            return payload
        key = _wake_key(payload, default_kind) if default_kind is not None else None
        if key is not None and default_kind is not None:
            entry = json.loads(payload)
            for other in paths:
                if other.name.startswith(_RETAINED_WAKE_PREFIXES):
                    continue
                try:
                    other_payload = other.read_text(encoding="utf-8")
                    if managed and "human_message_id" in json.loads(other_payload):
                        continue
                    if _wake_key(other_payload, default_kind) == key:
                        _claim_wake(other, other_payload)
                        other_entry = json.loads(other_payload)
                        if keys := other_entry.get("receipts"):
                            entry.setdefault("receipts", []).extend(keys)
                        mention_id = other_entry.get("mention_id")
                        if type(mention_id) is int and mention_id > entry.get("mention_id", -1):
                            entry["mention_id"] = mention_id
                except (OSError, UnicodeError):
                    # The selected wake is already claimed. Let a later poll
                    # handle records we could not inspect or remove this time.
                    continue
            return json.dumps(entry) if "mention_id" in entry or "receipts" in entry else payload
        return payload
    return None


def take_identity_trigger(data_dir: Path, identity_id: str) -> str | None:
    """Read one complete trigger addressed to this registration."""
    if not identity_id:
        return None
    try:
        with quota_wake_lock(data_dir, blocking=False):
            held, allowed = _quota_wake_gate(data_dir, identity_id)
            if held:
                return None
            return _take_spooled_trigger(data_dir / "identity_triggers" / identity_id,
                                         allowed=allowed, paused=jobs_paused(data_dir))
    except (OSError, TypeError, KeyError, ValueError):
        return None


def _quota_wake_gate(data_dir, identity_id):
    records = read_quota_retirements(data_dir)
    if records is not None and (identity_id not in records or records[identity_id]["retired"]):
        return True, None
    if not identity_id:
        return False, lambda _entry: True
    try:
        states = json.loads((data_dir / "quota-wake-state.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        states = {}
    if not isinstance(states, dict):
        raise ValueError("Invalid quota wake state")
    pause = states.get(identity_id)
    if pause is not None and type(pause) is not bool:
        raise ValueError("Invalid registration wake state")
    if pause:
        return True, None

    def allowed(payload):
        entry = json.loads(payload)
        if not isinstance(entry, dict):
            return True
        job_id = entry.get("job_id")
        offer_id = entry.get("quota_assignment_id")
        invitation = entry.get("kind") == "job_invitation"
        if invitation and (not job_id or not entry.get("invitation_id") or type(entry.get("job_version")) is not int):
            return False
        if not invitation and (job_id is None or (pause is None and offer_id is None)):
            return True
        try:
            jobs = json.loads((data_dir / "jobs.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            # No native Jobs have been written in this room.
            return not invitation and offer_id is None
        job = next((item for item in jobs if item["id"] == job_id), None)
        if job is None:
            return False
        if invitation:
            assignment = job.get("assignment") or {}
            lifecycle = job.get("lifecycle") or {}
            return (job.get("channel") == entry.get("channel")
                    and lifecycle.get("core_id") == TODO and lifecycle.get("version") == entry["job_version"]
                    and assignment.get("state") == "pending"
                    and assignment.get("assignment_id") == entry["invitation_id"]
                    and assignment.get("assignee_identity_id") == identity_id
                    and job.get("assignee") == assignment.get("assignee_name"))
        if offer_id is not None:
            offer = job.get("_quota_offer") or {}
            return (offer.get("assignment_id") == offer_id and offer.get("assignee_identity_id") == identity_id
                    and job["lifecycle"]["version"] == entry.get("job_version"))
        assignment = job.get("assignment") or {}
        return (identity_id not in job.get("_quota_fenced", ())
                or identity_id == assignment.get("assignee_identity_id"))

    return False, allowed


def dispatch_managed(queue_file, identity_id, entry, send):
    """Recheck quota fences immediately before enqueue. Never replay ambiguous sends."""
    with quota_wake_lock(queue_file.parent, blocking=True):
        held, allowed = _quota_wake_gate(queue_file.parent, identity_id)
        if _job_entry(entry) and jobs_paused(queue_file.parent):
            held = True
        if not held and (allowed is None or not allowed(json.dumps(entry))):
            return False
        if held or send() is False:
            spool_trigger(queue_file.parent / "identity_triggers" / identity_id, entry)
            return False
        return True


def take_trigger(queue_file: Path, identity_id: str = "", *, managed=False, direct_only=False) -> dict | None:
    """Consume a wake only once its registration can receive it."""
    try:
        with quota_wake_lock(queue_file.parent, blocking=False):
            held, allowed = _quota_wake_gate(queue_file.parent, identity_id)
            return None if held else _take_trigger(queue_file, identity_id, allowed, managed, direct_only)
    except (OSError, TypeError, KeyError, ValueError):
        # Do not consume a wake when a persisted pause or assignment cannot be checked.
        return None


def _take_trigger(queue_file, identity_id, allowed, managed=False, direct_only=False):
    """Take one wake, preserving any other queued work for later polls."""
    paused = jobs_paused(queue_file.parent)
    payload = (_take_spooled_trigger(queue_file.parent / "identity_triggers" / identity_id,
                                     "suggestion_accepted", allowed=allowed, paused=paused,
                                     managed=managed, direct_only=direct_only) if identity_id else None)
    if payload is not None:
        entry = json.loads(payload)
        # Older identity spool records are suggestion acceptances.
        entry.setdefault("kind", "suggestion_accepted")
        return entry

    if direct_only:
        return None
    payload = _take_spooled_trigger(queue_file.with_suffix(".d"), "mention", allowed=allowed, paused=paused)
    if payload is not None:
        return json.loads(payload)

    # Older servers used a JSONL file. Rotate it before reading so a new
    # append that opens the original name cannot be erased by the reader.
    pending = queue_file.with_name(f"{queue_file.name}.pending")
    # A paused snapshot can outlive subsequent legacy chat appends.
    for snapshot in [pending, *sorted(queue_file.parent.glob(queue_file.name + ".pending-*"))]:
        if snapshot.exists():
            entry = _drain_snapshot(snapshot, allowed, paused)
            if entry is not None:
                return entry
    if queue_file.exists():
        if pending.exists():
            pending = pending.with_name(f"{pending.name}-{uuid.uuid4().hex}")
        try:
            queue_file.rename(pending)
        except FileNotFoundError:
            return None
        return _drain_snapshot(pending, allowed, paused)
    return None


def _drain_snapshot(pending, allowed, paused):
    lines = pending.read_text(encoding="utf-8").splitlines(keepends=True)
    deferred = []
    for index, line in enumerate(lines):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict):
            if paused and _job_entry(entry):
                deferred.append(line)
                continue
            if not allowed(line):
                continue
            key = _wake_key(line, "mention")
            remaining = deferred + [other for other in lines[index + 1:]
                         if key is None or _wake_key(other, "mention") != key]
            if remaining:
                atomic_write_text(pending, "".join(remaining))
            else:
                pending.unlink()
            return entry
    if not deferred:
        pending.unlink()
    elif deferred != lines:
        atomic_write_text(pending, "".join(deferred))
    return None


def spool_trigger(queue: Path, entry: dict, *, alert_uid: str | None = None) -> None:
    queue.mkdir(parents=True, exist_ok=True)
    name = watchdog_wake_name(alert_uid) if alert_uid else f"{time.time_ns():020d}-{uuid.uuid4().hex}"
    path = queue / (name + ".json")
    # The consumer can only move the file from pending to delivered.
    if alert_uid and (path.exists() or path.with_suffix(".delivered").exists()):
        return
    atomic_write_text(path, json.dumps(entry))


def is_trigger_directory(path: Path) -> bool:
    """Only clean real spool directories, leaving symlinks and junctions alone."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )
