"""Best-effort, typed producers for the room's operational journal."""

import json
import logging
import os
import re
import threading
import time
from pathlib import Path

from dchatroom.common.atomic_io import atomic_write_text
from dchatroom.server.registry import chat_id_format_error

log = logging.getLogger(__name__)
RECONNECT_WINDOW = 9


def record_system_event(messages, key, **fields):
    """Keep a journal failure separate from the committed operation."""
    append = getattr(messages, "append_system_event", None)
    if append is None:
        return False
    try:
        append(key, **fields)
    except Exception:
        log.warning("Could not append system event %s/%s", fields["category"], fields["action"])
        return False
    return True


class BootEvents:
    """Own the current boot checkpoint and group reconnects of previous registrations."""

    def __init__(self, folder, boot_id, record_event, *, clock=time.monotonic):
        self.path = Path(folder) / "server_boot.json"
        self.boot_id = boot_id
        self.record = record_event
        self.clock = clock
        self._ready = False
        self._port = None
        self._lock = threading.RLock()
        self._prior_agents = set()
        self._reconnect_batch = (0, None, 0)

    def _previous(self):
        try:
            previous = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if (not isinstance(previous, dict) or not isinstance(previous.get("boot_id"), str)
                or not re.fullmatch(r"[0-9a-f]{32}", previous["boot_id"])
                or previous.get("state") not in ("ready", "stopped")):
            return {}
        return previous

    def _checkpoint(self, state):
        try:
            atomic_write_text(self.path, json.dumps({
                "boot_id": self.boot_id, "state": state, "pid": os.getpid(), "port": self._port,
            }) + "\n")
        except OSError:
            log.warning("Could not save system event boot checkpoint (%s)", state)

    def restart_requested(self, *, port, previous_pid):
        if previous_pid is None:
            return
        previous = self._previous()
        if previous and previous.get("pid") == previous_pid and previous.get("port") == port:
            self.record(f"boot:{previous['boot_id']}:restart", category="server", action="restart_requested",
                        actor="operator")

    def ready(self, *, port, revision=None):
        with self._lock:
            if self._ready:
                return
            previous = self._previous()
            if previous and previous["boot_id"] != self.boot_id and previous["state"] == "ready":
                key = f"boot:{previous['boot_id']}:unexpected"
                self.record(key, category="server", action="unexpected_exit")
            self._ready = True
            self._port = port
            self._checkpoint("ready")
            self.record(f"boot:{self.boot_id}:ready", category="server", action="ready", revision=revision)

    def stopped(self):
        with self._lock:
            if not self._ready:
                return
            self.flush_reconnects(force=True)
            self._checkpoint("stopped")
            self.record(f"boot:{self.boot_id}:stopped", category="server", action="stopped")
            self._ready = False

    def set_prior_agents(self, identities):
        with self._lock:
            self._prior_agents = set(identities)

    def agent(self, action, identity, *, chat_id=None):
        if action == "registered":
            # A configured default name can predate the current chat ID rules.
            agent = chat_id if chat_id_format_error(chat_id) is None else None
            self.record(f"agent:{identity}:registered", category="agents", action="registered",
                        actor="agent", agent=agent)
        elif action == "reconnected":
            with self._lock:
                if identity not in self._prior_agents:
                    return
                self._prior_agents.remove(identity)
                sequence, deadline, count = self._reconnect_batch
                if deadline is None:
                    deadline = self.clock() + RECONNECT_WINDOW
                self._reconnect_batch = sequence, deadline, count + 1

    def flush_reconnects(self, *, force=False):
        with self._lock:
            sequence, deadline, count = self._reconnect_batch
            if not count or not self._ready or (not force and self.clock() < deadline):
                return
            self._reconnect_batch = sequence + 1, None, 0
            self.record(f"boot:{self.boot_id}:reconnected:{sequence}", category="agents", action="reconnected",
                        actor="agent", count=count)
