"""Per-room agent hat storage. Publish changes only after a successful write."""

import json
import re as _re
from threading import Lock

from aichat.common.atomic_io import atomic_write_text
from aichat.server.state_files import read_object


class AgentHats:
    def __init__(self, path):
        self._path = path
        self._values = {}
        self._lock = Lock()

    def snapshot(self):
        with self._lock:
            return self._values.copy()

    def load(self):
        with self._lock:
            self._values = read_object(self._path())

    def _commit(self, values):
        path = self._path()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(values))
        self._values = values

    @staticmethod
    def _sanitize_svg(svg: str) -> str:
        """Strip dangerous content from SVG string."""
        svg = _re.sub(r'<script[^>]*>.*?</script>', '', svg, flags=_re.DOTALL | _re.IGNORECASE)
        svg = _re.sub(r'\bon\w+\s*=', '', svg, flags=_re.IGNORECASE)
        svg = _re.sub(r'javascript\s*:', '', svg, flags=_re.IGNORECASE)
        return svg

    def set(self, agent: str, svg: str) -> str | None:
        svg = svg.strip()
        if not svg.lower().startswith("<svg"):
            return "Hat must be an SVG element (starts with <svg)."
        if len(svg) > 5120:
            return "Hat SVG too large (max 5KB)."
        with self._lock:
            self._commit({**self._values, agent.lower(): self._sanitize_svg(svg)})
        return None

    def clear(self, agent: str) -> bool:
        key = agent.lower()
        with self._lock:
            if key not in self._values:
                return False
            updated = self._values.copy()
            del updated[key]
            self._commit(updated)
            return True
