"""Job-local outbox. Changes are copy-on-write so repository rollback is sufficient."""
import time
import uuid

from .assignment import Assignments

FIELD = "_delivery_events"


def _transition(row, state, now):
    return dict(row, state=state, time=now,
                history=[*row.get("history", ()), dict(label=state, time=now)])


def _new(kind, key, now):
    return _transition(dict(id=uuid.uuid4().hex, kind=kind, key=key), "pending", now)


def stage_review(job, cycle_key, now):
    rows = job.get(FIELD, [])
    if any(r["kind"] == "review" and r["key"] == cycle_key for r in rows):
        return {}
    return {FIELD: [*rows, _new("review", cycle_key, now)]}


def _bindings(job):
    if Assignments._assignment_is_pending(job):
        yield "assignment", job["assignment"]["assignment_id"]
    if offer := job.get("_quota_offer"):
        yield "quota", offer["assignment_id"]
    watchdog = job.get("_watchdog") or {}
    for slot in ("pending", "wake"):
        if alert := watchdog.get(slot):
            yield "reminder", alert["uid"]


def _review_current(job, key):
    flow = job.get("workflow")
    return not flow or (flow.get("state") == "awaiting_review" and str(flow.get("cycle")) == key)


def journal_changes(job, changes):
    """Stage new obligations and invalidate obsolete ones in the same Job write."""
    if not changes.keys() & {"assignment", "_quota_offer", "_watchdog", "lifecycle", "assignee", "quota_pause_card", "workflow"}:
        return changes
    current = job | changes
    rows = list(current.get(FIELD, ()))
    bindings = set(_bindings(current))
    now = time.time()
    for i, row in enumerate(rows):
        if row["kind"] == "review" and _review_current(current, row["key"]):
            continue
        if (row["kind"], row["key"]) in bindings:
            bindings.remove((row["kind"], row["key"]))
        elif row["state"] == "pending":
            rows[i] = _transition(row, "cancelled", now)
    for kind, key in sorted(bindings):
        rows.append(_new(kind, key, now))
    card = current.get("quota_pause_card")
    if card and card != job.get("quota_pause_card") and not current.get("_quota_offer"):
        # The card itself is the durable publication, separate from any recipient wake.
        record = _transition(_new("quota", card["episode"], now), "sent", now)
        record["history"] = [dict(label="Quota handoff recorded" if card.get("state") == "transferred"
                                  else "Quota pause recorded", time=now)]
        rows.append(record)
    return changes | {FIELD: rows} if rows else changes


def acknowledge(job, key):
    # A worker reminder without a registered recipient is only a local Job message.
    if not any(r["kind"] == "reminder" and r["key"] == key for r in job.get(FIELD, ())):
        now = time.time()
        return {FIELD: [*job.get(FIELD, ()), _transition(_new("reminder", key, now), "sent", now)]}
    return {FIELD: [_transition(r, "sent", time.time()) if r["kind"] == "reminder"
                    and r["key"] == key and r["state"] == "pending" else r
                    for r in job.get(FIELD, ())]}


class Deliveries:
    def deliver_review(self, job_id, cycle_key, send):
        return self._deliver(job_id, "review", cycle_key, send)

    def deliver_invitation(self, entry, send):
        kind = "quota" if "quota_assignment_id" in entry else "assignment"
        return self._deliver(entry["job_id"], kind, entry["uid"], send, entry)

    def _deliver(self, job_id, kind, key, send, entry=None):
        with self._lock:
            job = next((j for j in self._jobs if j["id"] == job_id), None)
            if job is None:
                return False
            if kind == "review" and not _review_current(job, key):
                return False
            if entry is not None:
                if (kind, key) not in _bindings(job) or entry["job_version"] != job["lifecycle"]["version"]:
                    return False
                # Upgrade legacy invitations on first dispatch.
                if not any(r["kind"] == kind and r["key"] == key for r in job.get(FIELD, ())):
                    self._save_job_update_locked(job, {FIELD: [*job.get(FIELD, ()), _new(kind, key, time.time())]})
            rows = job.get(FIELD, ())
            row = next((r for r in rows if r["kind"] == kind and r["key"] == key), None)
            if not row or row["state"] != "pending":
                return False

            def mark(state):
                nonlocal row
                row = _transition(row, state, time.time())
                self._save_job_update_locked(job, {FIELD: [row if r["id"] == row["id"] else r
                                                           for r in job[FIELD]]})

            # Invitations have durable spool receipts. Arbitrary callbacks do not.
            if entry is None:
                mark("uncertain")
            if send() is False:
                return False
            mark("sent")
            return True

    def delivery_events(self, *, can_read, kind="", state="", cursor=None, event_id=None):
        events = []
        with self._lock:
            for job in self._jobs:
                if not can_read(job):
                    continue
                for row in job.get(FIELD, ()):
                    if (kind and kind != row["kind"]) or (state and state != row["state"]):
                        continue
                    if event_id is not None and row["id"] != event_id:
                        continue
                    event = dict(id=row["id"], kind=row["kind"], state=row["state"], time=row["time"],
                                 job_id=job["id"], title=job["title"], channel=job["channel"],
                                 history=[dict(label=h["label"], time=h["time"]) for h in row["history"]])
                    if event_id is not None:
                        return event
                    events.append(event)
        if event_id is not None:
            return None
        events.sort(key=lambda e: (e["time"], e["id"]), reverse=True)
        start = 0
        if cursor is not None:
            start = next((i+1 for i, e in enumerate(events) if e["id"] == cursor), 0)
            if not start:
                raise ValueError("Invalid event cursor")
        page = events[start:start+25]
        return dict(events=page, next_cursor=page[-1]["id"] if start+25 < len(events) else None)
