"""Browser WebSocket connection handling, snapshots, and broadcast delivery."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
import json
from aichat.server.job_capability import timeline, job_payload
import logging
from typing import TYPE_CHECKING

from fastapi import WebSocket, WebSocketDisconnect

from aichat.common.channel_names import match_channel_name
from aichat.server.security import is_local_client, origin_allowed, request_host_allowed, token_matches

if TYPE_CHECKING:
    from aichat.jobs.read_gateway import JobReads
    from aichat.server.agents import AgentTrigger
    from aichat.server.registry import RuntimeRegistry
    from aichat.server.router import Router
    from aichat.server.rules import RuleStore
    from aichat.server.schedules import ScheduleStore
    from aichat.server.store import MessageStore

log = logging.getLogger(__name__)

_WS_SEND_TIMEOUT = 5
_WS_MAX_PENDING = 64


class WebSocketSendTimeout(TimeoutError):
    pass


class WebSocketTransport:
    def __init__(self, get_clients: Callable[[], set[WebSocket]]):
        self._get_clients = get_clients
        self._writers: dict[WebSocket, tuple[deque[str], asyncio.Task[None]]] = {}

    async def send_frame(self, client: WebSocket, payload: str) -> None:
        try:
            async with asyncio.timeout(_WS_SEND_TIMEOUT):
                await client.send_text(payload)
        except TimeoutError as exc:
            raise WebSocketSendTimeout from exc

    async def _close_slow_websocket(self, client: WebSocket) -> None:
        try:
            async with asyncio.timeout(_WS_SEND_TIMEOUT):
                await client.close(code=1013, reason="WebSocket send backlog")
        except (TimeoutError, WebSocketDisconnect, OSError, RuntimeError):
            pass

    async def _write_ws_frames(self, client: WebSocket, pending: deque[str]) -> None:
        try:
            while pending and client in self._get_clients():
                await self.send_frame(client, pending.popleft())
        except WebSocketSendTimeout:
            self._get_clients().discard(client)
            await self._close_slow_websocket(client)
        except Exception:
            self._get_clients().discard(client)
        finally:
            self._writers.pop(client, None)

    async def broadcast(self, raw_json: str) -> None:
        """Queue an ordered broadcast independently for each connected client."""
        for client in tuple(self._get_clients()):
            writer = self._writers.get(client)
            if writer is None:
                pending = deque([raw_json])
                self._writers[client] = (pending, asyncio.create_task(self._write_ws_frames(client, pending)))
                continue
            pending, task = writer
            if len(pending) >= _WS_MAX_PENDING:
                self._get_clients().discard(client)
                self._writers.pop(client)
                task.cancel()
                asyncio.create_task(self._close_slow_websocket(client))
            else:
                pending.append(raw_json)
        await asyncio.sleep(0)

    @asynccontextmanager
    async def connection(
        self,
        websocket: WebSocket,
        *,
        session_token: str,
        port: int,
    ) -> AsyncIterator[bool]:
        """Authorize the socket and manage its lifetime around the receive loop."""
        token = websocket.query_params.get("token", "")
        origins = websocket.headers.getlist("origin")
        if (
            not request_host_allowed(websocket.headers, port)
            or (origins and (len(origins) != 1 or not origin_allowed(origins[0], port)))
            or not is_local_client(websocket.client.host if websocket.client else "")
            or not token_matches(token, session_token)
        ):
            # Must accept before closing so the browser receives the close frame.
            # Code 4003 triggers an auto-reload in the client to pick up the new token.
            await websocket.accept()
            await websocket.close(code=4003, reason="forbidden: invalid session token")
            yield False
            return

        await websocket.accept()
        self._get_clients().add(websocket)
        try:
            yield True
        except WebSocketSendTimeout:
            self._get_clients().discard(websocket)
            await self._close_slow_websocket(websocket)
        except WebSocketDisconnect:
            pass
        except Exception:
            log.exception("WebSocket error")
        finally:
            self._get_clients().discard(websocket)
            writer = self._writers.pop(websocket, None)
            if writer:
                writer[1].cancel()

    async def initialize(
        self,
        websocket: WebSocket,
        *,
        store: MessageStore,
        settings_payload: Callable[[], dict],
        delivery_events: Callable[[], Iterable[dict]],
        registry: RuntimeRegistry | None,
        config: dict,
        rules: RuleStore,
        agent_hats: dict,
        job_reads: JobReads | None,
        schedules: ScheduleStore,
        room_settings: dict,
        broadcast_status: Callable[[], Awaitable[None]],
    ) -> None:
        await self.send_frame(websocket, json.dumps({"type": "log_status", "data": store.log_status()}))

        # Send settings
        await self.send_frame(websocket, json.dumps({"type": "settings", "data": settings_payload()}))
        for event in delivery_events():
            await self.send_frame(websocket, json.dumps(event))

        # Send registered instances (used for pills/mentions)
        agent_cfg = registry.get_agent_config() if registry else {}
        await self.send_frame(websocket, json.dumps({"type": "agents", "data": agent_cfg}))

        # Send base agent colors (used for message coloring, no pills)
        base_colors = {}
        for name, cfg in config.get("agents", {}).items():
            base_colors[name] = {"color": cfg.get("color", "#888"), "label": cfg.get("label", name)}
        await self.send_frame(websocket, json.dumps({"type": "base_colors", "data": base_colors}))

        enabled = room_settings.get("jobs_enabled", True)
        todos = store.get_todos()
        summaries = store.get_todo_summaries()
        if not enabled:
            todos = {i: state for i, state in todos.items() if not job_payload(store.get_by_id(i))}
            summaries = {i: row for i, row in summaries.items() if i in todos}

        # Send todos {msg_id: status}
        # "data" keeps the {id: status} shape older clients expect; "messages" carries the
        # pinned messages' text/sender/time/channel so the panel doesn't depend on the DOM
        # (messages outside the loaded history window aren't rendered there).
        await self.send_frame(websocket, json.dumps({
            "type": "todos", "data": todos, "messages": summaries,
        }))

        # Send rules
        await self.send_frame(websocket, json.dumps({"type": "rules", "data": rules.list_all()}))

        # Send hats
        await self.send_frame(websocket, json.dumps({"type": "hats", "data": agent_hats}))

        if enabled and job_reads is not None:
            await self.send_frame(websocket, json.dumps({"type": "jobs", "data": job_reads.list_jobs("", "")}))

        # Send schedules
        await self.send_frame(websocket, json.dumps({"type": "schedules", "data": schedules.list_all()}))

        # Send pending instances (so late-connecting browsers still see the naming lightbox)
        if registry:
            for inst in registry.get_all().values():
                if inst.get("state") == "pending":
                    await self.send_frame(websocket, json.dumps({
                        "type": "pending_instance",
                        "name": inst["name"],
                        "base": inst.get("base", ""),
                        "label": inst.get("label", inst["name"]),
                        "color": inst.get("color", "#888"),
                    }))

        # Send history (per channel based on history_limit)
        limit_val = room_settings.get("history_limit", 50)
        count = 10000 if limit_val == "all" else int(limit_val)

        history = []
        has_more = {}
        for ch in room_settings["channels"]:
            recent = store.get_recent(count, channel=ch)
            history.extend(timeline(recent, enabled))
            # More exists if the channel holds more messages than were just sent.
            has_more[ch] = store.count_channel(ch) > len(recent)

        # Sort history by timestamp to interleave messages from different channels correctly
        history.sort(key=lambda m: m.get("timestamp", 0))

        # Saved messages have their own boundary; presence updates can arrive at
        # any time and must never make old history look like new chat.
        for offset in range(0, len(history), 100):
            await self.send_frame(websocket, json.dumps({
                "type": "history", "messages": history[offset:offset + 100],
            }))
            await asyncio.sleep(0)
        await self.send_frame(websocket, json.dumps({"type": "history_complete", "has_more": has_more}))

        # Send status
        await broadcast_status()

    async def load_earlier(
        self, websocket: WebSocket, event: dict, store: MessageStore, room_settings: dict,
    ) -> None:
        # Page older messages for one channel: {channel, before_id, limit}.
        channel = match_channel_name(event.get("channel"), room_settings["channels"])
        try:
            before_id = int(event.get("before_id", ""))
            limit = max(1, min(int(event.get("limit") or 50), 200))
        except (TypeError, ValueError, OverflowError):
            return
        if channel is None:
            return
        older, more = store.get_before(before_id, limit, channel=channel)
        await self.send_frame(websocket, json.dumps({
            "type": "history_earlier", "channel": channel, "messages": timeline(older, room_settings.get("jobs_enabled", True)), "has_more": more,
        }))

    async def broadcast_status(self, agents: AgentTrigger, router: Router, room_settings: dict) -> None:
        status = agents.get_status()
        channels = room_settings.get("channels", ["general"])
        status["paused"] = any(router.is_paused(channel) for channel in channels)
        await self.broadcast(json.dumps({"type": "status", "data": status}))

    async def broadcast_typing(self, agent_name: str, is_typing: bool) -> None:
        await self.broadcast(json.dumps({"type": "typing", "agent": agent_name, "active": is_typing}))

    async def broadcast_agents(self, registry: RuntimeRegistry | None) -> None:
        """Send updated agent config to all WebSocket clients."""
        agent_cfg = registry.get_agent_config() if registry else {}
        await self.broadcast(json.dumps({"type": "agents", "data": agent_cfg}))
