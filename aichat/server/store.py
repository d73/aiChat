"""JSONL persistence with a disk-backed runtime message index."""

import json
import logging
import os
import sqlite3
import time
import threading
import uuid
import weakref
from contextlib import contextmanager
from pathlib import Path

from aichat.common.attachment_storage import UPLOAD_URL_PREFIX, upload_references
from aichat.common.atomic_io import atomic_write_text
from aichat.common.channel_names import BUILT_IN_CHANNELS, SYSTEM_CHANNEL, SYSTEM_READ_ONLY, is_system_channel, normalize_channel_name
from aichat.common.decision_cards import answered_card, closed_decision_card, ordinary_decision
from aichat.common.rotation import (
    DAY, archive_records, archived_attachment_messages, archived_id, archived_system_event,
    archived_system_index, recover_rotation, rotation_pending,
)
from aichat.server.system_events import SYSTEM_EVENT_UID_PREFIX, build_system_event

log = logging.getLogger(__name__)
SYSTEM_HISTORY_MAX_BYTES = 1024 * 1024
_SYSTEM_EVENT_AUTHORITY = object()


def _message_payload(message: dict) -> str:
    return json.dumps(message, ensure_ascii=False)


class MessageStore:
    def __init__(self, path: str):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        recover_rotation(self._path, self._path.parent / "archive")
        self._todos_path = self._path.parent / "todos.json"
        self._id_path = self._path.with_name(self._path.name + ".next-id")
        # An unnamed, file-backed SQLite database is deleted when it closes.
        # The existing JSONL log remains the source of truth across restarts.
        self._db = sqlite3.connect("", check_same_thread=False, isolation_level=None)
        weakref.finalize(self, self._db.close)
        self._db.executescript(
            "PRAGMA temp_store = FILE;"
            "PRAGMA cache_size = -2048;"
            "CREATE TABLE messages (position INTEGER PRIMARY KEY, msg_id INTEGER NOT NULL,"
            " uid TEXT, channel TEXT, has_channel INTEGER, sender TEXT, activity REAL, payload TEXT NOT NULL);"
            "CREATE INDEX messages_by_id ON messages(msg_id);"
            "CREATE INDEX messages_by_uid ON messages(uid);"
            "CREATE INDEX messages_by_channel ON messages(channel, position);"
            "CREATE INDEX decisions_by_time ON messages(activity)"
            " WHERE json_extract(payload, '$.type') = 'decision';"
        )
        self._next_id: int = 0  # monotonically increasing, survives deletions
        self._todos: dict[int, str] = {}  # msg_id → "todo" | "done"
        self._lock = threading.Lock()
        self._log_dirty = False
        self._log_error = None
        self._log_repair_required = False
        self._log_callbacks: list = []
        self._callbacks: list = []  # called on each new message
        self._archived_system = None
        self._todo_callbacks: list = []  # called on todo changes
        self._delete_callbacks: list = []  # called on message deletion
        self.upload_dir = self._path.parent.parent / "uploads"  # Default fallback
        self._load()
        if self._id_path.exists():
            try:
                marker = int(self._id_path.read_text(encoding="utf-8"))
                if marker < 0:
                    raise ValueError("next ID must not be negative")
                self._next_id = max(self._next_id, marker)
            except (OSError, ValueError) as exc:
                raise ValueError(f"Cannot read message ID marker {self._id_path.resolve()}: {exc}. The file was not changed.") from exc
        self._load_todos()

    def _load(self):
        if not self._path.exists():
            return
        max_id = -1
        self._db.execute("BEGIN")
        with open(self._path, "rb") as f:
            for i, raw_line in enumerate(f):
                if not raw_line.strip():
                    continue
                try:
                    msg = json.loads(raw_line.decode("utf-8"))
                    if is_system_channel(msg.get("channel")):
                        msg["channel"] = SYSTEM_CHANNEL
                    if "system_event" in msg and not (
                        msg.get("channel") == SYSTEM_CHANNEL and msg.get("sender") == "system"
                        and msg.get("sender_kind") == "system" and msg.get("type") == "system"
                        and isinstance(msg.get("uid"), str) and msg["uid"].startswith(SYSTEM_EVENT_UID_PREFIX)
                    ):
                        msg.pop("system_event")
                    if "id" not in msg:
                        msg["id"] = i
                    if msg["id"] > max_id:
                        max_id = msg["id"]
                    self._insert_message(msg)
                    # A complete JSON record without a newline must be rewritten
                    # before appending the next one.
                    if not raw_line.endswith(b"\n"):
                        self._log_dirty = True
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    if not raw_line.endswith(b"\n"):
                        self._log_repair_required = True
                        self._log_dirty = True
                        self._log_error = (f"Incomplete final record at line {i + 1}: {exc}. "
                                           "The file was left unchanged. Repair the log and restart; "
                                           "new messages are available only in this running session.")
                        log.warning("Message log %s: %s", self._path.resolve(), self._log_error)
                        break
                    raise ValueError(f"Cannot read message history {self._path.resolve()}, line {i + 1}: {exc}. The file was not changed.") from exc
        self._db.commit()
        self._next_id = max_id + 1

    def on_message(self, callback):
        """Register a callback(msg) called whenever a message is added."""
        self._callbacks.append(callback)

    def on_log_status(self, callback):
        self._log_callbacks.append(callback)

    def log_status(self):
        with self._lock:
            return {"path": str(self._path.resolve()), "error": self._log_error}

    def append_system_event(self, event_key, *, category, action, actor="server", job_id=None,
                            decision_id=None, channel=None, count=None, revision=None, agent=None,
                            rules_import=None):
        """Append an allowlisted server event once through the normal history stream."""
        uid, text, record = build_system_event(event_key, category=category, action=action, actor=actor,
                                               job_id=job_id, decision_id=decision_id, channel=channel,
                                               count=count, revision=revision, agent=agent,
                                               rules_import=rules_import)
        return self.add("system", text, msg_type="system", channel=SYSTEM_CHANNEL, uid=uid, once=True,
                        sender_kind="system", _system_event=record, _authority=_SYSTEM_EVENT_AUTHORITY)

    def add(self, sender: str, text: str, msg_type: str = "chat",
            attachments: list | None = None, reply_to: int | None = None,
            channel: str = "general",
            metadata: dict | None = None,
            uid: str | None = None,
            timestamp: float | None = None,
            time_str: str | None = None,
            _bulk: bool = False, *,
            sender_kind: str | None = None,
            sender_identity: str | None = None,
            sender_base: str | None = None,
            once: bool = False,
            _from_decision_mail: bool = False, _verified_operator: bool = False,
            _system_event: dict | None = None, _authority=None) -> dict:
        """Add a message. With once=True, persist its stable UID before delivery."""
        if once and (not uid or _bulk):
            raise ValueError("An idempotent message requires a UID and immediate persistence")
        if _system_event is not None and _authority is not _SYSTEM_EVENT_AUTHORITY:
            raise ValueError(SYSTEM_READ_ONLY)
        if _system_event is None and (is_system_channel(channel) or (
                isinstance(uid, str) and uid.startswith(SYSTEM_EVENT_UID_PREFIX))):
            raise ValueError(SYSTEM_READ_ONLY)
        persistence_error = None
        log_status_changed = False
        with self._lock:
            if reply_to is not None and self._is_system_message_locked(reply_to):
                raise ValueError(SYSTEM_READ_ONLY)
            if once:
                row = self._db.execute(
                    "SELECT payload FROM messages WHERE uid = ?"
                    + (" AND json_type(payload, '$.system_event') = 'object'" if _system_event is not None else "")
                    + " ORDER BY position LIMIT 1", (json.dumps(uid),)
                ).fetchone()
                if row:
                    return json.loads(row[0])
                if _system_event is not None:
                    event_paths, _ = self._archived_system_locked()
                    archive = event_paths.get(uid)
                    if archive is not None and (previous := archived_system_event(archive, uid)) is not None:
                        return previous
            previous_error = self._log_error
            ts = timestamp if timestamp is not None else time.time()
            msg = {
                "id": self._next_id,
                "uid": uid or str(uuid.uuid4()),
                "sender": sender,
                "text": text,
                "type": msg_type,
                "timestamp": ts,
                "time": time_str or time.strftime("%H:%M:%S"),
                "attachments": attachments or [],
                "channel": channel,
            }
            if reply_to is not None:
                msg["reply_to"] = reply_to
            if sender_kind is not None:
                msg["sender_kind"] = sender_kind
            if sender_identity is not None:
                msg["sender_identity"] = sender_identity
            if sender_base is not None:
                msg["sender_base"] = sender_base
            # The decision mail relay sets provenance at ingestion. Keep it
            # outside caller-supplied metadata and with the message's lifetime.
            if _from_decision_mail:
                msg["from_decision_mail"] = True
            if _verified_operator:
                msg["verified_operator"] = True
            if _system_event is not None:
                msg["system_event"] = _system_event
            if metadata:
                msg["metadata"] = metadata
            position = self._insert_message(msg)
            self._next_id += 1
            if _bulk:
                self._log_dirty = True
            else:
                try:
                    self._persist_added_message(msg, require_rewrite=once)
                    self._log_dirty = False
                    self._log_error = None
                except OSError as exc:
                    if once:
                        self._db.execute("DELETE FROM messages WHERE position = ?", (position,))
                        self._next_id -= 1
                        raise
                    self._log_dirty = True
                    persistence_error = str(exc)
                    self._log_error = persistence_error
                    log.warning("Message %s delivered but log write failed: %s", msg["id"], exc)
                log_status_changed = self._log_error != previous_error

        # Fire callbacks outside the lock (skip during bulk import)
        if not _bulk:
            if log_status_changed:
                for cb in self._log_callbacks:
                    try:
                        cb()
                    except Exception:
                        log.exception("Log status callback failed")
            for cb in self._callbacks:
                try:
                    cb(msg)
                except Exception:
                    pass

        if persistence_error:
            return {**msg, "persistence_error": persistence_error}
        return msg

    def flush_bulk(self):
        """Flush newly indexed messages to the JSONL log after bulk adds."""
        with self._lock:
            self._rewrite()
            self._log_dirty = False

    def _persist_added_message(self, msg: dict, *, require_rewrite: bool) -> None:
        """Persist the indexed record while the caller holds the store lock."""
        self._require_writable_log()
        if require_rewrite or self._log_dirty:
            self._rewrite()
            return
        with open(self._path, "a", encoding="utf-8") as stream:
            stream.write(_message_payload(msg) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    @staticmethod
    def _message_fields(msg):
        timestamp = msg.get("timestamp")
        activity = timestamp if isinstance(timestamp, (int, float)) and timestamp > 0 else None
        return (
            msg["id"], json.dumps(msg.get("uid")), json.dumps(msg.get("channel", "general")), "channel" in msg,
            json.dumps(msg.get("sender")), activity, _message_payload(msg),
        )

    def _insert_message(self, msg):
        return self._db.execute(
            "INSERT INTO messages (msg_id, uid, channel, has_channel, sender, activity, payload)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            self._message_fields(msg),
        ).lastrowid

    def _message_row(self, msg_id):
        row = self._db.execute(
            "SELECT position, payload FROM messages WHERE msg_id = ? ORDER BY position LIMIT 1", (msg_id,)
        ).fetchone()
        return (row[0], json.loads(row[1])) if row else (None, None)

    def _save_message(self, position, msg):
        self._db.execute(
            "UPDATE messages SET msg_id = ?, uid = ?, channel = ?, has_channel = ?, sender = ?, activity = ?, payload = ?"
            " WHERE position = ?",
            (*self._message_fields(msg), position),
        )

    def answer_decision(self, msg_id: int, chosen: str, pending_owner) -> dict | None:
        """Caller holds the Jobs guard. Serialize validation and persistence here."""
        with self._lock:
            position, card = self._message_row(msg_id)
            if not card:
                return None
            updated = answered_card(card, chosen, pending_owner)
            try:
                self._save_message(position, updated)
                self._rewrite()
            except OSError as exc:
                self._save_message(position, card)
                raise OSError(exc.errno, f"Could not save decision: {exc}", str(self._path.resolve())) from exc
            return updated

    def update_reply_to(self, msg_id: int, reply_to: int):
        """Set reply_to on an existing message (used by import to rebuild links)."""
        with self._lock:
            position, msg = self._message_row(msg_id)
            if (msg is not None and not is_system_channel(msg.get("channel"))
                    and not msg.get("verified_operator")
                    and not self._is_system_message_locked(reply_to)):
                msg["reply_to"] = reply_to
                self._save_message(position, msg)
                self._rewrite()

    def _require_writable_log(self) -> None:
        if self._log_repair_required:
            raise OSError(self._log_error)

    def _rewrite(self):
        """Stream the runtime index to the JSONL log before atomically replacing it."""
        self._require_writable_log()
        rows = self._db.execute("SELECT payload FROM messages ORDER BY position")
        atomic_write_text(self._path, (payload + "\n" for (payload,) in rows))

    def archive_for_id(self, msg_id):
        with self._lock:
            return archived_id(self._path.parent / "archive", "messages", msg_id)

    @contextmanager
    def lease_wake_source(self, msg_id, uid, matches_channel, scope_deleted):
        """Verify a source belongs to the persisted chat log during admission."""
        with self._lock:
            if not self._wake_history_ready():
                yield "unavailable", None
                return
            _, message = self._message_row(msg_id)
            if message is None:
                archived = archived_id(self._path.parent / "archive", "messages", msg_id)
                yield ("retired" if archived is not None or scope_deleted() else "unavailable"), None
                return
            channel = message.get("channel", "general")
            if message.get("uid") == uid and matches_channel(channel):
                yield "live", channel
            else:
                yield "unavailable", None

    def _wake_history_ready(self):
        return not (self._log_dirty or self._log_repair_required or rotation_pending(self._path))

    @contextmanager
    def lease_wake_scope(self, channel, scope_deleted):
        """Return the retired prefix and the durable chat allocation high-water mark."""
        with self._lock:
            if not self._wake_history_ready():
                yield "deferred", None, None
                return
            oldest, = self._db.execute(
                "SELECT MIN(msg_id) FROM messages WHERE channel = ?", (json.dumps(channel),)
            ).fetchone()
            high_water = self._next_id - 1
            if oldest is None and scope_deleted():
                yield "removed", high_water, high_water
            else:
                # Rotation can remove younger IDs while earlier messages still live.
                yield "live", high_water if oldest is None else oldest - 1, high_water

    def rotate(self, limits, now):
        """Archive past the retention limits while keeping the live SQL index in sync."""
        with self._lock:
            recover_rotation(self._path, self._path.parent / "archive")
            if self._log_error or self._log_repair_required or not self._path.is_file():
                return None
            physical_size = self._path.stat().st_size
            system_size, = self._db.execute(
                "SELECT COALESCE(SUM(LENGTH(CAST(payload AS BLOB)) + 1), 0) FROM messages WHERE channel = ?",
                (json.dumps(SYSTEM_CHANNEL),),
            ).fetchone()
            chat_size = max(0, physical_size - system_size)
            cutoff = now - limits.max_days * DAY
            oldest, = self._db.execute("SELECT MIN(activity) FROM messages").fetchone()
            if (chat_size < limits.max_bytes and system_size < SYSTEM_HISTORY_MAX_BYTES
                    and (oldest is None or oldest >= cutoff)):
                return None
            self._db.execute("CREATE TEMP TABLE rotation_selection (position INTEGER PRIMARY KEY)")
            try:
                age_selection = self._db.execute(
                    "INSERT INTO rotation_selection SELECT position FROM messages WHERE activity < ?",
                    (cutoff,),
                ).rowcount
                self._select_size_overflow(limits.max_bytes, 0 if age_selection else chat_size, False)
                self._select_size_overflow(SYSTEM_HISTORY_MAX_BYTES, 0, True)
                rows = self._db.execute(
                    "SELECT msg_id, activity FROM messages JOIN rotation_selection USING (position)"
                )
                ids, dates = [], []
                for msg_id, timestamp in rows:
                    ids.append(msg_id)
                    if timestamp is not None and 0 < timestamp < 253402300800:
                        dates.append(timestamp)
                if not ids:
                    return None
                system_records = self._db.execute(
                    "SELECT msg_id, uid, json_type(payload, '$.system_event')"
                    " FROM messages JOIN rotation_selection USING (position) WHERE channel = ?",
                    (json.dumps(SYSTEM_CHANNEL),),
                ).fetchall()
                system_ids = [msg_id for msg_id, _, _ in system_records]
                event_uids = [json.loads(uid) for _, uid, kind in system_records if kind == "object"]
                atomic_write_text(self._id_path, str(self._next_id))
                self._db.execute("BEGIN")
                try:
                    result = archive_records(
                        self._path, "messages", dates, ids,
                        lambda: (line.encode("utf-8") for line in self._rotation_lines(archived=True)),
                        self._rotation_lines, self._commit_rotation, now, system_event_uids=event_uids,
                        system_message_ids=system_ids,
                    )
                except BaseException:
                    self._db.rollback()
                    raise
                self._db.commit()
                if system_ids:
                    self._archived_system = None
                self._log_dirty = False
                return result
            finally:
                self._db.execute("DROP TABLE rotation_selection")

    def _select_size_overflow(self, max_bytes, physical_size, is_system):
        operation = "=" if is_system else "!="
        remaining = f"position NOT IN (SELECT position FROM rotation_selection) AND channel {operation} ?"
        parameters = (json.dumps(SYSTEM_CHANNEL),)
        line_size = "LENGTH(CAST(payload AS BLOB)) + 1"
        live_bytes, = self._db.execute(
            f"SELECT COALESCE(SUM({line_size}), 0) FROM messages WHERE {remaining}", parameters,
        ).fetchone()
        if max(live_bytes, physical_size) < max_bytes:
            return
        rows = self._db.execute(
            f"SELECT position, {line_size} FROM messages WHERE {remaining} ORDER BY activity, position", parameters,
        )
        positions = []
        for position, size in rows:
            positions.append((position,))
            live_bytes -= size
            if live_bytes <= max_bytes // 2:
                break
        self._db.executemany("INSERT INTO rotation_selection VALUES (?)", positions)

    def _rotation_lines(self, *, archived=False):
        match = "IN" if archived else "NOT IN"
        rows = self._db.execute(
            f"SELECT payload FROM messages WHERE position {match} "
            "(SELECT position FROM rotation_selection) ORDER BY position"
        )
        return (payload + "\n" for (payload,) in rows)

    def _commit_rotation(self):
        self._db.execute("DELETE FROM messages WHERE position IN (SELECT position FROM rotation_selection)")
        self._rewrite()

    def next_job_id_from_history(self) -> int:
        """Reserve IDs referenced by breadcrumbs written before Job ID persistence."""
        highest_id = 0
        before_id = self.last_id + 1
        while True:
            messages, has_more = self.get_before(before_id, count=512)
            for message in messages:
                if message.get("type") != "job_created":
                    continue
                metadata = message.get("metadata")
                job_id = metadata.get("job_id") if isinstance(metadata, dict) else None
                if type(job_id) is int and highest_id < job_id < 2**53 - 1:
                    highest_id = job_id
            if not has_more:
                return highest_id + 1
            before_id = messages[0]["id"]

    def get_by_id(self, msg_id: int) -> dict | None:
        with self._lock:
            return self._message_row(msg_id)[1]

    def close_job_decisions(self, channel, links, owner):
        """Commit all matching pending cards in one log replacement."""
        with self._lock:
            originals, updated = [], []
            try:
                for link in links:
                    position, card = self._message_row(link["message_id"])
                    if (not ordinary_decision(card) or card["uid"] != link["message_uid"]
                            or card.get("channel", "general") != channel
                            or card["metadata"].get("resolved") or card["metadata"].get("chosen")):
                        continue
                    originals.append((position, card))
                    closed = closed_decision_card(card, owner)
                    self._save_message(position, closed)
                    updated.append(closed)
                if updated:
                    self._rewrite()
            except OSError:
                for position, card in originals:
                    self._save_message(position, card)
                raise
            return updated

    def _archived_system_locked(self):
        if self._archived_system is None:
            self._archived_system = archived_system_index(self._path.parent / "archive")
        return self._archived_system

    def _is_system_message_locked(self, msg_id):
        if type(msg_id) is not int:
            return False
        message = self._message_row(msg_id)[1]
        if message is not None:
            return is_system_channel(message.get("channel"))
        _, archived_ids = self._archived_system_locked()
        return msg_id in archived_ids

    def is_system_message(self, msg_id):
        with self._lock:
            return self._is_system_message_locked(msg_id)

    def get_by_uid(self, uid: str) -> dict | None:
        with self._lock:
            row = self._db.execute(
                "SELECT payload FROM messages WHERE uid = ? ORDER BY position LIMIT 1",
                (json.dumps(uid),),
            ).fetchone()
            return json.loads(row[0]) if row else None

    @staticmethod
    def _decode_history_rows(rows) -> list[dict]:
        return [json.loads(payload) for (payload,) in rows]

    def _history_rows(
        self, channel: str | None, window: str, *window_params: int,
        boundary: tuple[str, int] | None = None,
    ) -> sqlite3.Cursor:
        """Select a position-ordered history page while the caller holds the lock."""
        where, params = "", ()
        if boundary is not None:
            predicate, msg_id = boundary
            where, params = " WHERE " + predicate, (msg_id,)
        if channel:
            where += (" AND " if where else " WHERE ") + "channel = ?"
            params += (json.dumps(SYSTEM_CHANNEL if is_system_channel(channel) else channel),)
        return self._db.execute(
            "SELECT payload FROM messages" + where + window,
            (*params, *window_params),
        )

    def get_message_context(self, message: dict, count: int = 15) -> list[dict]:
        with self._lock:
            channel = json.dumps(message["channel"])
            earlier = self._db.execute(
                "SELECT payload FROM messages WHERE channel = ? AND msg_id < ? "
                "ORDER BY msg_id DESC LIMIT ?", (channel, message["id"], count),
            ).fetchall()
            later = self._db.execute(
                "SELECT payload FROM messages WHERE channel = ? AND msg_id > ? "
                "ORDER BY msg_id LIMIT ?", (channel, message["id"], count),
            ).fetchall()
            return [
                *self._decode_history_rows(reversed(earlier)),
                message,
                *self._decode_history_rows(later),
            ]

    def get_recent(self, count: int = 50, channel: str | None = None) -> list[dict]:
        with self._lock:
            if count <= 0:
                return self._decode_history_rows(
                    self._history_rows(channel, " ORDER BY position LIMIT -1 OFFSET ?", -count)
                )
            messages = self._decode_history_rows(
                self._history_rows(channel, " ORDER BY position DESC LIMIT ?", count)
            )
            messages.reverse()
            return messages

    def get_before(self, before_id: int, count: int = 50, channel: str | None = None) -> tuple[list[dict], bool]:
        """Up to `count` messages older than `before_id` (oldest first) and whether more exist."""
        count = max(1, count)
        with self._lock:
            rows = self._history_rows(
                channel, " ORDER BY position DESC LIMIT ?", count + 1, boundary=("msg_id < ?", before_id),
            ).fetchall()
            return self._decode_history_rows(reversed(rows[:count])), len(rows) > count

    def count_channel(self, channel: str) -> int:
        channel = SYSTEM_CHANNEL if is_system_channel(channel) else channel
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM messages WHERE channel = ?", (json.dumps(channel),)).fetchone()[0]

    def channel_activity(self) -> dict[str, float]:
        """Epoch timestamp of the newest message in each channel that has any."""
        with self._lock:
            return {
                json.loads(channel): timestamp
                for channel, timestamp in self._db.execute(
                    "SELECT channel, MAX(activity) FROM messages WHERE activity IS NOT NULL GROUP BY channel"
                )
            }

    def get_since(self, since_id: int = 0, channel: str | None = None, *, limit: int | None = None) -> list[dict]:
        with self._lock:
            rows = self._history_rows(
                channel, " ORDER BY position LIMIT ?", limit if limit is not None else -1,
                boundary=("msg_id > ?", since_id),
            )
            return self._decode_history_rows(rows)

    def filter_inbox(self, items, dismiss=()):
        # Scope dismissals to history, independent of team and browser.
        path = self._path.with_name(self._path.name + ".inbox.json")
        with self._lock:
            hidden = {tuple(key) for key in json.loads(path.read_text("utf-8"))} if path.exists() else set()
            current = {(item["job"], item["id"], item["timestamp"]): item for item in items}
            additions = (current.keys() & set(dismiss)) - hidden
            if additions:
                hidden.update(additions)
                atomic_write_text(path, json.dumps(list(hidden)))
            return [item for key, item in current.items() if key not in hidden]

    def inbox_candidates(self, username: str) -> list[dict]:
        """Include direct replies even when their text has no mentions."""
        with self._lock:
            rows = self._db.execute(
                """SELECT payload FROM messages
                   WHERE instr(lower(payload), lower(?)) OR instr(payload, '"reply_to"')
                   ORDER BY position""", ("@" + username if username.isascii() else "@",)
            )
            return self._decode_history_rows(rows)

    def decision_messages_since(self, cutoff: float) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT payload FROM messages WHERE json_extract(payload, '$.type') = 'decision'"
                " AND activity > ? AND channel != ? ORDER BY position", (cutoff, json.dumps(SYSTEM_CHANNEL)),
            )
            return self._decode_history_rows(rows)

    def operator_chat_after(self, msg_id: int, *, channel: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT payload FROM messages WHERE msg_id > ?"
                " AND json_type(payload, '$.verified_operator') = 'true'"
                " AND json_extract(payload, '$.type') = 'chat'"
                " AND (channel = ? OR json_extract(payload, '$.reply_to') = ?)"
                " ORDER BY msg_id", (msg_id, json.dumps(channel), msg_id),
            )
            return self._decode_history_rows(rows)

    def record_decision_chat_outcome(self, msg_id, message_uid, evidence, *, resolve):
        """Persist evidence against the exact open card without overwriting a choice."""
        with self._lock:
            position, card = self._message_row(msg_id)
            if (not ordinary_decision(card) or card.get("uid") != message_uid
                    or card["metadata"].get("resolved") or card["metadata"].get("chosen")
                    or is_system_channel(card.get("channel"))):
                return None
            if resolve:
                updated = {**card, "decision_chat_resolution": evidence, "metadata": {
                    **card["metadata"], "resolved": True, "chosen": evidence["outcome"],
                }}
            else:
                if card.get("decision_mail_suppression"):
                    return None
                updated = {**card, "decision_mail_suppression": evidence}
            self._save_message(position, updated)
            try:
                self._rewrite()
            except (OSError, sqlite3.Error):
                self._save_message(position, card)
                raise
            return updated

    def prune_decision_chat_evidence(self, cutoff):
        with self._lock:
            rows = self._db.execute(
                "SELECT position, payload FROM messages WHERE activity <= ?"
                " AND (json_type(payload, '$.decision_chat_resolution') IS NOT NULL"
                " OR json_type(payload, '$.decision_mail_suppression') IS NOT NULL)", (cutoff,),
            ).fetchall()
            if not rows:
                return
            try:
                for position, payload in rows:
                    card = json.loads(payload)
                    card.pop("decision_chat_resolution", None)
                    card.pop("decision_mail_suppression", None)
                    self._save_message(position, card)
                self._rewrite()
            except (OSError, sqlite3.Error):
                for position, payload in rows:
                    self._save_message(position, json.loads(payload))
                raise

    @contextmanager
    def decision_send_guard(self, msg_id, message_uid):
        """Serialize the final send fence with chat resolution and browser choices."""
        with self._lock:
            _, card = self._message_row(msg_id)
            yield bool(
                ordinary_decision(card) and card.get("uid") == message_uid
                and not card["metadata"].get("resolved") and not card["metadata"].get("chosen")
                and not card.get("decision_mail_suppression")
            )

    @contextmanager
    def locked_attachment_messages(self):
        """Stream attachment-bearing records while preventing concurrent chat writes."""
        with self._lock:
            rows = self._db.execute(
                "SELECT payload FROM messages WHERE instr(payload, ?) > 0",
                (UPLOAD_URL_PREFIX,),
            )
            try:
                yield (json.loads(payload) for (payload,) in rows)
            finally:
                rows.close()

    def archived_attachment_messages(self):
        """Read archived messages while the caller holds the chat lock."""
        return archived_attachment_messages(self._path.parent / "archive", "messages")

    def delete(self, msg_ids: list[int]) -> list[int]:
        """Delete messages by ID. Returns list of IDs actually deleted."""
        deleted = []
        deleted_attachments = []
        with self._lock:
            for mid in msg_ids:
                position, msg = self._message_row(mid)
                if msg is None or is_system_channel(msg.get("channel")):
                    continue
                deleted_attachments.extend(path.split("/")[-1] for path in upload_references([msg]))
                self._todos.pop(mid, None)
                self._db.execute("DELETE FROM messages WHERE position = ?", (position,))
                deleted.append(mid)
            if deleted:
                self._rewrite_jsonl()
                self._save_todos()

        # Clean up uploaded images outside the lock
        for filename in deleted_attachments:
            filepath = self.upload_dir / filename
            if filepath.exists():
                try:
                    filepath.unlink()
                except Exception:
                    pass

        # Fire callbacks
        for cb in self._delete_callbacks:
            try:
                cb(deleted)
            except Exception:
                pass

        return deleted

    def on_delete(self, callback):
        """Register a callback(ids) called when messages are deleted."""
        self._delete_callbacks.append(callback)

    def update_message(self, msg_id: int, updates: dict) -> dict | None:
        """Update fields on a message. Returns the updated message or None."""
        with self._lock:
            position, msg = self._message_row(msg_id)
            if (msg is None or is_system_channel(msg.get("channel")) or is_system_channel(updates.get("channel"))
                    or "system_event" in updates or "verified_operator" in updates
                    or (msg.get("verified_operator") and updates.keys() & {
                        "id", "uid", "sender", "sender_kind", "sender_identity", "channel", "reply_to", "timestamp",
                    })
                    or self._is_system_message_locked(updates.get("reply_to"))):
                return None
            msg.update(updates)
            self._save_message(position, msg)
            self._rewrite_jsonl()
            return msg

    def mark_decisions_emailed(self, deliveries: set[tuple[int, str]]) -> list[dict]:
        """Persist verified deliveries on exact decisions, returning changed rows."""
        if not deliveries:
            return []
        with self._lock:
            previous = {}
            changed = []
            try:
                for msg_id, message_uid in deliveries:
                    position, message = self._message_row(msg_id)
                    if (not isinstance(message_uid, str) or not message_uid
                            or not message or message.get("uid") != message_uid
                            or message.get("type") != "decision" or message.get("decision_emailed") is True):
                        continue
                    updated = {**message, "decision_emailed": True}
                    previous[position] = message
                    self._save_message(position, updated)
                    changed.append(updated)
                if changed:
                    self._rewrite()
            except (OSError, sqlite3.Error):
                for position, message in previous.items():
                    self._save_message(position, message)
                raise
            return changed

    def _rewrite_jsonl(self):
        """Save the ID high-water mark before rewriting messages."""
        self._log_dirty = True
        self._require_writable_log()
        atomic_write_text(self._id_path, str(self._next_id))
        self._rewrite()
        self._log_dirty = False

    def _delete_channel_messages(self, channel, *, include_legacy_general, always_rewrite):
        # Match the normal channel index, but keep channel-less legacy messages
        # when deleting an explicitly named channel.
        where = "channel = ?"
        if not include_legacy_general and channel == "general":
            where += " AND has_channel"
        parameters = (json.dumps(channel),)
        todo_ids = [
            msg_id for msg_id in self._todos
            if self._db.execute("SELECT 1 FROM messages WHERE msg_id = ? AND " + where, (msg_id, *parameters)).fetchone()
        ]
        removed = self._db.execute("DELETE FROM messages WHERE " + where, parameters).rowcount
        if removed or always_rewrite:
            self._rewrite_jsonl()
        if removed:
            for msg_id in todo_ids:
                del self._todos[msg_id]
            self._save_todos()

    def clear(self, channel: str | None = None, *, allow_system=False):
        """Wipe messages and rewrite the log file."""
        with self._lock:
            if channel:
                if is_system_channel(channel):
                    if not allow_system:
                        raise ValueError(SYSTEM_READ_ONLY)
                    channel = SYSTEM_CHANNEL
                self._delete_channel_messages(channel, include_legacy_general=True, always_rewrite=True)
            else:
                if allow_system:
                    self._db.execute("DELETE FROM messages")
                else:
                    self._db.execute("DELETE FROM messages WHERE channel != ?", (json.dumps(SYSTEM_CHANNEL),))
                self._rewrite_jsonl()
                self._todos.clear()
                self._save_todos()

    def rename_channel(self, old_name: str, new_name: str):
        """Migrate all messages from old_name to new_name."""
        if normalize_channel_name(old_name) in BUILT_IN_CHANNELS or normalize_channel_name(new_name) in BUILT_IN_CHANNELS:
            raise ValueError("Built-in channel names are reserved.")
        with self._lock:
            self._rename_field("channel", "channel = ? AND has_channel", old_name, new_name)

    def rename_sender(self, old_name: str, new_name: str, identity: str | None = None) -> int:
        """Rename matching agent messages. Legacy history can match only the exact old ID."""
        def matches_identity(msg):
            return not is_system_channel(msg.get("channel")) and msg.get("sender_kind") != "human" and (
                not msg.get("sender_identity") or msg["sender_identity"] == identity
            )

        with self._lock:
            return self._rename_field("sender", "sender = ?", old_name, new_name, matches_identity)

    def _rename_field(self, field, condition, old_name, new_name, include=None):
        position = updated = 0
        while True:
            rows = self._db.execute(
                "SELECT position, payload FROM messages WHERE position > ? AND " + condition
                + " ORDER BY position LIMIT 128",
                (position, json.dumps(old_name)),
            ).fetchall()
            if not rows:
                break
            for position, payload in rows:
                msg = json.loads(payload)
                if include is None or include(msg):
                    msg[field] = new_name
                    self._save_message(position, msg)
                    updated += 1
        if updated:
            self._rewrite_jsonl()
        return updated

    def delete_channel(self, name: str):
        """Remove all messages belonging to a deleted channel."""
        if normalize_channel_name(name) in BUILT_IN_CHANNELS:
            raise ValueError("Built-in channels cannot be deleted.")
        with self._lock:
            self._delete_channel_messages(name, include_legacy_general=False, always_rewrite=False)

    # --- Todos ---

    def _load_todos(self):
        # Migrate old pins.json (list of ints) → todos.json (dict of id→status)
        old_pins = self._todos_path.parent / "pins.json"
        if old_pins.exists() and not self._todos_path.exists():
            try:
                ids = json.loads(old_pins.read_text("utf-8"))
                if isinstance(ids, list):
                    self._todos = {int(i): "todo" for i in ids}
                    self._save_todos()
                    old_pins.unlink()
            except (OSError, ValueError, TypeError) as exc:
                raise ValueError(f"Cannot migrate pinned messages from {old_pins.resolve()}: {exc}. Check the file before retrying.") from exc

        if self._todos_path.exists():
            try:
                raw = json.loads(self._todos_path.read_text("utf-8"))
                self._todos = {int(k): v for k, v in raw.items()}
            except (OSError, ValueError, TypeError) as exc:
                raise ValueError(f"Cannot load pinned messages from {self._todos_path.resolve()}: {exc}. The file was not changed.") from exc
        self._todos = {msg_id: status for msg_id, status in self._todos.items()
                       if not self._is_system_message_locked(msg_id)}

    def _save_todos(self):
        atomic_write_text(
            self._todos_path,
            json.dumps({str(k): v for k, v in self._todos.items()}, indent=2),
        )

    def on_todo(self, callback):
        """Register a callback(msg_id, status) called on todo changes.
        status is 'todo', 'done', or None (removed)."""
        self._todo_callbacks.append(callback)

    def _fire_todo(self, msg_id: int, status: str | None):
        for cb in self._todo_callbacks:
            try:
                cb(msg_id, status)
            except Exception:
                pass

    def add_todo(self, msg_id: int) -> bool:
        with self._lock:
            if self._is_system_message_locked(msg_id) or not self._db.execute(
                    "SELECT 1 FROM messages WHERE msg_id = ?", (msg_id,)).fetchone():
                return False
            self._todos[msg_id] = "todo"
            self._save_todos()
        self._fire_todo(msg_id, "todo")
        return True

    def complete_todo(self, msg_id: int) -> bool:
        with self._lock:
            if msg_id not in self._todos:
                return False
            self._todos[msg_id] = "done"
            self._save_todos()
        self._fire_todo(msg_id, "done")
        return True

    def reopen_todo(self, msg_id: int) -> bool:
        with self._lock:
            if msg_id not in self._todos:
                return False
            self._todos[msg_id] = "todo"
            self._save_todos()
        self._fire_todo(msg_id, "todo")
        return True

    def remove_todo(self, msg_id: int) -> bool:
        with self._lock:
            if msg_id not in self._todos:
                return False
            del self._todos[msg_id]
            self._save_todos()
        self._fire_todo(msg_id, None)
        return True

    def get_todo_status(self, msg_id: int) -> str | None:
        return self._todos.get(msg_id)

    def get_todos(self) -> dict[int, str]:
        """Returns {msg_id: status} for all todos."""
        return dict(self._todos)

    TODO_SUMMARY_TEXT_MAX = 500

    @classmethod
    def _todo_summary(cls, msg: dict, status: str) -> dict:
        """Just enough of a pinned message to render it without the message in the DOM."""
        text = msg.get("text") or ""
        if len(text) > cls.TODO_SUMMARY_TEXT_MAX:
            text = text[:cls.TODO_SUMMARY_TEXT_MAX].rstrip() + "..."
        return {
            "id": msg["id"],
            "status": status,
            "sender": msg.get("sender", ""),
            "text": text,
            "time": msg.get("time", ""),
            "timestamp": msg.get("timestamp", 0),
            "channel": msg.get("channel", "general"),
        }

    def get_todo_summary(self, msg_id: int) -> dict | None:
        """Summary of one pinned message, or None if it isn't pinned or no longer exists."""
        with self._lock:
            status = self._todos.get(msg_id)
            if status is None:
                return None
            _, msg = self._message_row(msg_id)
            return self._todo_summary(msg, status) if msg is not None else None

    def _todo_message_rows(self, status=None):
        rows = []
        for msg_id, todo_status in self._todos.items():
            if not status or status == todo_status:
                position, msg = self._message_row(msg_id)
                if msg is not None:
                    rows.append((position, msg, todo_status))
        return sorted(rows, key=lambda row: row[0])

    def get_todo_summaries(self) -> dict[int, dict]:
        """Return summaries of pinned messages that still exist."""
        with self._lock:
            return {msg["id"]: self._todo_summary(msg, status) for _, msg, status in self._todo_message_rows()}

    def get_todo_messages(self, status: str | None = None) -> list[dict]:
        """Get todo messages, optionally filtered by status."""
        with self._lock:
            return [msg for _, msg, _ in self._todo_message_rows(status)]

    @property
    def last_id(self) -> int:
        with self._lock:
            row = self._db.execute("SELECT msg_id FROM messages ORDER BY position DESC LIMIT 1").fetchone()
            return row[0] if row else -1
