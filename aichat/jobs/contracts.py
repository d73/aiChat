"""Storage operations shared by Job features. Locked methods never reacquire the Job lock."""

from _thread import LockType
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Protocol


class WaitPermissionError(ValueError):
    """The caller cannot change the current or requested wait target."""


class QuotaState(Protocol):
    @property
    def lock(self) -> AbstractContextManager: ...

    def pause(self, identity: str, *, reconciled: bool = False) -> dict | None: ...


class JobStorage(ABC):
    """One store owns all records. Callbacks run after its lock is released."""

    _lock: LockType
    _jobs: list[dict]
    _next_id: int
    _warned_guard_history: set[int]
    _boot_id: str
    _wait_identity: Callable[[str], str | None] | None
    _known_handoff_identity: Callable[[str], bool]
    _record_event: Callable[..., None]
    _quota_fallback_views: dict[str, dict]

    @abstractmethod
    def get(self, job_id: int, *, can_read=None) -> dict | None: ...

    @abstractmethod
    def _snapshot(self, job: dict, can_read=None, *, now=None) -> dict: ...

    @abstractmethod
    def _fire(self, action: str, job: dict) -> None: ...

    @abstractmethod
    def _new_job_locked(self, title, job_type, channel, created_by, lifecycle, *, uid=None, body=None,
                        assignee=None, anchor_msg_id=None, created_at=None, updated_at=None) -> dict: ...

    @abstractmethod
    def _save_new_job_locked(self, job: dict) -> None: ...

    @abstractmethod
    def _save_job_update_locked(self, job: dict, changes: dict, related=()) -> None: ...

    @abstractmethod
    def _save_job_updates_locked(self, updates) -> None: ...

    @abstractmethod
    def _validate_decision_cards_locked(self, job: dict, links) -> list[dict]: ...

    @abstractmethod
    def _commit_lifecycle_locked(self, job, updated, event, actor, actor_kind,
                                 operation_id, reason, approved_reopen=False, *, reopen_requests=None,
                                 changes=None, actor_name=None, wait_events=None) -> dict: ...
