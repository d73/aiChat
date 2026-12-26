"""Job operations shared through storage and runtime interfaces."""

from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Protocol, TypedDict


class _PostOptions(TypedDict, total=False):
    reply: dict
    verified_operator: bool
    authenticated_agent_identity: str


class JobRepository(Protocol):
    def list_all(self, *, channel: str | None, status: str | None) -> list[dict]: ...

    def get(self, job_id: int) -> dict | None: ...

    def discovery_summaries(self, channel, status, can_read) -> list[dict]: ...

    def inspection_snapshot(self, job_id, can_read) -> tuple[dict, dict | None] | None: ...

    def get_messages(self, job_id: int) -> list[dict] | None: ...

    def add_message(
        self,
        job_id: int,
        sender: str,
        text: str,
        *,
        attachments: list | None,
        msg_type: str,
        sender_identity: str | None = None,
        recipient_identity: str | None = None,
        expected_scope: dict | None = None,
        recipient: str | None = None,
        verified_operator: bool = False,
        authenticated_agent_identity: str | None = None,
        reply: dict | None = None,
    ) -> dict | None: ...


class MentionRouter(Protocol):
    def parse_mentions(self, text: str) -> list[str]: ...

    def get_targets(self, text: str, channel: str, *, sender_is_agent: bool) -> list[str]: ...


class MentionRegistry(Protocol):
    def resolve_to_instances(self, name: str) -> list[str]: ...

    def get_instance(self, name: str) -> dict | None: ...


class AgentWake(Protocol):
    def is_available(self, name: str) -> bool: ...

    def trigger_sync(self, agent_name: str, *, message: str, channel: str, job_id: int, **kwargs) -> None: ...


@dataclass(frozen=True)
class JobPostContext:
    """Attribution and scope resolved by the caller before posting."""

    sender_is_agent: bool
    sender_identity: str | None
    recipient: str | None
    recipient_identity: str | None
    expected_scope: dict | None


class JobService:
    def __init__(
        self,
        repository: JobRepository,
        router: MentionRouter | None,
        registry: MentionRegistry | None,
        wake: AgentWake | None,
    ) -> None:
        self._repository = repository
        self._router = router
        self._registry = registry
        self._wake = wake

    def list_jobs(self, channel: str, status: str) -> list[dict]:
        return self._repository.list_all(channel=channel or None, status=status or None)

    def get_job(self, job_id: int) -> dict | None:
        return self._repository.get(job_id)

    def discovery_summaries(self, channel, status, can_read):
        return self._repository.discovery_summaries(channel, status, can_read)

    def inspection_snapshot(self, job_id, can_read):
        return self._repository.inspection_snapshot(job_id, can_read)

    def get_messages(self, job_id: int) -> list[dict] | None:
        return self._repository.get_messages(job_id)

    async def post_message(
        self,
        job_id: int,
        sender: str,
        text: str,
        *,
        attachments: list | None,
        msg_type: str,
        verified_operator: bool = False,
        reply: dict | None = None,
    ) -> dict | None:
        return self.post_message_sync(
            job_id, sender, text, attachments=attachments, msg_type=msg_type,
            verified_operator=verified_operator, reply=reply,
        )

    def post_message_sync(
        self,
        job_id: int,
        sender: str,
        text: str,
        *,
        attachments: list | None,
        msg_type: str,
        context: JobPostContext | None = None,
        on_saved: Callable[[], None] | None = None,
        verified_operator: bool = False,
        reply: dict | None = None,
    ) -> dict | None:
        options: _PostOptions = {}
        if reply is not None:
            options["reply"] = reply
        if verified_operator:
            options["verified_operator"] = True
        if context and context.sender_is_agent and context.sender_identity:
            options["authenticated_agent_identity"] = context.sender_identity
        message = self._repository.add_message(
            job_id,
            sender,
            text,
            attachments=attachments,
            msg_type=msg_type,
            sender_identity=context.sender_identity if context else None,
            recipient_identity=context.recipient_identity if context else None,
            expected_scope=context.expected_scope if context else None,
            recipient=context.recipient if context else None,
            **options,
        )
        if message is not None:
            # JobStore persists and fires its callback before any mention wake is queued.
            if on_saved is not None:
                on_saved()
            self._deliver_mentions(job_id, sender, text, context, message, verified_operator)
        return message

    def _deliver_mentions(
        self,
        job_id: int,
        sender: str,
        text: str,
        context: JobPostContext | None,
        message: dict,
        verified_operator: bool,
    ) -> None:
        router, wake = self._router, self._wake
        if not router or not wake:
            return
        job = self._repository.get(job_id)
        if not job:
            return
        channel = job.get("channel", "general")
        history = getattr(getattr(wake, "mentions", None), "history", None)
        if history and job.get("uid") and context and context.sender_is_agent:
            history.reply(context.sender_identity, channel, message.get("id"), job["uid"])
        raw_targets = router.get_targets(text, channel, sender_is_agent=context.sender_is_agent if context else False)
        registry = self._registry
        targets = []
        for target in raw_targets:
            if registry:
                targets.extend(registry.resolve_to_instances(target))
            else:
                targets.append(target)

        chat_message = f"{sender}: {text}" if text else ""
        for target in dict.fromkeys(targets):
            if context and context.recipient_identity and target != context.recipient:
                continue
            instance = registry.get_instance(target) if registry else None
            if registry:
                if instance and instance.get("state") == "pending":
                    continue
                if context and instance and instance["identity_id"] == context.sender_identity:
                    continue
                if (
                    context
                    and context.recipient_identity
                    and (not instance or instance["identity_id"] != context.recipient_identity)
                ):
                    continue
            available = wake.is_available(target)
            extra = {}
            if (history and registry and instance and job.get("uid") and "id" in message
                    and router.parse_mentions(text)):
                identity = instance["identity_id"]
                extra = dict(identity_id=identity, receipt=history.sent(
                    identity, channel, message["id"], job=job["uid"], job_id=job_id,
                    human=verified_operator, pending=available, source=message.get("uid", ""),
                ))
            if verified_operator and text:
                extra["human_message_id"] = message.get("id")
            if available:
                wake.trigger_sync(target, message=chat_message, channel=channel, job_id=job_id, **extra)


def select_quota_handoff_worker(registrations, *, required_subtype, subtype_for,
                                excluded, is_paused, capture_presence):
    """Choose an eligible recipient from one snapshot of raw idle durations."""
    candidates = {
        name: item["identity_id"]
        for name, item in registrations.items()
        if (item["state"] == "active"
            and item["identity_id"] not in excluded
            and subtype_for(name, item["identity_id"]) == required_subtype
            and not is_paused(item["identity_id"]))
    }
    presence = capture_presence(candidates)
    ranked = []
    for name, identity in candidates.items():
        status = presence[name]
        if status.online and status.active is False and status.idle_seconds is not None and not status.needs_input:
            ranked.append((-status.idle_seconds, name.casefold(), identity, name))
    if not ranked:
        return None
    _idle, _name_key, identity, name = min(ranked)
    return {"name": name, "identity_id": identity}


class AssignmentRepository(Protocol):
    def get(self, job_id: int) -> dict | None: ...

    def assign(
        self, job_id: int | None, *, channel: str, assigned_by: str, assigned_by_identity_id: str,
        assignee_name: str, assignee_identity_id: str, instructions: str, title: str | None,
        spec: str | None, decision_cards: list[dict] | None = None,
        handoff_policy: dict | None = None, authorize_policy: Callable[[], bool] = lambda: False,
        quota_episode: str | None = None, expected_version: int | None = None,
        workflow="standard", reviewer=None,
    ) -> dict | None: ...

    def accept(
        self, job_id: int, assignment_id: str, *, channel: str, assignee_identity_id: str,
    ) -> dict | None: ...

    def decline(
        self, job_id: int, assignment_id: str, *, channel: str, assignee_identity_id: str,
        reason: str | None,
    ) -> dict | None: ...


class JobAssignmentService:
    """Resolve assignment scope and commit work for a caller already checked by the adapter."""

    def __init__(
        self,
        repository: AssignmentRepository,
        channel_names: Callable[[], Collection[str]],
        missing_job: Callable[[int, str], str],
        is_active_peer: Callable[[dict], bool],
    ) -> None:
        self._repository = repository
        self._channel_names = channel_names
        self._missing_job = missing_job
        self._is_active_peer = is_active_peer

    def authorize_creation(self, actor: dict) -> None:
        if not self._is_active_peer(actor):
            raise ValueError("an active peer registration is required to create a Job.")

    def assign(
        self, job_id: int | None, channel: str | None, *, actor: dict, recipient: dict,
        instructions: str, title: str | None, spec: str | None, decision_cards: list[dict] | None = None,
        handoff_policy: dict | None = None, authorize_policy: Callable[[], bool] = lambda: False,
        quota_episode: str | None = None, expected_version: int | None = None,
        workflow="standard", reviewer=None,
    ) -> dict | None:
        if job_id is None:
            self.authorize_creation(actor)
        options = {} if handoff_policy is None else {"handoff_policy": handoff_policy, "authorize_policy": authorize_policy}
        if workflow != "standard" or reviewer:
            options.update(workflow=workflow, reviewer=reviewer)
        if quota_episode is not None:
            options.update(quota_episode=quota_episode, expected_version=expected_version)
        return self._repository.assign(
            job_id, channel=self._channel(job_id, channel),
            assigned_by=actor["name"], assigned_by_identity_id=actor["identity_id"],
            assignee_identity_id=recipient["identity_id"], assignee_name=recipient["name"],
            instructions=instructions, title=title, spec=spec, decision_cards=decision_cards, **options,
        )

    def decide(
        self, job_id: int, assignment_id: str, channel: str | None, *, actor: dict,
        accept: bool, reason: str | None,
    ) -> dict | None:
        resolved_channel = self._channel(job_id, channel)
        if accept:
            return self._repository.accept(
                job_id, assignment_id, channel=resolved_channel, assignee_identity_id=actor["identity_id"],
            )
        return self._repository.decline(
            job_id, assignment_id, channel=resolved_channel, assignee_identity_id=actor["identity_id"], reason=reason,
        )

    def _channel(self, job_id: int | None, channel: str | None) -> str:
        if job_id is None:
            channel = channel or "general"
            if channel not in self._channel_names():
                raise ValueError("Unknown channel for the new Job.")
            return channel
        if type(job_id) is not int or job_id <= 0:
            raise ValueError("job_id must be a positive integer.")
        if channel is not None:
            return channel
        job = self._repository.get(job_id)
        if job is None:
            raise ValueError(self._missing_job(job_id, "Job not found."))
        return job["channel"]
