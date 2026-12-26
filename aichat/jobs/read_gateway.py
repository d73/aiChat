"""One read boundary per application. JobService is the legacy adapter."""
from typing import Protocol


class JobReads(Protocol):
    def list_jobs(self, channel: str, status: str) -> list[dict]: ...
    def get_job(self, job_id: int) -> dict | None: ...


class JobReadGateway:
    def __init__(self, reader: JobReads) -> None:
        self._reader = reader

    def list_jobs(self, channel: str, status: str) -> list[dict]:
        return self._reader.list_jobs(channel, status)

    def get_job(self, job_id: int) -> dict | None:
        return self._reader.get_job(job_id)
