"""Job reads and thread posting shared through storage and runtime interfaces."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol


class JobRepository(Protocol):
    def list_all(self, *, channel: str | None, status: str | None) -> list[dict]: ...

    def get(self, job_id: int) -> dict | None: ...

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
    ) -> dict | None: ...


class MentionRouter(Protocol):
    def get_targets(self, text: str, channel: str, *, sender_is_agent: bool) -> list[str]: ...


class MentionRegistry(Protocol):
    def resolve_to_instances(self, name: str) -> list[str]: ...

    def get_instance(self, name: str) -> dict | None: ...


class AgentWake(Protocol):
    def is_available(self, name: str) -> bool: ...

    def trigger_sync(self, agent_name: str, *, message: str, channel: str, job_id: int) -> None: ...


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
    ) -> dict | None:
        return self.post_message_sync(job_id, sender, text, attachments=attachments, msg_type=msg_type)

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
    ) -> dict | None:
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
        )
        if message is not None:
            # JobStore persists and fires its callback before any mention wake is queued.
            if on_saved is not None:
                on_saved()
            self._deliver_mentions(job_id, sender, text, context)
        return message

    def _deliver_mentions(
        self,
        job_id: int,
        sender: str,
        text: str,
        context: JobPostContext | None,
    ) -> None:
        router, wake = self._router, self._wake
        if not router or not wake:
            return
        job = self._repository.get(job_id)
        if not job:
            return
        channel = job.get("channel", "general")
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
            if registry:
                instance = registry.get_instance(target)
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
            if wake.is_available(target):
                wake.trigger_sync(target, message=chat_message, channel=channel, job_id=job_id)
