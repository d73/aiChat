"""G1.1 read boundary. Selection is local to each caller, with no live switch."""
from typing import Protocol

from aichat.jobs.job_service import JobRepository, JobService


class JobReads(Protocol):
    def list_jobs(self, channel: str, status: str) -> list[dict]: ...
    def get_job(self, job_id: int) -> dict | None: ...


def legacy(source: JobRepository) -> JobReads:
    """Adapt repository-only transports without installing any effect handlers."""
    return JobService(source, None, None, None)


def gateway(legacy: JobReads, *, override: JobReads | None = None) -> JobReads:
    """JobService already satisfies JobReads. Never retry a failed read."""
    return legacy if override is None else override
