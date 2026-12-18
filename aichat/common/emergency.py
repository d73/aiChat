"""Room stop protocol v1, shared by aiChat and TermGrid under the local Windows account."""
import os
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path

NOTICE = "Stop all work immediately - Derek"


class Brake:
    """A stop survives either application restarting. A stale Resume cannot clear a newer stop."""

    def __init__(self, port, root=None):
        port = int(port)
        if not 0 < port <= 65535:
            raise ValueError("Invalid room port")
        base = Path(root or os.getenv("LOCALAPPDATA") or Path.home() / ".local" / "state")
        self.path = base / "aiChat" / "emergency" / f"room-{port}.sqlite3"
        self.observed = None

    def snapshot(self):
        if not self.path.exists():
            return None, False
        with closing(sqlite3.connect(self.path, timeout=1)) as db:
            row = db.execute("SELECT token, stopped FROM brake WHERE id=1").fetchone()
            return row or (None, False)

    def read(self):
        token, stopped = self.snapshot()
        return token if stopped else None

    def trip(self):
        """A fast stop/resume between polls still interrupts the old provider."""
        try:
            token, stopped = self.snapshot()
        except (OSError, sqlite3.Error):
            return False
        changed = self.observed is not None and token and self.observed != token
        self.observed = token or ""
        return bool(stopped or changed)

    def held(self):
        try:
            return bool(self.read())
        except (OSError, sqlite3.Error):
            return True

    def update(self, action, token=None):
        if action not in ("stop", "resume"):
            raise ValueError("Invalid action")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS brake (id INTEGER PRIMARY KEY, token TEXT, stopped INTEGER)")
            if action == "stop":
                db.execute("INSERT OR REPLACE INTO brake VALUES (1, ?, 1)", (secrets.token_hex(16),))
            elif isinstance(token, str) and token:
                db.execute("UPDATE brake SET stopped=0 WHERE id=1 AND token=?", (token,))
            else:
                raise ValueError("Missing stop identifier")
        return self.read()
