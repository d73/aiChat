"""Connect decision email to the running chat server.

The mail package owns delivery, replies and leader relay. This module only
chooses which coordinator to build from configuration, publishes its state to
browsers, and starts and stops its runner with the web application.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from aichat.common.config_loader import configured_port, web_ui_url
from aichat.mail.configuration import build_leader_relay, delivery_settings
from aichat.mail.coordinator import DecisionMailCoordinator, DecisionMailRunner, repair_verified_questions
from aichat.mail.relay import DecisionMailRelayCoordinator
from aichat.mail.replies import ReplyHandler, bind_decision_resolver
from aichat.mail.store import DecisionMailStore
from aichat.mail.templates import check_decision_template

if TYPE_CHECKING:
    from aichat.server.context import AppContext

log = logging.getLogger(__name__)


class DecisionMailWiring:
    """Owns the decision mail runner for one application instance."""

    def __init__(
        self,
        context: AppContext,
        *,
        broadcast: Callable[[str], Awaitable[None]],
        get_loop: Callable[[], asyncio.AbstractEventLoop | None],
        set_loop: Callable[[asyncio.AbstractEventLoop], None],
        operator_name: Callable[[], str],
        is_away: Callable[[], bool],
        record_event: Callable[..., object],
    ):
        self._context = context
        self._broadcast = broadcast
        self._get_loop = get_loop
        self._set_loop = set_loop
        self._operator_name = operator_name
        self._is_away = is_away
        self._record_event = record_event

    @property
    def _state(self):
        return self._context.app.state

    def configure(self, data_path: Path, transport, handle_reply, matches_reply, resolve_decision_choice) -> None:
        """Build the coordinator the configuration asks for, or leave mail off."""
        from aichat.server import mcp_bridge

        context = self._context
        mcp_bridge.set_app_context(context)
        self._state.decision_mail_store = None
        self._state.decision_mail_runner = None
        set_relay = getattr(mcp_bridge, "set_decision_mail_relay", None)
        if set_relay is not None:
            set_relay()
        settings = context.config.get("decision_email", {})
        mail_path = data_path / "decision_mail.json"
        if not isinstance(settings, dict) or settings.get("enabled") is not True:
            if mail_path.is_file():
                try:
                    repair_verified_questions(DecisionMailStore(mail_path), context.store)
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    log.warning("Could not repair decision mail markers from local history")
            return
        delivery = delivery_settings(settings, log)
        if delivery is None:
            return
        options = {
            "recipient": delivery.recipient, "get_username": self._operator_name,
            "get_room_title": lambda: context.room_settings.get("title", "aiChat"),
            "is_away": self._is_away,
            "notify": self._notify_state,
            "desktop_origin": web_ui_url("127.0.0.1", configured_port(context.config)),
            "notify_message": self.notify_decision_message,
            "record_event": self._record_event,
        }
        mail_store = DecisionMailStore(mail_path)
        try:
            repair_verified_questions(mail_store, context.store)
        except OSError:
            log.warning("Decision mail marker repair will retry on the next pass")
        if transport is not None:
            coordinator = DecisionMailCoordinator(
                mail_store, context.store, self._state.job_gateway, transport,
                handle_reply=handle_reply, matches_reply=matches_reply, **options,
            )
        else:
            if set_relay is None:
                log.warning("Decision email disabled. The leader relay bridge is unavailable")
                return
            relay = build_leader_relay(
                settings, context.registry, context.agents, get_role=mcp_bridge.roles.get,
                is_online=mcp_bridge.presence.is_online, log=log,
            )
            if relay is None:
                return
            handler = ReplyHandler(
                transport=None, messages=context.store, address=delivery.reply_from, username=self._operator_name,
                resolve_choice=bind_decision_resolver(resolve_decision_choice, self._get_loop, context.store),
                scope_current=lambda entry: coordinator.scope_is_current(entry),
                resolve_asker=self._asker,
                jobs=self._state.job_gateway,
            )
            coordinator = DecisionMailRelayCoordinator(
                mail_store, context.store, self._state.job_gateway, select_leader=relay.select_leader,
                wake_leader=relay.wake_leader, apply_reply=handler.apply_reply, reply_from=delivery.reply_from,
                select_cleanup_leader=relay.select_cleanup_leader, allows_cleanup=relay.allows_cleanup,
                select_attachment_leader=relay.select_attachment_leader, allows_attachments=relay.allows_attachments,
                **delivery.reply_check_options, **options,
            )
            set_relay(coordinator, relay)
        self._state.decision_mail_store = mail_store
        self._state.decision_mail_runner = DecisionMailRunner(coordinator)

    async def start(self) -> None:
        path = getattr(self._state, "decision_template_path", None)
        if path is not None:
            await asyncio.to_thread(check_decision_template, path)
        runner = getattr(self._state, "decision_mail_runner", None)
        if runner is not None:
            loop = asyncio.get_running_loop()
            if self._get_loop() is not loop:
                self._set_loop(loop)
            runner.start()

    async def stop(self) -> None:
        from aichat.server import mcp_bridge

        runner = getattr(self._state, "decision_mail_runner", None)
        if runner is not None:
            await asyncio.to_thread(runner.stop)
        set_relay = getattr(mcp_bridge, "set_decision_mail_relay", None)
        if set_relay is not None:
            set_relay()

    def notify_decision_message(self, message: dict) -> None:
        self._publish_update(message, lambda current: (
            current.get("decision_emailed") is True or bool(current.get("decision_chat_resolution"))
        ))

    def notify_closed_decision(self, message: dict) -> None:
        self._publish_update(message, lambda current: bool((current.get("metadata") or {}).get("closed_by_job")))

    def _asker(self, card: dict) -> str | None:
        registry = self._context.registry
        identity = card.get("sender_identity") if card.get("sender_kind") == "agent" else None
        if identity and registry:
            author = registry.get_active_instance_by_identity(identity)
            return author["name"] if author else None
        return card.get("sender")

    def _running_loop(self) -> asyncio.AbstractEventLoop | None:
        loop = self._get_loop()
        return loop if loop is not None and loop.is_running() else None

    def _notify_state(self, state) -> None:
        loop = self._running_loop()
        if loop is not None:
            event = json.dumps({"type": "decision_mail", "data": state})
            asyncio.run_coroutine_threadsafe(self._broadcast(event), loop)

    def _publish_update(self, message: dict, matches: Callable[[dict], bool]) -> None:
        loop = self._running_loop()
        if loop is None:
            return

        async def publish():
            # Re-read on the event loop so a concurrent resolution or deletion
            # cannot be overwritten by the worker's earlier message snapshot.
            current = self._context.require_store().get_by_id(message["id"])
            if current and current.get("uid") == message["uid"] and matches(current):
                await self._broadcast(json.dumps({"type": "message_update", "message": current}))

        asyncio.run_coroutine_threadsafe(publish(), loop)
