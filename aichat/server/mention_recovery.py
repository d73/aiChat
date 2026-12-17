"""Track human mention delivery independently of terminal input acceptance."""

import json
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from aichat.server.mention_history import MentionHistory
from aichat.common.atomic_io import atomic_write_text

log = logging.getLogger(__name__)
RECENT_RECEIPTS = 4096
# Allow the Windows console's 30-second input drain, plus wrapper lookups and acknowledgment.
WAKE_CLAIM_SECONDS = 60


@dataclass(frozen=True)
class PendingMention:
    message_id: int
    terminal_accepted: bool | None = None
    followup_sent: bool = False
    followup_claimed_at: float | None = None

    @property
    def needs_followup(self) -> bool:
        return self.terminal_accepted is False and not self.followup_sent


class MentionRecovery:
    def __init__(self, directory: Path):
        self.history = MentionHistory(directory)
        self._path = directory / "mention_recovery.json"
        self._lock = threading.Lock()
        self._pending: dict[tuple[str, str], PendingMention] = {}
        # Routing runs asynchronously after the saved message becomes readable.
        self._receipts: OrderedDict[tuple[str, int], None] = OrderedDict()
        try:
            rows = json.loads(self._path.read_text(encoding="utf-8"))
            self._pending = {(row["identity"], row["channel"]): PendingMention(**row["mention"]) for row in rows}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError):
            log.exception("Could not load pending mention recovery state")

    def _save_locked(self, pending: dict[tuple[str, str], PendingMention]) -> None:
        rows = [
            {"identity": identity, "channel": channel, "mention": asdict(mention)}
            for (identity, channel), mention in pending.items()
        ]
        self._path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self._path, json.dumps(rows))
        self._pending = pending

    def _save_if_changed_locked(self, pending: dict[tuple[str, str], PendingMention]) -> None:
        if pending != self._pending:
            self._save_locked(pending)

    def _mentions_for_locked(self, identity: str) -> Iterator[tuple[str, PendingMention]]:
        for (owner, channel), mention in self._pending.items():
            if owner == identity:
                yield channel, mention

    def track(self, identity: str, channel: str, message_id: int):
        with self._lock:
            key = (identity, channel)
            current = self._pending.get(key)
            if (identity, message_id) in self._receipts or (current and current.message_id >= message_id):
                return
            self._save_locked({**self._pending, key: PendingMention(message_id)})

    def delivered(self, identity: str, messages: list[dict]):
        try:
            self.history.observe(identity, messages)
        except OSError:
            log.exception("Could not persist mention read receipt")
        with self._lock:
            pending = self._pending.copy()
            for message in messages:
                if message.get("sender_kind") != "human":
                    continue
                message_id = message["id"]
                receipt = (identity, message_id)
                self._receipts[receipt] = None
                self._receipts.move_to_end(receipt)
                if len(self._receipts) > RECENT_RECEIPTS:
                    self._receipts.popitem(last=False)
                key = (identity, message.get("channel", "general"))
                current = pending.get(key)
                if current and current.message_id == message_id:
                    del pending[key]
                    log.info("MCP returned human mention #%s for registration %s", message_id, identity)
            if pending != self._pending:
                # MCP is already returning these messages. Honor that receipt in this
                # process even if persistence is temporarily unavailable.
                self._pending = pending
                self._save_locked(pending)

    def terminal_attempt(self, identity: str, message_id: int, accepted: bool, *, receipts=(), final: bool = False):
        log.info(
            "Terminal attempt for human mention #%s registration %s: %s",
            message_id,
            identity,
            "accepted" if accepted else "unconfirmed",
        )
        pending_retry = False
        with self._lock:
            for channel, current in self._mentions_for_locked(identity):
                if current.message_id == message_id:
                    key = (identity, channel)
                    if final and not accepted:
                        pending = self._pending.copy()
                        del pending[key]
                        self._save_locked(pending)
                        break
                    updated = replace(
                        current, terminal_accepted=current.terminal_accepted is True or accepted,
                    )
                    pending_retry = updated.needs_followup
                    if updated != current:
                        self._save_locked({**self._pending, key: updated})
                    break
        self.history.attempt_channel(identity, message_id, accepted, receipts=receipts, pending_retry=pending_retry)

    def has_pending_followup(self, identity: str) -> bool:
        with self._lock:
            return any(mention.needs_followup for _, mention in self._mentions_for_locked(identity))

    def claim(
        self,
        identity: str,
        get_message: Callable[[int], dict | None],
        *,
        reserved_id: int | None = None,
    ) -> dict | None:
        """Reserve at most one ordinary follow-up for an attempted, unread watermark."""
        with self._lock:
            pending = self._pending.copy()
            wake = None
            for channel, current in self._mentions_for_locked(identity):
                key = (identity, channel)
                message = get_message(current.message_id)
                if not message or message.get("channel", "general") != channel:
                    del pending[key]
                    continue
                if reserved_id is not None:
                    needs_followup = (reserved_id == current.message_id and current.followup_sent
                                      and current.terminal_accepted is False)
                else:
                    needs_followup = current.needs_followup
                    if needs_followup:
                        pending[key] = replace(current, followup_sent=True, followup_claimed_at=time.time())
                if needs_followup:
                    wake = {"channel": channel, "message_id": current.message_id}
                    break
            self._save_if_changed_locked(pending)
            return wake

    def prepare_manual_retry(self, identity, channel, message_id):
        """Retire an automatic retry unless its wrapper recently claimed it."""
        with self._lock:
            key = (identity, channel)
            current = self._pending.get(key)
            if not current or current.message_id != message_id:
                return True
            claimed_at = current.followup_claimed_at
            if claimed_at is not None and time.time() - claimed_at < WAKE_CLAIM_SECONDS:
                return False
            pending = self._pending.copy()
            del pending[key]
            self._save_locked(pending)
            return True

    def rename_channel(self, old_name: str, new_name: str):
        self.history.maintain(channel=old_name, rename=new_name)
        with self._lock:
            pending = {
                (identity, new_name if channel == old_name else channel): mention
                for (identity, channel), mention in self._pending.items()
            }
            self._save_if_changed_locked(pending)

    def delete_channel(self, name: str):
        self.history.maintain(channel=name)
        with self._lock:
            pending = {key: mention for key, mention in self._pending.items() if key[1] != name}
            self._save_if_changed_locked(pending)

    def prune(self, get_identity_ids):
        retained = get_identity_ids()
        self.history.maintain(retained=retained)
        with self._lock:
            pending = {key: mention for key, mention in self._pending.items() if key[0] in retained}
            self._save_if_changed_locked(pending)
            for key in tuple(self._receipts):
                if key[0] not in retained:
                    del self._receipts[key]
