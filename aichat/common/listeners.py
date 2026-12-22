"""Change notification shared by the persistent stores."""

import logging
from copy import deepcopy

log = logging.getLogger(__name__)


class Listeners:
    """Callbacks run after a change has been committed.

    A failing listener is logged and never prevents the others, or the change
    that triggered them, from completing.
    """

    def __init__(self, description: str):
        self._description = description
        self._callbacks: list = []

    def add(self, callback) -> None:
        self._callbacks.append(callback)

    def notify(self, *args, isolated: bool = False) -> None:
        """Call every listener; with *isolated*, each receives its own deep copy of the arguments."""
        for callback in list(self._callbacks):
            try:
                callback(*(deepcopy(args) if isolated else args))
            except Exception:
                log.exception("%s listener failed", self._description)
