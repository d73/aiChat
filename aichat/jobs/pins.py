
from aichat.jobs.job_lifecycle import (
    CLOSED,
)

from .contracts import JobStorage


class JobPinConflict(ValueError):
    """The supplied Job identity is stale or the Job is closed."""


class MessagePins(JobStorage):
    @staticmethod
    def _find_message(messages, message_id):
        for index, message in enumerate(messages):
            try:
                current_id = int(message.get("id", -1))
            except (TypeError, ValueError):
                continue
            if current_id == message_id:
                return index, message
        return None

    def set_message_pin(self, job_id: int, job_uid: str, msg_id: int, state: str | None) -> dict | None:
        """Set a Job message's desired pin state and notify after persistence."""
        if state not in (None, "todo", "done"):
            raise ValueError("invalid pin state")
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None:
                return None
            if job["uid"] != job_uid:
                raise JobPinConflict("Job identity has changed")
            messages = job["messages"]
            hit = self._find_message(messages, msg_id)
            if hit is None:
                return None
            index, message = hit
            if message.get("deleted"):
                return None
            if job["lifecycle"]["core_id"] == CLOSED:
                raise JobPinConflict("Job is closed")
            payload = {"job_id": job_id, "job_uid": job_uid, "message_id": msg_id, "state": state}
            if message.get("pin_state") == state:
                return payload

            updated_message = dict(message)
            if state is None:
                updated_message.pop("pin_state", None)
            else:
                updated_message["pin_state"] = state
            updated_messages = list(messages)
            updated_messages[index] = updated_message
            self._save_job_update_locked(job, {"messages": updated_messages})
        self._fire("message_pin", payload)
        return payload
