"""Application-scoped Jobs boundary. Only the legacy store commits and notifies."""
from collections.abc import Callable
from dataclasses import dataclass

from aichat.jobs.jobs import JobStore
from aichat.jobs.read_gateway import JobReadGateway
from aichat.jobs.job_service import JobService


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


class _StoreCommands:
    """Also supports a standalone MCP bridge with only a store installed."""

    def __init__(self, store: JobStore) -> None:
        self._job_store = store


class LegacyWaitCommands(_StoreCommands):
    def set_waiting_on(self, command: SetWaitingOn) -> dict | None:
        actor = command.actor
        if isinstance(actor, BrowserActor):
            return self._job_store.update_waiting_on(
                command.job_id, command.waiting_on, is_operator=actor.is_operator)
        return self._job_store.update_waiting_on(
            command.job_id, command.waiting_on, agent=actor.agent, is_peer=actor.is_peer,
            quota_episode=command.quota_episode, expected_version=command.expected_version)

    def set_wait_target(self, command: SetWaitTarget) -> dict | None:
        actor = command.actor
        if isinstance(actor, BrowserActor):
            return self._job_store.set_wait_target(
                command.job_id, command.wait_target, is_operator=actor.is_operator, can_read=command.can_read)
        return self._job_store.set_wait_target(
            command.job_id, command.wait_target, agent=actor.agent, is_peer=actor.is_peer,
            can_read=command.can_read)


class LegacyLifecycleCommands(_StoreCommands):
    """Forward validated commands without replaying store callbacks or dispatch."""

    def get(self, job_id: int) -> dict | None:
        """AssignmentRepository lookup for implicit channel resolution."""
        return self._job_store.get(job_id)

    def deliver_invitation(self, entry, send):
        return self._job_store.deliver_invitation(entry, send)

    def delivery_events(self, **filters):
        return self._job_store.delivery_events(**filters)

    def create_job(self, **fields):
        return self._job_store.create(**fields)

    def review(self, job_id, **fields):
        return self._job_store.review(job_id, **fields)

    def pending_assignment_deliveries(self) -> list[dict]:
        return self._job_store.pending_assignment_deliveries()

    def assign(self, job_id: int | None, *, channel: str, assigned_by: str,
               assigned_by_identity_id: str, assignee_identity_id: str, assignee_name: str,
               instructions: str, title: str | None = None, spec: str | None = None,
               decision_cards: list[dict] | None = None, handoff_policy: dict | None = None,
               authorize_policy: Callable[[], bool] = lambda: False, quota_episode: str | None = None,
               expected_version: int | None = None, workflow="standard", reviewer=None) -> dict | None:
        return self._job_store.assign(
            job_id, channel=channel, assigned_by=assigned_by, assigned_by_identity_id=assigned_by_identity_id,
            assignee_identity_id=assignee_identity_id, assignee_name=assignee_name, instructions=instructions,
            workflow=workflow, reviewer=reviewer, title=title, spec=spec, decision_cards=decision_cards, handoff_policy=handoff_policy,
            authorize_policy=authorize_policy, quota_episode=quota_episode, expected_version=expected_version,
        )

    def accept(self, job_id: int, assignment_id: str, *, assignee_identity_id: str, channel: str) -> dict | None:
        return self._job_store.accept(job_id, assignment_id, assignee_identity_id=assignee_identity_id, channel=channel)

    def decline(self, job_id: int, assignment_id: str, *, assignee_identity_id: str,
                channel: str, reason: str | None = None) -> dict | None:
        return self._job_store.decline(job_id, assignment_id, assignee_identity_id=assignee_identity_id,
                                   channel=channel, reason=reason)

    def update_status(self, job_id: int, status: str, *, expected_status: str | None = None,
                      expected_scope: dict | None = None, cancel: bool = False) -> dict | None:
        return self._job_store.update_status(job_id, status, expected_status=expected_status,
                                         expected_scope=expected_scope, cancel=cancel)

    def update_assignee(self, job_id: int, assignee: str) -> dict | None:
        return self._job_store.update_assignee(job_id, assignee)

    def update_handoff_policy(self, job_id, job_uid, expected_version, policy, *,
                              expected_assignment_id, actor=None, is_operator=False, is_peer=lambda _: False):
        return self._job_store.update_handoff_policy(
            job_id, job_uid, expected_version, policy, expected_assignment_id=expected_assignment_id,
            actor=actor, is_operator=is_operator, is_peer=is_peer)

    def quota_handoff_action(self, job_id, episode, choice, now, *, actor=None,
                             is_operator=False, is_peer=lambda _: False):
        return self._job_store.quota_handoff_action(job_id, episode, choice, now, actor=actor,
                                                is_operator=is_operator, is_peer=is_peer)

    def close_as_peer(self, job_id: int, *, channel: str | None, actor: dict, is_peer: bool,
                      expected_version: int, note: str | None = None, quota_episode=None) -> dict | None:
        return self._job_store.close_as_peer(job_id, channel=channel, actor=actor, is_peer=is_peer,
                                         expected_version=expected_version, note=note, quota_episode=quota_episode)

    def request_reopen(self, job_id, *, expected_uid, expected_version, requester, reason):
        return self._job_store.request_reopen(job_id, expected_uid=expected_uid, expected_version=expected_version,
                                          requester=requester, reason=reason)

    def decide_reopen(self, job_id, request_id, *, expected_uid, expected_version, actor, role, decision, source=None):
        return self._job_store.decide_reopen(job_id, request_id, expected_uid=expected_uid,
                                         expected_version=expected_version, actor=actor, role=role,
                                         decision=decision, source=source)


class LegacyWriterCommands(_StoreCommands):
    def rename_channel(self, old_name: str, new_name: str):
        return self._job_store.rename_channel(old_name, new_name)

    def rotate(self, limits, now):
        return self._job_store.rotate(limits, now)

    def expire_archives(self, now):
        return self._job_store.expire_archives(now)

    def restore_job(self, **fields):
        return self._job_store.create(**fields)

    def restore_message(self, **fields):
        return self._job_store.add_message(**fields)

    def restore_updated_at(self, job_id, updated_at):
        self._job_store.restore_updated_at(job_id, updated_at)

    def update_title(self, job_id: int, title: str) -> dict | None:
        return self._job_store.update_title(job_id, title)

    def reorder(self, status: str, ordered_ids: list[int]) -> list[dict]:
        return self._job_store.reorder(status=status, ordered_ids=ordered_ids)

    def delete(self, job_id: int) -> dict | None:
        return self._job_store.delete(job_id)

    def set_decision_cards(self, job_id, job_uid, links, *, is_peer):
        return self._job_store.set_decision_cards(job_id, job_uid, links, is_peer=is_peer)

    def decision_answer_guard(self, message_id):
        return self._job_store.decision_answer_guard(message_id)

    def reconcile_decision_cards(self):
        return self._job_store.reconcile_decision_cards()

    def is_decision_closed_by_job(self, message_id, message_uid):
        return self._job_store.is_decision_closed_by_job(message_id, message_uid)

    def get_messages(self, job_id):
        return self._job_store.get_messages(job_id)

    def set_message_pin(self, job_id, job_uid, msg_id, state):
        return self._job_store.set_message_pin(job_id, job_uid, msg_id, state)

    def delete_message(self, job_id, msg_id):
        return self._job_store.delete_message(job_id, msg_id)

    def resolve_message(self, job_id, msg_index, resolution):
        return self._job_store.resolve_message(job_id, msg_index, resolution)


class JobGateway(JobReadGateway, LegacyWaitCommands, LegacyLifecycleCommands, LegacyWriterCommands):
    async def post_message(self, *args, **kwargs):
        return await self._posts.post_message(*args, **kwargs)

    def post_message_sync(self, *args, **kwargs):
        return self._posts.post_message_sync(*args, **kwargs)

    def get(self, job_id: int) -> dict | None:
        return self.get_job(job_id)

    def __init__(self, reader: JobService, store: JobStore) -> None:
        self._posts = reader
        JobReadGateway.__init__(self, reader)
        _StoreCommands.__init__(self, store)

    def list_all(self, channel=None, status=None, *, can_read=None):
        return self._job_store.list_all(channel=channel, status=status, can_read=can_read)

    def tick_watchdog(self, job_id, now, operator, plan, publish):
        return self._job_store.tick_watchdog(job_id, now, operator, plan, publish)

    def watchdog_action(self, job_id, now, operator, action, minutes, reping):
        return self._job_store.watchdog_action(job_id, now, operator, action, minutes, reping)

    def deliver_watchdog_wake(self, job_id, operator, wake):
        return self._job_store.deliver_watchdog_wake(job_id, operator, wake)

    def pending_watchdog_wake_uids(self):
        return self._job_store.pending_watchdog_wake_uids()

    def resolve_restart_waits(self):
        return self._job_store.resolve_restart_waits()

    def pending_wait_wakes(self):
        return self._job_store.pending_wait_wakes()

    def bind_wait_wake(self, job_id, wake_uid, identity):
        return self._job_store.bind_wait_wake(job_id, wake_uid, identity)

    def finish_wait_wake(self, job_id, wake_uid):
        return self._job_store.finish_wait_wake(job_id, wake_uid)

    def save_quota_grace(self, save):
        return self._job_store.save_quota_grace(save)

    def reconcile_quota_pauses(self, now):
        return self._job_store.reconcile_quota_pauses(now)
