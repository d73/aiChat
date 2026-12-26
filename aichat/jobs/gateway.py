"""Application-scoped Jobs boundary. Only the legacy store commits and notifies."""
from collections.abc import Callable
from dataclasses import dataclass

from aichat.jobs.jobs import JobStore
from aichat.jobs.read_gateway import JobReadGateway, JobReads


@dataclass(frozen=True, slots=True)
class BrowserActor:
    is_operator: bool


@dataclass(frozen=True, slots=True)
class PeerActor:
    agent: dict
    is_peer: bool


@dataclass(frozen=True, slots=True)
class SetWaitingOn:
    job_id: int
    waiting_on: str | None
    actor: BrowserActor | PeerActor
    quota_episode: str | None = None
    expected_version: int | None = None


@dataclass(frozen=True, slots=True)
class SetWaitTarget:
    job_id: int
    wait_target: dict
    actor: BrowserActor | PeerActor
    can_read: Callable[[dict], bool]


class LegacyWaitCommands:
    """Also supports a standalone MCP bridge with only a store installed."""

    def __init__(self, store: JobStore) -> None:
        self._store = store

    def set_waiting_on(self, command: SetWaitingOn) -> dict | None:
        actor = command.actor
        if isinstance(actor, BrowserActor):
            return self._store.update_waiting_on(
                command.job_id, command.waiting_on, is_operator=actor.is_operator)
        return self._store.update_waiting_on(
            command.job_id, command.waiting_on, agent=actor.agent, is_peer=actor.is_peer,
            quota_episode=command.quota_episode, expected_version=command.expected_version)

    def set_wait_target(self, command: SetWaitTarget) -> dict | None:
        actor = command.actor
        if isinstance(actor, BrowserActor):
            return self._store.set_wait_target(
                command.job_id, command.wait_target, is_operator=actor.is_operator, can_read=command.can_read)
        return self._store.set_wait_target(
            command.job_id, command.wait_target, agent=actor.agent, is_peer=actor.is_peer,
            can_read=command.can_read)


class JobGateway(JobReadGateway, LegacyWaitCommands):
    def __init__(self, reader: JobReads, store: JobStore) -> None:
        JobReadGateway.__init__(self, reader)
        LegacyWaitCommands.__init__(self, store)
