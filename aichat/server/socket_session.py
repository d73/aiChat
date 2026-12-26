"""Handle one browser connection, checking current authority on every event."""

from __future__ import annotations

import json
from aichat.server.job_capability import DISABLED, job_payload
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import WebSocket

from aichat.common.channel_names import (
    BUILT_IN_CHANNELS, SYSTEM_CHANNEL, SYSTEM_READ_ONLY, is_system_channel,
    match_channel_name, normalize_channel_name,
)
from aichat.server.room_settings import _AWAY_MUTE_PREF
from aichat.server.web_routes import rules as rule_routes

if TYPE_CHECKING:
    from aichat.server.context import AppContext
    from aichat.server.web_socket import WebSocketTransport


log = logging.getLogger(__name__)


def parse_message_id(value: object) -> int:
    if type(value) is not int and type(value) is not str:
        raise ValueError("Expected an integer message ID.")
    message_id = int(value)
    if not 0 <= message_id < 2**63:  # SQLite INTEGER range
        raise ValueError("Message ID out of range.")
    return message_id


def apply_rule_change(rules, event: dict) -> None:
    kind = event["type"]
    value = event.get("id")
    if type(value) not in (int, str) or not str(value).isascii() or not str(value).isdigit():
        raise ValueError("Invalid rule ID.")
    rid = int(str(value))
    if rid < 1:
        raise ValueError("Invalid rule ID.")
    if kind in ("decision_approve", "rule_activate"):
        if not rules.activate(rid):
            raise ValueError("Rule no longer exists. Refresh the page.")
    elif kind in ("decision_unapprove", "rule_deactivate"):
        rules.deactivate(rid)
    elif kind == "rule_make_draft":
        rules.make_draft(rid)
    elif kind in ("decision_edit", "rule_edit"):
        text = event.get("text") or event.get("decision")
        reason = event.get("reason")
        rules.edit(
            rid, text=text, reason=reason,
            **({"roles": event["roles"]} if "roles" in event else {}),
        )
    elif kind in ("decision_delete", "rule_delete"):
        rules.delete(rid)


@dataclass(frozen=True, slots=True)
class SocketIdentity:
    is_operator: Callable[..., bool]
    resolve_agent: Callable[[WebSocket], dict | None]
    operator_name: Callable[[], str]
    record_activity: Callable[[str], Awaitable[None]]
    revision: Callable[[], str]
    rename: Callable[..., Awaitable[None]]


@dataclass(frozen=True, slots=True)
class SocketSettings:
    update: Callable[[dict], None]
    save_colors: Callable[[dict, object], dict]
    save_preference: Callable[[str, str | bool], None]
    event: Callable[..., str]
    broadcast: Callable[..., Awaitable[None]]


@dataclass(slots=True, kw_only=True)
class SocketSession:
    room: AppContext
    websocket: WebSocket
    transport: WebSocketTransport
    identity: SocketIdentity
    settings: SocketSettings
    channel_event: Callable[..., Awaitable[str | None]]
    browser_command: Callable[..., Awaitable[bool]]
    broadcast: Callable[[str], Awaitable[None]]
    broadcast_clear: Callable[..., Awaitable[None]]
    broadcast_todo_update: Callable[..., Awaitable[None]]

    def _is_operator(self) -> bool:
        token = self.websocket.query_params.get("token", "")
        return self.identity.is_operator(self.websocket, browser_token=token)

    async def _send_error(self, kind: str, error: str) -> None:
        await self.transport.send_frame(self.websocket, json.dumps({"type": kind, "error": error}))

    async def _error(self, action: str, error: str) -> None:
        await self.transport.send_frame(self.websocket, json.dumps({
            "type": "error", "action": action, "error": error,
        }))

    async def run(self) -> None:
        while True:
            raw = await self.websocket.receive_text()
            try:
                event = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if isinstance(event, dict) and isinstance(event.get("type"), str):
                await self._dispatch(event)

    async def _dispatch(self, event: dict) -> None:
        if not self.room.room_settings.get("jobs_enabled", True) and job_payload(event):
            await self._error(event["type"], DISABLED)
            return
        event_type = event["type"]
        if event_type in (
            "delete", "todo_add", "todo_toggle", "todo_remove", "rename_agent",
            "channel_create", "channel_rename", "channel_delete", "channel_archive",
            "channel_hide", "channel_reorder", "update_settings", "name_pending", "agent_color_changes",
        ) and not self._is_operator():
            await self._error(event_type, "Operator authorization required.")
            return

        if event_type in ("channel_hide", "channel_reorder"):
            channel = event.get("name", event.get("channel"))
            order = event.get("channels", event.get("order"))
            if (normalize_channel_name(channel) in BUILT_IN_CHANNELS
                    or isinstance(order, list) and order[:2] != list(BUILT_IN_CHANNELS)):
                await self._send_error("channel_error", SYSTEM_READ_ONLY)
            return
        if is_system_channel(event.get("channel")) and event_type in (
                "message", "decision_propose", "rule_propose", "typing"):
            if (event_type == "message" and event.get("text") == "/clear" and not event.get("attachments")
                    and event.get("reply_to") is None and self._is_operator()):
                self.room.require_store().clear(SYSTEM_CHANNEL, allow_system=True)
                await self.broadcast_clear(SYSTEM_CHANNEL)
            else:
                await self._send_error("channel_error", SYSTEM_READ_ONLY)
            return

        if event_type in ("decision_edit", "rule_edit", "decision_propose", "rule_propose"):
            # Validate both aliases before selecting a value. A falsey non-string
            # must never turn a rejected edit into a partial reason or role change.
            if any(key in event and not isinstance(event[key], str) for key in ("text", "decision", "reason")):
                await self._send_error("rule_error", "Invalid rule text or reason.")
                return

        if event_type == "operator_activity":
            revision = event.get("revision")
            if isinstance(revision, str) and self._is_operator():
                await self.identity.record_activity(revision)
            return

        if event_type in (
            "decision_approve", "rule_activate", "decision_unapprove", "rule_deactivate",
            "rule_make_draft", "decision_edit", "rule_edit", "decision_delete", "rule_delete",
            "rule_remind",
        ):
            await self._rule_change(event)
        elif event_type == "message":
            await self._message(event)
        elif event_type == "delete":
            await self._delete(event)
        elif event_type in ("todo_add", "todo_toggle", "todo_remove"):
            await self._todo(event)
        elif event_type in ("decision_propose", "rule_propose"):
            await self._propose(event)
        elif event_type == "load_earlier":
            await self.transport.load_earlier(
                self.websocket, event, self.room.require_store(), self.room.room_settings,
            )
        elif event_type == "agent_color_changes":
            await self._agent_colors(event)
        elif event_type == "update_settings":
            await self._settings(event)
        elif event_type in ("rename_agent", "name_pending"):
            pending = event_type == "name_pending"
            name = event.get("name")
            label = event.get("label", "" if pending else None)
            if not isinstance(name, str) or not name.strip() or not isinstance(label, str):
                await self._error(event_type, "Expected an agent name and label.")
                return
            await self.identity.rename(name.strip(), label.strip(), pending=pending)
        elif event_type in (
            "channel_create", "channel_rename", "channel_delete", "channel_archive",
        ):
            error = await self.channel_event(event, actor="operator")
            if error:
                await self._send_error("channel_error", error)

    async def _rule_change(self, event: dict) -> None:
        event_type = event["type"]
        if not self._is_operator():
            await self._send_error("rule_error", "Operator authorization required.")
            return
        if event_type == "rule_remind":
            await rule_routes.remind_rules(self.room.require_rules(), self.broadcast)
            return
        try:
            apply_rule_change(self.room.require_rules(), event)
        except ValueError as exc:
            await self._send_error("rule_error", str(exc))
        except OSError:
            log.exception("Could not save rule")
            await self._send_error("rule_error", "Could not save the rule.")

    def _hidden_job_message(self, msg_id):
        return (not self.room.room_settings.get("jobs_enabled", True)
                and job_payload(self.room.require_store().get_by_id(msg_id)))

    async def _message(self, event: dict) -> None:
        verified_operator = self._is_operator()
        agent = None if verified_operator else self.identity.resolve_agent(self.websocket)
        if not verified_operator and agent is None:
            await self._send_error("message_error", "Operator or registered agent authorization required.")
            return

        text = event.get("text", "")
        attachments = event.get("attachments", [])
        channel = event.get("channel", "general")
        if (not isinstance(text, str) or not isinstance(channel, str)
                or not isinstance(attachments, list)
                or any(not isinstance(item, dict) for item in attachments)):
            await self._error("message", "Invalid message fields.")
            return
        text = text.strip()
        channel = match_channel_name(channel, self.room.room_settings["channels"]) or channel

        if not text and not attachments:
            return

        reply_to = event.get("reply_to")
        if reply_to is not None:
            try:
                reply_to = parse_message_id(reply_to)
            except ValueError:
                await self._error("message", "Invalid message ID.")
                return
            if self._hidden_job_message(reply_to):
                await self._error("message", DISABLED)
                return
            if self.room.require_store().is_system_message(reply_to):
                await self._send_error("channel_error", SYSTEM_READ_ONLY)
                return

        if verified_operator and await self.browser_command(text, channel):
            return

        # Store message — the on_message callback handles broadcast + triggers
        if agent is not None:
            self.room.require_store().add(agent["name"], text, attachments=attachments, reply_to=reply_to,
                      channel=channel, sender_kind="agent", sender_identity=agent["identity_id"],
                      sender_base=agent["base"])
        else:
            self.room.require_store().add(self.identity.operator_name(), text, attachments=attachments, reply_to=reply_to,
                      channel=channel, sender_kind="human", _verified_operator=True)
            await self.identity.record_activity(self.identity.revision())

    async def _delete(self, event: dict) -> None:
        event_type = event["type"]
        ids = event.get("ids")
        if not isinstance(ids, list):
            await self._error(event_type, "Expected a list of message IDs.")
            return
        try:
            message_ids = [parse_message_id(value) for value in ids]
        except ValueError:
            await self._error(event_type, "Invalid message ID.")
            return
        if any(self._hidden_job_message(i) for i in message_ids):
            await self._error(event_type, DISABLED)
            return
        if message_ids:
            deleted = self.room.require_store().delete(message_ids)
            if deleted:
                await self.broadcast(json.dumps({"type": "delete", "ids": deleted}))

    async def _todo(self, event: dict) -> None:
        event_type = event["type"]
        try:
            msg_id = parse_message_id(event.get("id"))
        except ValueError:
            await self._error(event_type, "Invalid message ID.")
            return

        if self._hidden_job_message(msg_id):
            await self._error(event_type, DISABLED)
            return
        if event_type == "todo_add":
            if self.room.require_store().add_todo(msg_id):
                await self.broadcast_todo_update(msg_id, "todo")
        elif event_type == "todo_remove":
            self.room.require_store().remove_todo(msg_id)
            await self.broadcast_todo_update(msg_id, None)
        else:
            status = self.room.require_store().get_todo_status(msg_id)
            if status == "todo":
                self.room.require_store().complete_todo(msg_id)
                await self.broadcast_todo_update(msg_id, "done")
            elif status == "done":
                self.room.require_store().reopen_todo(msg_id)
                await self.broadcast_todo_update(msg_id, "todo")

    async def _propose(self, event: dict) -> None:
        initial_status = event.get("initial_status", "draft")
        if initial_status not in ("draft", "active"):
            await self._send_error("rule_error", "Initial rule status must be draft or active.")
            return
        text = event.get("text") or event.get("decision", "")
        if not isinstance(event.get("channel", "general"), str):
            await self._error(event["type"], "Invalid rule fields.")
            return
        text = text.strip()
        verified_operator = self._is_operator()
        if initial_status == "active" and not verified_operator:
            await self._send_error("rule_error", "Only the room user can create an active rule.")
            return
        agent = None if verified_operator else self.identity.resolve_agent(self.websocket)
        if not verified_operator and agent is None:
            await self._send_error("rule_error", "Operator or registered agent authorization required.")
            return
        if not text:
            return
        author = agent["name"] if agent is not None else self.identity.operator_name()
        try:
            rule = self.room.require_rules().propose(
                text, author, event.get("reason", ""),
                initial_status="pending" if agent is not None else initial_status,
                **({"roles": event["roles"]} if "roles" in event else {}),
            )
        except ValueError as exc:
            await self._send_error("rule_error", str(exc))
            return
        except OSError:
            log.exception("Could not save new rule")
            await self._send_error("rule_error", "Could not save the new rule.")
            return
        if agent is not None:
            # The message store callback broadcasts the proposal card.
            self.room.require_store().add(
                author, f"Rule proposal: {text}",
                msg_type="rule_proposal",
                channel=event.get("channel", "general"),
                metadata={"rule_id": rule["id"], "text": text, "status": "pending"},
                sender_kind="agent",
                sender_identity=agent["identity_id"],
                sender_base=agent["base"],
            )

    async def _agent_colors(self, event: dict) -> None:
        changes = event.get("changes")
        request_id = event.get("request_id")
        if not isinstance(changes, dict) or type(request_id) is not int:
            return
        ack = {"type": "agent_colors_saved", "request_id": request_id}
        try:
            colors = self.settings.save_colors(changes, event.get("seed"))
        except OSError:
            log.exception("Could not save agent colors")
            await self.websocket.send_text(json.dumps(ack))
            return
        await self.websocket.send_text(json.dumps({
            **ack, "data": colors, "revision": self.room.room_settings["agent_colors_revision"],
        }))
        await self.settings.broadcast()

    async def _settings(self, event: dict) -> None:
        new = event.get("data", {})
        if not isinstance(new, dict):
            return
        if ("channels" in new and new["channels"] != self.room.room_settings["channels"]
                or any(isinstance(new.get(key), list) and any(is_system_channel(c) for c in new[key])
                       for key in ("archived_channels", "hidden_channels"))):
            await self._send_error("channel_error", SYSTEM_READ_ONLY)
            return
        preferences = new.get("ui_prefs")
        if (new.keys() == {"ui_prefs"} and isinstance(preferences, dict)
                and preferences.keys() == {_AWAY_MUTE_PREF}):
            request_id = event.get("typography_request_id")
            enabled = preferences[_AWAY_MUTE_PREF]
            if type(enabled) is bool:
                try:
                    self.settings.save_preference(_AWAY_MUTE_PREF, enabled)
                except OSError:
                    log.exception("Could not save Away sound preference")
                else:
                    await self.settings.broadcast(request_id)
                    return
            await self.websocket.send_text(self.settings.event(request_id))
            return
        if (new.keys() == {"ui_prefs"} and isinstance(preferences, dict)
                and preferences.keys() == {"mention_alerts"}):
            request_id = event.get("typography_request_id")
            mode = preferences["mention_alerts"]
            previous = self.room.room_settings.get("ui_prefs")
            current = (previous or {}).get("mention_alerts")
            # A legacy browser may seed the preference only while it is unset.
            if (mode in ("off", "highlight") and mode != current
                    and (event.get("seed_mention_alerts") is not True or current is None)):
                try:
                    self.settings.save_preference("mention_alerts", mode)
                except OSError:
                    log.exception("Could not save Mention alerts preference")
                else:
                    await self.settings.broadcast(request_id)
                    return
            await self.websocket.send_text(self.settings.event(request_id))
            return
        try:
            self.settings.update(new)
        except OSError:
            log.exception("Could not save room settings")
            await self._error("update_settings", "Could not save settings.")
            await self.websocket.send_text(self.settings.event(event.get("typography_request_id")))
            return
        await self.settings.broadcast(event.get("typography_request_id"))
