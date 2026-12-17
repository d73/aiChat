"""Public Job store. All operations share a single repository and lock."""

import time as time

from aichat.common.atomic_io import atomic_write_text, quota_wake_lock

from .assignment import (
    MAX_ASSIGNMENT_SUMMARY_LENGTH, MAX_JOB_BODY_LENGTH, AssignmentConflict, Assignments,
    authorize_assigning_leader,
)
from .guard import GuardHistory, JobGuardContext
from .pins import JobPinConflict, MessagePins
from .repository import DecisionReconciliationPending, InvalidJobReply, JobRepository, UnavailableJobReply
from .waiting import MAX_WAIT_CHAIN, WaitPermissionError, Waiting, normalize_waiting_on, parse_wait_target

__all__ = [
    "InvalidJobReply", "UnavailableJobReply",
    "AssignmentConflict", "DecisionReconciliationPending", "JobGuardContext", "JobPinConflict",
    "JobStore", "MAX_ASSIGNMENT_SUMMARY_LENGTH", "MAX_JOB_BODY_LENGTH", "MAX_WAIT_CHAIN",
    "WaitPermissionError", "authorize_assigning_leader", "normalize_waiting_on", "parse_wait_target",
]


class JobStore(Assignments, Waiting, MessagePins, GuardHistory, JobRepository):
    """Keep the public API and the existing atomic-write failure boundary."""

    @staticmethod
    def _write_text(path, text):
        # Serialize the durable Job commit with the wrapper's final check and enqueue.
        # The wrapper reads disk only and never takes the in-process Job mutex.
        if path.name == "jobs.json":
            with quota_wake_lock(path.parent, blocking=True):
                atomic_write_text(path, text)
        else:
            atomic_write_text(path, text)
