"""Display roles chosen for each chat name, persisted before they are published."""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from aichat.common.atomic_io import atomic_write_text
from aichat.common.role_labels import normalize_role, validate_role_label

log = logging.getLogger(__name__)


class AgentRoles:
    """Role labels by chat name, saved to roles.json.

    Every change is written before it becomes visible, so a failed save leaves
    both the file and the in-memory roles unchanged.
    """

    def __init__(self):
        self._roles: dict[str, str] = {}
        self._lock = threading.Lock()
        self._path: Path | None = None

    @property
    def path(self) -> Path | None:
        return self._path

    def load(self, path: Path) -> None:
        """Load the saved roles before MCP starts; an unreadable file stops startup."""
        self._path = path
        try:
            roles = json.loads(path.read_text("utf-8"))
            if not isinstance(roles, dict) or not all(isinstance(role, str) for role in roles.values()):
                raise ValueError("Expected a mapping of chat IDs to role strings")
        except FileNotFoundError:
            roles = {}
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Could not load roles from {path}. Startup stopped.") from exc
        self._roles = roles

    def get(self, name: str) -> str:
        """The agent's current role, or an empty string."""
        return self._roles.get(name, "")

    def snapshot(self) -> dict[str, str]:
        return dict(self._roles)

    def set(self, name: str, role: str, *, registration=None, worker_grant_operator=None) -> None:
        """Set or clear a role, keeping the registry's grants in step when *registration* is given."""
        if role != "":
            role = validate_role_label(role)
        with self._lock:
            previous = self._roles
            roles = dict(previous)
            if role:
                roles[name] = role
            else:
                roles.pop(name, None)
            self._write(roles)
            if registration is not None:
                registry, identity_id = registration
                try:
                    registry.update_registration_grants(
                        name, identity_id, role=normalize_role(role),
                        worker_grant_operator=worker_grant_operator,
                    )
                except (OSError, ValueError):
                    try:
                        self._write(previous)
                    except OSError:
                        log.exception("Could not restore the saved role for %s", name)
                    raise
            self._roles = roles

    def rename(self, old_name: str, new_name: str) -> None:
        with self._lock:
            if old_name not in self._roles:
                return
            roles = dict(self._roles)
            roles[new_name] = roles.pop(old_name)
            try:
                self._commit(roles)
            except OSError:
                log.exception("Failed to persist role migration from %s to %s", old_name, new_name)

    def prune(self, known_names: set[str], candidates: set[str] | None = None) -> int:
        """Remove roles for *candidates* (default: every name) that are no longer known."""
        with self._lock:
            stale = (self._roles.keys() if candidates is None else candidates) - known_names
            roles = {name: role for name, role in self._roles.items() if name not in stale}
            removed = len(self._roles) - len(roles)
            if removed:
                self._commit(roles)
            return removed

    def _commit(self, roles: dict[str, str]) -> None:
        """Persist, then publish. The caller holds the lock."""
        self._write(roles)
        self._roles = roles

    def _write(self, roles: dict[str, str]) -> None:
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self._path, json.dumps(roles))
