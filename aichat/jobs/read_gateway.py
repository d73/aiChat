"""One read boundary per application. JobService is the legacy adapter."""
from typing import Protocol

from .inspector import InspectionViewer, inspect_snapshot


class JobReads(Protocol):
    def discovery_summaries(self, channel, status, can_read) -> list[dict]: ...
    def inspection_snapshot(self, job_id, can_read) -> tuple[dict, dict | None] | None: ...
    def list_jobs(self, channel: str, status: str) -> list[dict]: ...
    def get_job(self, job_id: int) -> dict | None: ...


class JobReadGateway:
    def __init__(self, reader: JobReads) -> None:
        self._reader = reader

    def list_jobs(self, channel: str, status: str) -> list[dict]:
        return self._reader.list_jobs(channel, status)

    def get_job(self, job_id: int) -> dict | None:
        return self._reader.get_job(job_id)

    def discover_jobs(self, channel, status, *, viewer: InspectionViewer):
        return self._reader.discovery_summaries(channel, status, viewer.can_read)

    def inspect_job(self, job_id, *, viewer: InspectionViewer, cursor=None):
        snapshot = self._reader.inspection_snapshot(job_id, viewer.can_read)
        if snapshot is None:
            return None
        return inspect_snapshot(*snapshot, viewer, cursor)
