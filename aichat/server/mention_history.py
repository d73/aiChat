"""Bounded per-recipient metadata owned by MentionRecovery."""
import json
import logging
import threading
import time
import uuid
from collections import OrderedDict

from aichat.common.atomic_io import atomic_write_text

DELIVERY_TIMEOUT = 30
READ_TIMEOUT = 120
LIMIT = 4096
log = logging.getLogger(__name__)


def project(row, now, reason="") -> dict:
    state = next(key for key in ("replied", "seen", "delivered", "sent") if key in row)
    warning = None
    deadline = None
    if state in ("sent", "delivered"):
        if reason in ("on_leave", "quota_paused"):
            state = reason
        elif row["human"] and not row.get("reminded"):
            deadline = row[state] + (DELIVERY_TIMEOUT if state == "sent" else READ_TIMEOUT)
            warning = "not_delivered" if state == "sent" else "not_read"
        if state == "sent" and reason == "busy":
            state = "queued"
    return dict(key=row["key"], message=row["message"], job=row["job"], channel=row["channel"],
                state=state, reason=reason, warning=warning, remaining=None if deadline is None else deadline-now,
                reminded=row.get("reminded", False))


class MentionHistory:
    def __init__(self, directory, clock=time.time):
        self.path = directory / "mention_receipts.json"
        self.clock = clock
        self.lock = threading.RLock()
        self.changed = lambda: None
        self.reads = OrderedDict()
        self.rows = {}
        self._transitions_dirty = False
        try:
            rows = json.loads(self.path.read_text(encoding="utf8"))
            self.rows = {row["key"]: row for row in rows[-LIMIT:]}
        except FileNotFoundError:
            pass
        except (ValueError, TypeError, KeyError, OSError):
            log.exception("Cannot load mention receipts")

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.path, json.dumps(list(self.rows.values())[-LIMIT:]))
        self._transitions_dirty = False
        self.changed()

    def sent(self, identity, channel, message, *, human, job="", job_id=None, source="", pending=True):
        with self.lock:
            scope = (identity, job, channel, message)
            now = self.clock()
            key = uuid.uuid4().hex
            row = dict(key=key, identity=identity, channel=channel, message=message,
                       job=job, job_id=job_id, source=source, human=human, sent=now, pending=pending)
            if scope in self.reads:
                row["seen"] = now
            self.rows[key] = row
            try:
                self._save()
            except OSError:
                del self.rows[key]
                log.exception("Could not persist mention receipt")
                return None
            if len(self.rows) > LIMIT:
                del self.rows[next(iter(self.rows))]
            return key

    def observe(self, identity, messages, *, job=""):
        with self.lock:
            returned = set()
            for msg in messages:
                scope = (identity, job, msg.get("channel", "general"), msg["id"])
                returned.add(scope)
                self.reads[scope] = None
                self.reads.move_to_end(scope)
                if len(self.reads) > LIMIT:
                    self.reads.popitem(last=False)
            self._mark("seen", lambda r: (r["identity"], r["job"], r["channel"], r["message"]) in returned)

    def reply(self, identity, channel, message, job=""):
        if identity and type(message) is int:
            with self.lock:
                try:
                    self._mark("replied", lambda r: r["identity"] == identity and r["channel"] == channel
                               and r["job"] == job and r["message"] < message)
                except OSError:
                    log.exception("Could not persist mention reply receipt")

    def _mark(self, field, matches):
        for row in self.rows.values():
            if field not in row and matches(row):
                row[field] = self.clock()
                self._transitions_dirty = True
        if self._transitions_dirty:
            self._save()

    def attempt_channel(self, identity, message_id, accepted, *, receipts=(), pending_retry=False):
        # A recovery follow-up or older wrapper can report only the channel message ID.
        with self.lock:
            latest = {r["key"] for r in self.rows.values() if r["identity"] == identity
                      and not r["job"] and r["message"] == message_id}
            keys = set(receipts)
            if pending_retry:
                self.attempt(identity, keys - latest, False, failed=True)
            else:
                self.attempt(identity, keys | latest, accepted, failed=True)

    def attempt(self, identity, keys, accepted, *, failed=False):
        with self.lock:
            # Keep acknowledgements in memory during a write failure to prevent
            # duplicate wakes, and persist them when the acknowledgement is retried.
            for key in keys:
                row = self.rows.get(key)
                if row and row["identity"] == identity:
                    if accepted and "delivered" not in row:
                        row["delivered"] = self.clock()
                        self._transitions_dirty = True
                    if (accepted or failed) and row["pending"]:
                        row["pending"] = False
                        self._transitions_dirty = True
            if self._transitions_dirty:
                self._save()

    def snapshot(self):
        with self.lock:
            return [dict(row) for row in self.rows.values()]

    def remind(self, key, identity, publish, is_pending):
        with self.lock:
            row = self.rows.get(key)
            if not row or row["identity"] != identity:
                return None
            view = project(row, self.clock())
            if row.get("reminded"):
                return "queued"
            if view["remaining"] is None or view["remaining"] > 0:
                return None
            if is_pending(row):
                return "pending"
            if view["state"] == "sent":
                return "queued" if publish(row) else None
            # Reserve the one post-delivery reminder before publishing.
            row["reminded"] = True
            try:
                self._save()
                if publish(row):
                    return "queued"
            except OSError:
                row.pop("reminded")
                self._save()
                raise
            row.pop("reminded")
            self._save()
            return None

    def maintain(self, *, channel=None, rename=None, retained=None):
        with self.lock:
            dirty = False
            for key, row in list(self.rows.items()):
                if channel is not None and row["channel"] == channel:
                    if rename:
                        row["channel"] = rename
                    else:
                        del self.rows[key]
                    dirty = True
                elif retained is not None and row["identity"] not in retained:
                    del self.rows[key]
                    dirty = True
            if dirty:
                self._save()
