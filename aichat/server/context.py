"""Per-application state shared by HTTP, WebSocket and MCP handlers."""
from __future__ import annotations
from dataclasses import dataclass, field
import asyncio
import threading
from typing import TYPE_CHECKING, Callable
from fastapi import FastAPI, WebSocket
from aichat.mail import away
if TYPE_CHECKING:
    from aichat.server.store import MessageStore
    from aichat.server.rules import RuleStore
    from aichat.server.summaries import SummaryStore
    from aichat.jobs.jobs import JobStore
    from aichat.jobs.job_watchdog import JobWatchdog
    from aichat.server.schedules import ScheduleStore
    from aichat.server.router import Router
    from aichat.server.agents import AgentTrigger
    from aichat.server.registry import RuntimeRegistry
    from aichat.sessions.session_store import SessionStore
    from aichat.sessions.session_engine import SessionEngine


@dataclass(eq=False, repr=False)
class AppContext:
    app: FastAPI = field(default_factory=lambda: FastAPI(title="aiChat"))
    _routing_refresh_lock: threading.Lock = field(default_factory=threading.Lock)
    room_settings: dict = field(init=False)
    _away_state: away.AwayState = field(init=False)
    _event_loop: asyncio.AbstractEventLoop | None = None
    _shutdown_hook: Callable | None = None
    store: MessageStore | None = None
    rules: RuleStore | None = None
    summaries: SummaryStore | None = None
    jobs: JobStore | None = None
    job_watchdog: JobWatchdog | None = None
    schedules: ScheduleStore | None = None
    router: Router | None = None
    agents: AgentTrigger | None = None
    registry: RuntimeRegistry | None = None
    session_store: SessionStore | None = None
    session_engine: SessionEngine | None = None
    config: dict = field(default_factory=dict)
    ws_clients: set[WebSocket] = field(default_factory=set)
    session_token: str = ""
    _loaded_pill_order_names: dict[str, str] = field(default_factory=dict)
    agent_hats: dict[str, str] = field(default_factory=dict)  # { agent_name: svg_string }
    _last_active_channel: str = "general"  # last channel any message was sent in
    _agent_last_channel: dict[str, str] = field(default_factory=dict)

    def require_store(self) -> MessageStore:
        if self.store is None:
            raise RuntimeError("MessageStore is unavailable before configuration")
        return self.store

    def require_jobs(self) -> JobStore:
        if self.jobs is None:
            raise RuntimeError("JobStore is unavailable before configuration")
        return self.jobs

    def require_rules(self) -> RuleStore:
        if self.rules is None:
            raise RuntimeError("RuleStore is unavailable before configuration")
        return self.rules

    def require_registry(self) -> RuntimeRegistry:
        if self.registry is None:
            raise RuntimeError("RuntimeRegistry is unavailable before configuration")
        return self.registry

    def require_agents(self) -> AgentTrigger:
        if self.agents is None:
            raise RuntimeError("AgentTrigger is unavailable before configuration")
        return self.agents

    def require_router(self) -> Router:
        if self.router is None:
            raise RuntimeError("Router is unavailable before configuration")
        return self.router

    def require_schedules(self) -> ScheduleStore:
        if self.schedules is None:
            raise RuntimeError("ScheduleStore is unavailable before configuration")
        return self.schedules

    def require_job_watchdog(self) -> JobWatchdog:
        if self.job_watchdog is None:
            raise RuntimeError("JobWatchdog is unavailable before configuration")
        return self.job_watchdog
