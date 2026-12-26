import re
import time
import uuid
from contextlib import nullcontext

from aichat.common.channel_names import SYSTEM_READ_ONLY, is_system_channel
from aichat.common.role_labels import WORKER_SUBTYPES
from aichat.jobs.job_lifecycle import (
    ACTIVE,
    CLOSED,
    TODO,
    new_lifecycle,
    next_lifecycle,
)

from .workflow import new_workflow
from .contracts import JobStorage, QuotaState, WaitPermissionError

MAX_JOB_BODY_LENGTH = 1000
MAX_ASSIGNMENT_SUMMARY_LENGTH = 200


class AssignmentConflict(ValueError):
    """The Job no longer allows the requested assignment decision."""


def authorize_assigner(job, actor, is_peer):
    """Require the active peer registration that assigned this Job."""
    assignment = job.get("assignment")
    if not assignment:
        raise AssignmentConflict("Job was not assigned through job_assign; ask Derek to use the web UI.")
    assigner = assignment["assigned_by"]
    if actor["identity_id"] != assignment["assigned_by_identity_id"]:
        raise AssignmentConflict(f"Only the peer who assigned this Job can do that; ask {assigner} or Derek.")
    if not is_peer:
        raise AssignmentConflict("An active peer registration is required; ask Derek.")


class Assignments(JobStorage):
    _quota_state: QuotaState | None

    def _checked_handoff_policy_locked(self, policy, assignment_id, version):
        if not isinstance(policy, dict) or policy.keys() != {
            "worker_subtype", "review_revision", "lead", "security", "qa", "excluded",
        }:
            raise ValueError("Handoff policy must specify subtype, revision, all reviewer slots and exclusions.")
        if policy["worker_subtype"] not in WORKER_SUBTYPES:
            raise ValueError("Handoff policy requires a recognized worker subtype.")
        revision = policy["review_revision"]
        if revision is not None and (not isinstance(revision, str) or not re.fullmatch("[0-9a-f]{40}", revision)):
            raise ValueError("Review revision must be a full commit SHA or null.")
        excluded = policy["excluded"]
        if not isinstance(excluded, list) or any(not isinstance(value, str) for value in excluded):
            raise ValueError("Handoff exclusions must be registration identities.")
        identities = [policy[key] for key in ("lead", "security", "qa") if policy[key] is not None]
        if any(not isinstance(value, str) or not self._known_handoff_identity(value)
               for value in [*identities, *excluded]):
            raise ValueError("Handoff policy requires verified registration identities.")
        if len(identities) != len(set(identities)):
            raise ValueError("Handoff policy reviewer slots must be independent.")
        return {**policy, "excluded": sorted(set(excluded)), "assignment_id": assignment_id, "version": version}

    def update_handoff_policy(self, job_id, job_uid, expected_version, policy, *, expected_assignment_id, actor=None,
                              is_operator=False, is_peer=lambda _actor: False):
        with self._lock, self._quota_lock():
            job = next((item for item in self._jobs if item["id"] == job_id and item["uid"] == job_uid), None)
            if job is None:
                return None
            assignment = job.get("assignment") or {}
            assigner = assignment.get("assigned_by_identity_id")
            delegated = actor is not None and self.quota_lifecycle_delegate(job, actor)
            if not is_operator and not (actor and (
                delegated or (actor["identity_id"] == assigner and is_peer(actor)
                              and not self._quota_assigner_paused(job, actor["identity_id"]))
            )):
                raise WaitPermissionError("Only the verified operator, assigner or lifecycle delegate can edit handoff policy.")
            if job["lifecycle"]["core_id"] == CLOSED:
                raise AssignmentConflict("A closed Job cannot change its handoff policy.")
            current_version = (job.get("handoff_policy") or {}).get("version", 0)
            if (type(expected_version) is not int or expected_version != current_version
                    or expected_assignment_id != assignment.get("assignment_id")):
                raise AssignmentConflict("Handoff policy revision changed; reload the Job.")
            updated = self._checked_handoff_policy_locked(
                policy, assignment.get("assignment_id"), current_version + 1,
            )
            self._save_job_update_locked(job, {"handoff_policy": updated, "_quota_offer": None})
            result = self._snapshot(job)
        self._fire("update", result)
        return result

    def assign(self, job_id: int | None, *, channel: str, assigned_by: str, assigned_by_identity_id: str,
               assignee_identity_id: str, assignee_name: str, instructions: str,
               title: str | None = None, spec: str | None = None,
               decision_cards: list[dict] | None = None, handoff_policy: dict | None = None,
               authorize_policy=lambda: False, quota_episode=None, expected_version=None,
               workflow="standard", reviewer=None, workflow_scope=None, workflow_policy_version=1) -> dict | None:
        """Create or reassign a creator-owned To Do Job with one bound invitation."""
        if is_system_channel(channel):
            raise ValueError(SYSTEM_READ_ONLY)
        if not all(isinstance(value, str) and value.strip() for value in
                   (channel, assigned_by, assigned_by_identity_id, assignee_identity_id, assignee_name, instructions)):
            raise ValueError("Job assignment fields must be nonempty text")
        instructions = instructions.strip()
        if spec is None and len(instructions) > MAX_JOB_BODY_LENGTH:
            raise ValueError(f"Job instructions are limited to {MAX_JOB_BODY_LENGTH} characters")
        if spec is not None:
            if not isinstance(spec, str) or not spec.strip():
                raise ValueError("Job spec must be nonblank text")
            if len(instructions) > MAX_ASSIGNMENT_SUMMARY_LENGTH:
                raise ValueError(f"Job assignment summary is limited to {MAX_ASSIGNMENT_SUMMARY_LENGTH} characters")
        if job_id is None and (not isinstance(title, str) or not title.strip()):
            raise ValueError("A title is required to create an assigned Job")
        if job_id is not None and (type(job_id) is not int or job_id < 1 or title is not None):
            raise ValueError("Specify either a Job ID or a title")
        if job_id is not None and decision_cards is not None:
            raise ValueError("Use job_set_decision_cards to edit an existing To Do Job's links")

        assignment = {"assignment_id": str(uuid.uuid4()), "assignee_identity_id": assignee_identity_id,
                      "assignee_name": assignee_name, "state": "pending", "instructions": instructions,
                      "assigned_by": assigned_by, "assigned_by_identity_id": assigned_by_identity_id,
                      "dispatch_id": None}
        with self._lock, self._quota_lock():
            if self._quota_registration_paused(assignee_identity_id):
                raise AssignmentConflict("A quota-paused agent cannot receive a new assignment.")
            if quota_episode is not None and job_id is None:
                raise WaitPermissionError("Quota delegation applies only to an existing Job.")
            if handoff_policy is not None and not authorize_policy() and quota_episode is None:
                raise WaitPermissionError("Only a verified assigner can set handoff policy on an assignment.")
            if job_id is None:
                job = self._new_job_locked(title, "job", channel, assigned_by, new_lifecycle())
                job["workflow"] = new_workflow(assignee_name, workflow, reviewer, workflow_scope, workflow_policy_version)
                if decision_cards is not None:
                    job["decision_cards"] = self._validate_decision_cards_locked(job, decision_cards)
            else:
                if workflow != "standard" or reviewer or workflow_scope:
                    raise ValueError("Existing Jobs keep their workflow")
                job = self._assignment_job_locked(job_id, channel)
                if job is None:
                    return None
                current = job.get("assignment")
                if quota_episode is not None:
                    self._checked_quota_delegate(
                        job, {"identity_id": assigned_by_identity_id}, quota_episode, expected_version,
                    )
                    if not current:
                        raise AssignmentConflict("The Job has no native assignment.")
                    assignment.update(
                        assigned_by=current["assigned_by"], assigned_by_identity_id=current["assigned_by_identity_id"],
                        quota_reassigned_by=assigned_by_identity_id, quota_reassignment_reason="Assigner quota pause",
                    )
                elif not current or current["assigned_by_identity_id"] != assigned_by_identity_id:
                    raise AssignmentConflict("Only the verified Job creator can reassign it")
                elif self._quota_assigner_paused(job, assigned_by_identity_id):
                    raise WaitPermissionError("The assigner is quota-paused.")
                if job["lifecycle"]["core_id"] != TODO or current["state"] not in ("pending", "declined"):
                    raise AssignmentConflict("Only pending or declined To Do assignments can be reassigned")
                spec_id = current.get("spec_message_id")
                current_spec = job["messages"][spec_id]["text"] if spec_id is not None else None
                if (self._assignment_is_pending(job) and current["assignee_identity_id"] == assignee_identity_id
                        and current["instructions"] == instructions and current_spec == spec
                        and handoff_policy is None):
                    return self._snapshot(job)

            policy = None
            if handoff_policy is not None:
                version = (job.get("handoff_policy") or {}).get("version", 0) + 1
                policy = self._checked_handoff_policy_locked(handoff_policy, assignment["assignment_id"], version)
            new_messages = self._save_assignment_invitation_locked(
                job, assignment, spec, creating=job_id is None, handoff_policy=policy,
            )
            result = self._snapshot(job)
        self._fire("create" if job_id is None else "update", result)
        for message in new_messages:
            self._fire("message", {"job_id": result["id"], "message": dict(message, job_id=result["id"])})
        return result

    def _save_assignment_invitation_locked(self, job: dict, assignment: dict, spec: str | None,
                                           *, creating: bool, handoff_policy=None) -> list[dict]:
        """Save an invitation and its optional spec in the same write as the assignment."""
        assignment_id = assignment["assignment_id"]
        messages = []
        next_message_id = len(job["messages"])
        invitation_text = (
            f"You have been assigned this Job. Accept or decline assignment {assignment_id} for Job #{job['id']}."
        )
        if spec is not None:
            spec_message = self._new_message(next_message_id, assignment["assigned_by"], spec)
            spec_message["sender_identity"] = assignment["assigned_by_identity_id"]
            messages.append(spec_message)
            assignment["spec_message_id"] = next_message_id
            next_message_id += 1
            invitation_text += f"\n\nSummary: {self._assignment_work_text(assignment)}"

        invitation = self._assignment_message(next_message_id, assignment, assignment_id, invitation_text)
        messages.append(invitation)
        changes = {
            "assignment": assignment,
            "assignee": assignment["assignee_name"],
            "updated_at": invitation["timestamp"],
            "messages": [*job["messages"], *messages],
        }
        if handoff_policy is not None or "handoff_policy" in job:
            changes["handoff_policy"] = handoff_policy
        if creating:
            job.update(changes)
            self._save_new_job_locked(job)
        else:
            self._save_job_update_locked(job, changes)
        return messages

    def accept(self, job_id: int, assignment_id: str, *, assignee_identity_id: str, channel: str) -> dict | None:
        """Start the Job and append its work exactly once in the same write."""
        return self._decide_assignment(job_id, assignment_id, assignee_identity_id, channel, "accepted")

    def decline(self, job_id: int, assignment_id: str, *, assignee_identity_id: str, channel: str,
                reason: str | None = None) -> dict | None:
        """Keep the Job in To Do and close the current invitation."""
        if reason is not None and (not isinstance(reason, str) or len(reason.strip()) > MAX_JOB_BODY_LENGTH):
            raise ValueError(f"Job decline reason must be at most {MAX_JOB_BODY_LENGTH} characters")
        return self._decide_assignment(job_id, assignment_id, assignee_identity_id, channel, "declined",
                                       (reason or "").strip() or None)

    def pending_assignment_deliveries(self) -> list[dict]:
        """Return the current invitations to wake on startup or reconnect."""
        with self._lock:
            return [
                {"job_id": job["id"], "channel": job["channel"],
                 "recipient_identity": job["assignment"]["assignee_identity_id"],
                 "uid": job["assignment"]["assignment_id"], "job_version": job["lifecycle"]["version"]}
                for job in self._jobs if self._assignment_is_pending(job)
            ] + [
                {"job_id": job["id"], "channel": job["channel"],
                 "recipient_identity": offer["assignee_identity_id"], "uid": offer["assignment_id"],
                 "quota_assignment_id": offer["assignment_id"], "job_version": offer["job_version"]}
                for job in self._jobs if (offer := job.get("_quota_offer"))
            ]

    def configure_quota_handoffs(self, state: QuotaState, *, grace, select, accept_recipient, clock,
                                 reservation_valid=lambda _job, _offer, _excluded: True, fallback=lambda _job: None):
        self._quota_state = state
        self._quota_grace = grace
        self._quota_select = select
        self._quota_accept_recipient = accept_recipient
        self._quota_reservation_valid = reservation_valid
        self._quota_clock = clock
        self._quota_fallback = fallback

    def _quota_lock(self):
        return self._quota_state.lock if self._quota_state is not None else nullcontext()

    def _quota_registration_paused(self, identity):
        return bool(identity and self._quota_state is not None and self._quota_state.pause(identity))

    def _quota_assigner_paused(self, job, identity):
        assignment = job.get("assignment") or {}
        return (identity == assignment.get("assigned_by_identity_id")
                and self._quota_registration_paused(identity) and self._quota_fallback(job) is not None)

    def quota_lifecycle_delegate(self, job, actor, episode=None):
        fallback = self._quota_fallback(job)
        return bool(fallback and fallback["identity_id"] == actor["identity_id"]
                    and (episode is None or episode == fallback["episode"]))

    def _checked_quota_delegate(self, job, actor, episode, expected_version):
        if (actor is None or not isinstance(episode, str) or type(expected_version) is not int
                or expected_version != job["lifecycle"]["version"]
                or not self.quota_lifecycle_delegate(job, actor, episode)):
            raise WaitPermissionError("Quota lifecycle delegation is no longer current.")

    def _quota_owner_pause_locked(self, job, *, reconciled=False):
        assignment = job.get("assignment") or {}
        if (job["lifecycle"]["core_id"] != ACTIVE or assignment.get("state") != "accepted"
                or job["assignee"] != assignment.get("assignee_name")):
            return None
        if self._quota_state is None:
            return None
        return self._quota_state.pause(assignment["assignee_identity_id"], reconciled=reconciled)

    def _quota_offer_current_locked(self, job, offer, pause):
        assignment = job.get("assignment") or {}
        policy = job.get("handoff_policy") or {}
        return (pause is not None and pause["episode"] == offer["episode"]
                and assignment.get("assignment_id") == offer["original_assignment_id"]
                and job["lifecycle"]["version"] == offer["job_version"]
                and policy.get("version") == offer["policy_version"]
                and (not offer["automatic"] or self._quota_grace() > 0))

    def _update_quota_pause_locked(self, job, now, *, action=None, actor=None):
        pause = self._quota_owner_pause_locked(job)
        offer = job.get("_quota_offer")
        existing = job.get("quota_pause_card")
        if pause is None:
            if offer or (existing and existing["state"] != "transferred"):
                self._save_job_update_locked(job, {"_quota_offer": None, "quota_pause_card": None})
                return self._snapshot(job), None
            return None, None
        assignment = job["assignment"]
        grace = self._quota_grace()
        deadline = pause["paused_at"] + grace * 60 if grace else None
        policy = job.get("handoff_policy") or {}
        complete_policy = policy.get("assignment_id") == assignment["assignment_id"]
        card = {
            **pause, "deadline": deadline, "state": "waiting",
            "detail": "No handoff policy; manual handoff only" if not complete_policy else None,
        }
        if offer and (not self._quota_offer_current_locked(job, offer, pause)
                      or (offer["automatic"] and (deadline is None or deadline > now))
                      or not self._quota_reservation_valid(job, offer, self._quota_unavailable_locked(job, include_own_offer=False))):
            offer = None
        message = None
        due = deadline is not None and deadline <= now
        confirmed = self._quota_owner_pause_locked(job, reconciled=True) is not None
        prior = job.get("_quota_attempts") or {}
        excluded = set(prior.get("identities", ())) if prior.get("episode") == pause["episode"] else set()
        if offer:
            card["state"] = "offered"
        elif complete_policy and confirmed and (action == "handoff" or due):
            recipient = self._quota_select(job, self._quota_unavailable_locked(job) | excluded)
            if recipient is None:
                card["detail"] = "No eligible worker is available"
            else:
                offer = self._reserve_quota_offer(assignment, job, pause, recipient, action is None, actor)
                card["state"] = "offered"
                message = self._assignment_message(
                    len(job["messages"]), offer, offer["assignment_id"],
                    f"Quota handoff for Job #{job['id']}. Inspect its thread and checkpoint before accepting "
                    f"assignment {offer['assignment_id']}.",
                )
        changes = {"quota_pause_card": card, "_quota_offer": offer}
        if message is not None:
            changes["messages"] = [*job["messages"], message]
        if card == existing and offer == job.get("_quota_offer") and message is None:
            return None, None
        self._save_job_update_locked(job, changes)
        return self._snapshot(job), message

    def _quota_unavailable_locked(self, job, *, include_own_offer=True):
        identities = {job["assignment"]["assignee_identity_id"]}
        for item in self._jobs:
            assignment = item.get("assignment") or {}
            if item["lifecycle"]["core_id"] == ACTIVE or self._assignment_is_pending(item):
                if assignment.get("assignee_identity_id"):
                    identities.add(assignment["assignee_identity_id"])
                for name in (item.get("assignee"), item.get("waiting_on")):
                    identity = self._wait_identity(name) if name and self._wait_identity else None
                    if identity is not None:
                        identities.add(identity)
            if (include_own_offer or item is not job) and (offer := item.get("_quota_offer")):
                identities.add(offer["assignee_identity_id"])
        return identities

    @staticmethod
    def _reserve_quota_offer(assignment, job, pause, recipient, automatic, actor):
        offer = {
            **assignment, "assignment_id": str(uuid.uuid4()), "state": "pending", "dispatch_id": None,
            "assignee_identity_id": recipient["identity_id"], "assignee_name": recipient["name"],
            "original_assignment_id": assignment["assignment_id"], "episode": pause["episode"],
            "job_version": job["lifecycle"]["version"], "policy_version": job["handoff_policy"]["version"],
            "automatic": automatic, "requested_by": actor["identity_id"] if actor else None,
        }
        return offer

    def save_quota_grace(self, save):
        with self._lock:
            save()

    def reconcile_quota_pauses(self, now):
        if self._quota_state is None:
            return
        events = []
        with self._lock, self._quota_state.lock:
            for job in self._jobs:
                result, message = self._update_quota_pause_locked(job, now)
                fallback = self._quota_fallback(job) if job["lifecycle"]["core_id"] != CLOSED else None
                if fallback != self._quota_fallback_views.get(job["uid"]):
                    if fallback is None:
                        self._quota_fallback_views.pop(job["uid"], None)
                    else:
                        self._quota_fallback_views[job["uid"]] = fallback
                    result = result or self._snapshot(job)
                if result is not None:
                    events.append((result, message))
        for job, message in events:
            self._fire("update", job)
            if message is not None:
                self._fire("message", {"job_id": job["id"], "message": dict(message, job_id=job["id"])})

    def quota_handoff_action(self, job_id, episode, choice, now, *, actor=None, is_operator=False,
                             is_peer=lambda _actor: False):
        if choice not in ("wait", "handoff") or not isinstance(episode, str):
            raise ValueError("Invalid quota handoff action.")
        if self._quota_state is None:
            raise AssignmentConflict("Quota handoff is unavailable.")
        with self._lock, self._quota_state.lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None:
                return None
            pause = self._quota_owner_pause_locked(job)
            if pause is None or pause["episode"] != episode:
                raise AssignmentConflict("The quota pause has changed.")
            assignment = job["assignment"]
            if not is_operator and not (actor and (
                (actor["identity_id"] == assignment["assigned_by_identity_id"] and is_peer(actor)
                 and not self._quota_assigner_paused(job, actor["identity_id"]))
                or self.quota_lifecycle_delegate(job, actor)
                or (choice == "wait" and actor["identity_id"] == assignment["assignee_identity_id"])
            )):
                raise WaitPermissionError("Only the verified operator, assigner or lifecycle delegate can hand off.")
            if choice == "wait":
                return self._snapshot(job)
            result, message = self._update_quota_pause_locked(job, now, action=choice, actor=actor)
            result = result or self._snapshot(job)
        self._fire("update", result)
        if message is not None:
            self._fire("message", {"job_id": job_id, "message": dict(message, job_id=job_id)})
        return result

    def _decide_quota_offer_locked(self, job, offer, identity_id, state, reason):
        pause = self._quota_owner_pause_locked(job, reconciled=True)
        if (pause is None or offer["assignee_identity_id"] != identity_id
                or not self._quota_offer_current_locked(job, offer, pause)):
            raise AssignmentConflict("This quota handoff offer is no longer current.")
        if state == "declined":
            previous = job.get("_quota_attempts") or {}
            attempted = previous.get("identities", []) if previous.get("episode") == offer["episode"] else []
            self._save_job_update_locked(job, {
                "_quota_offer": None,
                "_quota_attempts": {"episode": offer["episode"], "identities": [*attempted, identity_id]},
            })
            # The assignee deciding the invitation receives its decision, while the stored owner stays.
            return dict(self._snapshot(job), assignment=dict(offer, state=state, decline_reason=reason)), None

        if not self._quota_accept_recipient(job, offer, self._quota_unavailable_locked(job, include_own_offer=False)):
            raise AssignmentConflict("This quota handoff recipient is no longer eligible.")
        if offer["automatic"] and self._quota_clock() < pause["paused_at"] + self._quota_grace() * 60:
            raise AssignmentConflict("This quota handoff is no longer due.")
        assignment = {key: value for key, value in offer.items() if key not in {
            "original_assignment_id", "episode", "job_version", "policy_version", "automatic", "requested_by",
        }}
        assignment.update(state="accepted", dispatch_id=str(uuid.uuid4()))
        message = self._assignment_message(
            len(job["messages"]), assignment, assignment["dispatch_id"],
            "Quota handoff accepted. Inspect the current checkpoint and in-flight work before continuing.\n\n"
            + self._assignment_work_text(assignment),
        )
        lifecycle = dict(job["lifecycle"], version=job["lifecycle"]["version"] + 1)
        policy = dict(job["handoff_policy"], assignment_id=assignment["assignment_id"],
                      version=job["handoff_policy"]["version"] + 1)
        card = dict(job["quota_pause_card"], state="transferred", detail=None)
        result = self._commit_lifecycle_locked(
            job, lifecycle, "quota_handoff", identity_id, "assigned_agent", assignment["dispatch_id"],
            "Automatic quota pause handoff" if offer["automatic"] else "Manual quota pause handoff",
            actor_name=assignment["assignee_name"], changes={
                "assignment": assignment, "assignee": assignment["assignee_name"],
                "handoff_policy": policy, "_quota_offer": None, "_quota_attempts": None,
                "quota_pause_card": card, "messages": [*job["messages"], message],
                "quota_pause_history": [*job.get("quota_pause_history", ()), card],
                "_quota_fenced": [*job.get("_quota_fenced", ()), job["assignment"]["assignee_identity_id"]],
                "_quota_transfer_audit": [*job.get("_quota_transfer_audit", ()), {
                    "episode": offer["episode"], "old_assignment_id": offer["original_assignment_id"],
                    "new_assignment_id": assignment["assignment_id"], "requested_by": offer["requested_by"],
                    "automatic": offer["automatic"],
                }],
            },
        )
        return result, message

    def _assignment_job_locked(self, job_id, channel):
        return next((job for job in self._jobs if job["id"] == job_id and job["channel"] == channel), None)

    @staticmethod
    def _assignment_is_pending(job):
        assignment = job.get("assignment") or {}
        return (assignment.get("state") == "pending" and job["lifecycle"]["core_id"] == TODO
                and job["assignee"] == assignment["assignee_name"])

    @staticmethod
    def _new_message(message_id, sender, text, *, uid=None, timestamp=None, time_str=None, attachments=None):
        return {"id": message_id, "uid": uid or str(uuid.uuid4()), "sender": sender, "text": text,
                "time": time_str or time.strftime("%H:%M:%S"),
                "timestamp": timestamp if timestamp is not None else time.time(), "attachments": attachments or []}

    def _assignment_message(self, message_id, assignment, uid, text):
        message = self._new_message(message_id, assignment["assigned_by"], text, uid=uid)
        message.update(sender_identity=assignment["assigned_by_identity_id"], recipient=assignment["assignee_name"],
                       recipient_identity=assignment["assignee_identity_id"])
        return message

    @staticmethod
    def _assignment_work_text(assignment):
        instructions = assignment["instructions"]
        if "spec_message_id" in assignment:
            instructions += f"\n\nRead the full spec in Job thread message #{assignment['spec_message_id']}."
        return instructions

    def _accept_assignment_locked(self, job: dict, assignment: dict, identity_id: str) -> tuple[dict, dict]:
        """Commit the lifecycle change together with the identity-bound work message."""
        dispatch_id = str(uuid.uuid4())
        assignment["dispatch_id"] = dispatch_id
        message = self._assignment_message(
            len(job["messages"]), assignment, dispatch_id, self._assignment_work_text(assignment),
        )
        updated = next_lifecycle(job["lifecycle"], "start", "assigned_agent")
        result = self._commit_lifecycle_locked(
            job, updated, "start", identity_id, "assigned_agent", dispatch_id, None,
            changes={"assignment": assignment, "messages": [*job["messages"], message]},
        )
        return result, message

    def _decide_assignment(self, job_id, assignment_id, identity_id, channel, state, reason=None):
        message = None
        declined_quota_offer = False
        with self._lock:
            job = self._assignment_job_locked(job_id, channel)
            if job is None:
                return None
            current = job.get("assignment") or {}
            if (current.get("assignment_id") == assignment_id and not current.get("invalidated")
                    and current.get("assignee_identity_id") == identity_id and current.get("state") == state):
                return self._snapshot(job)
            quota_offer = job.get("_quota_offer")
            if self._quota_state is not None and quota_offer and quota_offer["assignment_id"] == assignment_id:
                with self._quota_state.lock:
                    result, message = self._decide_quota_offer_locked(job, quota_offer, identity_id, state, reason)
                    declined_quota_offer = state == "declined"
            else:
                result, message = self._decide_native_assignment_locked(job, assignment_id, identity_id, state, reason)
        update = self.get(job_id) if declined_quota_offer else result
        if update is not None:
            self._fire("update", update)
        if message is not None:
            self._fire("message", {"job_id": job_id, "message": dict(message, job_id=job_id)})
        return result

    def _decide_native_assignment_locked(self, job, assignment_id, identity_id, state, reason):
        message = None
        current = job.get("assignment")
        if not current or current["assignment_id"] != assignment_id or current.get("invalidated"):
            raise AssignmentConflict("This Job assignment is no longer current")
        if current["assignee_identity_id"] != identity_id:
            raise AssignmentConflict("Only the assigned identity can decide this Job")
        if not self._assignment_is_pending(job):
            raise AssignmentConflict("This Job assignment is no longer pending")

        assignment = dict(current, state=state)
        if state == "accepted":
            result, message = self._accept_assignment_locked(job, assignment, identity_id)
        else:
            assignment["decline_reason"] = reason
            self._save_job_update_locked(job, {"assignment": assignment, "updated_at": time.time()})
            result = self._snapshot(job)
        return result, message
