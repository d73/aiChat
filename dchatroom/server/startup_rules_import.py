"""Apply a rules text snapshot before the room starts serving."""

import os
from pathlib import Path
import stat
import uuid

from dchatroom.server.rules_text import RuleTextError, StaleRulePreview
from dchatroom.server.system_event_producers import record_system_event


MAX_RULE_BYTES = 256 * 1024


def _read_rules_file(path: Path) -> str:
    if not path.is_absolute():
        raise RuntimeError("--rules-file requires an absolute path.")
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise RuntimeError("The startup rules path must be a regular file.")
        # Recheck the opened file in case it was replaced after the path check.
        # Nonblocking open prevents a replaced FIFO from hanging startup on POSIX.
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise RuntimeError("The startup rules path must be a regular file.")
            payload = source.read(MAX_RULE_BYTES + 1)
    except OSError:
        raise RuntimeError("The startup rules file is missing or could not be read.") from None
    if len(payload) > MAX_RULE_BYTES:
        raise RuntimeError("The startup rules file exceeds 256 KiB.")
    try:
        return payload.decode("utf-8")
    except UnicodeError:
        raise RuntimeError("The startup rules file is not valid UTF-8.") from None


def apply_rules_file(path: Path, rule_store, message_store) -> None:
    text = _read_rules_file(path)
    try:
        preview = rule_store.preview_text(text)
        result = rule_store.apply_text(text, preview["epoch"], "TermGrid startup")
    except RuleTextError:
        raise RuntimeError("Startup rules text or the existing rules list is invalid.") from None
    except StaleRulePreview:
        raise RuntimeError("Active rules changed during startup import. Retry startup.") from None
    except OSError:
        raise RuntimeError("Startup rules could not be saved.") from None

    # The epoch check makes the preview counts match the accepted replacement.
    summary = preview["summary"]
    if not record_system_event(
        message_store, f"startup-rules:{uuid.uuid4()}", category="rules",
        action="startup_imported", actor="operator",
        rules_import=dict(epoch=result["epoch"], added=summary["added"],
                          removed=summary["archived"], changed=summary["changed"]),
    ):
        raise RuntimeError("Rules were accepted, but the room system event could not be saved.")
