"""Job reads and thread posting shared through storage and runtime interfaces."""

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
    ) -> dict | None: ...


class MentionRouter(Protocol):
    def get_targets(self, text: str, channel: str, *, sender_is_agent: bool) -> list[str]: ...


class MentionRegistry(Protocol):
    def resolve_to_instances(self, name: str) -> list[str]: ...

    def get_instance(self, name: str) -> dict | None: ...


class AgentWake(Protocol):
    def is_available(self, name: str) -> bool: ...

    async def trigger(self, agent_name: str, *, message: str, channel: str, job_id: int) -> None: ...


class JobService:
    def __init__(
        self,
        repository: JobRepository,
        router: MentionRouter,
        registry: MentionRegistry | None,
        wake: AgentWake,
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
        message = self._repository.add_message(job_id, sender, text, attachments=attachments, msg_type=msg_type)
        if message is not None:
            # JobStore persists and fires its callback before any mention wake is queued.
            job = self._repository.get(job_id)
            if job:
                await self._deliver_mentions(job_id, job.get("channel", "general"), sender, text)
        return message

    async def _deliver_mentions(self, job_id: int, channel: str, sender: str, text: str) -> None:
        raw_targets = self._router.get_targets(text, channel, sender_is_agent=False)
        registry = self._registry
        targets = []
        for target in raw_targets:
            if registry:
                targets.extend(registry.resolve_to_instances(target))
            else:
                targets.append(target)

        chat_message = f"{sender}: {text}" if text else ""
        for target in dict.fromkeys(targets):
            if registry:
                instance = registry.get_instance(target)
                if instance and instance.get("state") == "pending":
                    continue
            if self._wake.is_available(target):
                await self._wake.trigger(target, message=chat_message, channel=channel, job_id=job_id)
