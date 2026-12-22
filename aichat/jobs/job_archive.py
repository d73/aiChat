"""Job archive selection and streaming JSON format. The repository owns the commit."""

from dataclasses import dataclass
import json

from aichat.common.rotation import DAY
from aichat.jobs.job_lifecycle import CLOSED


@dataclass(frozen=True)
class ArchivePlan:
    archived: list[dict]
    live: list[dict]
    ids: set[int]
    dates: list[float]


def plan_archive(jobs, pending, limits, now, size) -> ArchivePlan | None:
    """Keep pending decision closures live even under size pressure."""
    cutoff = now - limits.max_days * DAY
    eligible = sorted(
        (job for job in jobs if job["lifecycle"]["core_id"] == CLOSED
         and job["id"] not in pending),
        key=lambda job: (_last_update(job) or 0, job["id"]),
    )
    archived = [job for job in eligible
                if (updated := _last_update(job)) is not None and updated < cutoff]
    ids = {job["id"] for job in archived}
    if size >= limits.max_bytes:
        # Each indented array entry contributes its bytes and a comma/newline.
        sizes = {job["id"]: len(_archive_job_entry(job).encode("utf-8")) + 2
                 for job in jobs if job["id"] not in ids}
        live_bytes = sum(sizes.values()) + 2 if sizes else 3
        for job in eligible:
            if live_bytes < limits.max_bytes and archived:
                break
            if job["id"] in sizes:
                live_bytes -= sizes[job["id"]]
                archived.append(job)
                ids.add(job["id"])
    if not archived:
        return None
    live = [job for job in jobs if job["id"] not in ids]
    dates = [updated for job in archived if (updated := _last_update(job)) is not None]
    return ArchivePlan(archived, live, ids, dates)


def _last_update(job):
    for field in ("updated_at", "created_at"):
        value = job.get(field)
        if type(value) in (int, float) and 0 < value < 253402300800:
            return value
    return None


def _archive_job_entry(job):
    record = {key: value for key, value in job.items() if key != "status"}
    return "\n".join("  " + line for line in json.dumps(record, indent=2, ensure_ascii=False).split("\n"))


def job_lines(jobs):
    if not jobs:
        yield "[]\n"
        return
    yield "[\n"
    yield _archive_job_entry(jobs[0])
    for job in jobs[1:]:
        yield ",\n"
        yield _archive_job_entry(job)
    yield "\n]\n"
