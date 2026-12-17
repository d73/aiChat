"""Dispatch persisted chat messages and execute room slash commands."""

import asyncio
from functools import partial
import re
import weakref

from aichat.common.channel_names import is_system_channel
from aichat.server import agent_status

_SESSION_DRAFT = re.compile(r"```session\s*\n(.*?)\n```", re.DOTALL)


class MessageDispatcher:
    def __init__(
        self,
        *,
        get_loop,
        get_store,
        get_router,
        get_registry,
        get_agents,
        get_agent_config,
        list_active_jobs,
        allowed_wake_target,
        broadcast,
        broadcast_clear,
        broadcast_status,
        record_activity,
        store_session_draft,
        logger,
        quota_pause=lambda _identity: None,
    ):
        self._get_loop = get_loop
        self._get_store = get_store
        self._get_router = get_router
        self._get_registry = get_registry
        self._get_agents = get_agents
        self._get_agent_config = get_agent_config
        self._list_active_jobs = list_active_jobs
        self._allowed_wake_target = allowed_wake_target
        self._broadcast = broadcast
        self._broadcast_clear = broadcast_clear
        self._broadcast_status = broadcast_status
        self._record_activity = record_activity
        self._store_session_draft = store_session_draft
        self._logger = logger
        self._quota_pause = quota_pause

        # Only an explicit OK reply from the requested agent in the same channel
        # satisfies a ping scoped to this message ID.
        self.pending_pings: dict[int, tuple[str, set[str]]] = {}
        self._ping_tasks: set[asyncio.Task] = set()

    async def handle_browser_command(self, text: str, channel: str) -> bool:
        """Handle browser-only slash commands before storing a chat message."""
        if not text.startswith("/"):
            return False
        command = text.split()[0].lower()
        if command == "/clear":
            self._get_store().clear(channel=channel)
            await self._broadcast_clear(channel)
        elif command == "/continue":
            self._get_router().continue_routing(channel)
            self._get_store().add("system", "Resuming agent conversation...", msg_type="system", channel=channel)
            await self._broadcast_status()
        else:
            return False
        return True

    def on_store_message(self, msg: dict):
        """Called from any thread when a message is added to the store."""
        event_loop = self._get_loop()
        if event_loop is None:
            return
        message_id = msg.get("id")
        if not event_loop.is_running():
            self._dispatch_skipped(message_id)
            return
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is event_loop:
            self._start_dispatch(msg)
            return

        def start():
            dropped.detach()
            self._start_dispatch(msg)

        # close() discards callbacks accepted between stop() and the end of
        # the loop's last iteration. Report disposal without retaining msg.
        dropped = weakref.finalize(start, self._dispatch_skipped, message_id)
        try:
            event_loop.call_soon_threadsafe(start)
        except RuntimeError:
            dropped()
            if not event_loop.is_closed():
                raise

    def _dispatch_skipped(self, message_id):
        self._logger.warning("Web loop unavailable, dispatch skipped for message %s", message_id)

    def _start_dispatch(self, msg: dict):
        task = asyncio.create_task(self.dispatch(msg))
        task.add_done_callback(partial(self._log_dispatch_result, msg.get("id")))

    def _log_dispatch_result(self, message_id, future):
        if future.cancelled():
            self._logger.warning("Dispatch cancelled for message %s", message_id)
            return
        try:
            future.result()
        except Exception as exc:
            self._logger.error("Message %s dispatch failed (%s)", message_id, type(exc).__name__)

    def record_ping_reply(self, msg: dict):
        reply_to = msg.get("reply_to")
        if type(reply_to) is not int:
            return
        pending = self.pending_pings.get(reply_to)
        if not pending or msg.get("type", "chat") != "chat" or msg.get("sender_kind") != "agent":
            return
        channel, targets = pending
        if msg.get("channel", "general") == channel and msg.get("text", "").strip() == "OK":
            targets.discard(msg.get("sender", "").lower())

    async def ping_timeout(self, message_id: int, delay: float = 30):
        try:
            await asyncio.sleep(delay)
            pending = self.pending_pings.pop(message_id, None)
            if pending:
                channel, targets = pending
                store = self._get_store()
                for target in sorted(targets):
                    store.add(
                        "system", f"{target} is not available (no reply within 30 seconds).",
                        msg_type="system", channel=channel, reply_to=message_id,
                    )
        finally:
            self.pending_pings.pop(message_id, None)

    async def _handle_status_command(self, msg: dict):
        from aichat.server import mcp_bridge

        store = self._get_store()
        registry = self._get_registry()
        agents = self._get_agents()

        channel = msg["channel"]
        reply_to = msg["id"]
        uid = f"status:{msg['uid']}"
        if store.get_by_uid(uid) is not None:
            return

        roster = registry.get_all() if registry else None
        targets = agent_status.resolve_targets(msg["text"], roster, self._get_agent_config())
        presence = mcp_bridge.capture_status_presence(targets)
        if roster is not None:
            for name in targets:
                if roster.get(name, {}).get("state") == "pending":
                    presence[name] = mcp_bridge.StatusPresence(online=presence[name].online)

        # Use the same Job header visibility as the Jobs board. Thread messages
        # can have a bound recipient and are never read by the status formatter.
        visible_jobs = self._list_active_jobs() if targets else []
        quota_pauses = {
            name: self._quota_pause(info["identity_id"])
            for name, info in (roster or {}).items() if name in targets
        }
        text, followups = agent_status.build_snapshot(
            targets, presence, visible_jobs, channel, quota_pauses=quota_pauses,
            managed={name: mcp_bridge.managed_status(name) for name in targets},
        )
        store.add("system", text or agent_status.USAGE, msg_type="system", channel=channel,
                  reply_to=reply_to, uid=uid, metadata={"agent_status": True})
        prompt = (
            f"[aiChat /status] Reply with one line about your current work item or "
            f"'Blocked on <specific issue>'. Use chat_send in #{channel} with reply_to={reply_to}. "
            "Do not tag anyone or update the channel summary."
        )
        for name in followups:
            if not agents.is_available(name):
                continue
            identity = (roster or {}).get(name, {}).get("identity_id")
            try:
                await agents.trigger(name, channel=channel, prompt=prompt, identity_id=identity)
            except OSError:
                self._logger.exception("Failed to queue status follow-up for %s in #%s", name, channel)

    async def dispatch(self, msg: dict):
        """Broadcast message to web clients + check for @mention triggers."""
        text = msg.get("text", "")
        msg_type = msg.get("type", "chat")
        sender = msg.get("sender", "")
        channel = msg.get("channel", "general")
        sender_kind = msg.get("sender_kind")
        sender_identity = msg.get("sender_identity")
        sender_is_agent = sender_kind == "agent"
        if is_system_channel(channel) or sender_kind not in ("human", "agent"):
            await self._broadcast(msg)
            return

        if sender_is_agent and sender_identity and msg_type == "chat":
            if history := getattr(getattr(self._get_agents(), "mentions", None), "history", None):
                history.reply(sender_identity, channel, msg.get("id"))
        self.record_ping_reply(msg)

        await self._record_activity(msg, channel, msg_type, sender, sender_is_agent)
        if msg_type == "chat" and agent_status.STATUS_COMMAND.match(text):
            await self._broadcast(msg)
            await self._handle_status_command(msg)
            return
        store = self._get_store()
        if sender_is_agent and msg_type == "chat" and msg.get("reply_to") is not None:
            parent = store.get_by_id(msg["reply_to"])
            if (parent and parent.get("type") == "chat" and parent.get("channel") == channel
                    and agent_status.STATUS_COMMAND.match(parent["text"])):
                await self._broadcast(msg)
                return
        # Strip @mentions before checking for /continue and durable mention delivery.
        stripped = re.sub(r"@[\w-]+\s*", "", text).strip().lower()
        cmd_word = stripped.split()[0] if stripped else ""
        draft_match = _SESSION_DRAFT.search(text) if sender_is_agent else None
        is_hidden_session_request = msg_type == "session_request"

        is_agent_continue = stripped == "/continue" and sender_is_agent
        suppress_broadcast = (
            is_hidden_session_request
            or draft_match is not None
            or is_agent_continue
        )

        if not suppress_broadcast:
            await self._broadcast(msg)

        # Silently remove persisted messages that are hidden from the timeline.
        # It was never broadcast to WebSocket clients, so no delete event needed.
        if suppress_broadcast and msg.get("id"):
            store.delete([msg["id"]])

        # Summary cards are channel history, not new requests to their mentions.
        if msg_type == "summary":
            return

        # Check for slash commands — use stripped text (sans @mentions)
        if stripped == "/continue":
            if sender_is_agent:
                store.add("system", f"Loop guard: only humans can /continue. {sender} tried to self-resume.", channel=channel)
                return
            self._get_router().continue_routing(channel)
            store.add("system", f"Routing resumed by {sender}.", channel=channel)
            await self._broadcast_status()
            return

        if draft_match:
            self._store_session_draft(text, channel, sender, draft_match.group(1))

        router = self._get_router()
        registry = self._get_registry()
        agents = self._get_agents()
        raw_targets = router.get_targets(text, channel, sender_is_agent=sender_is_agent)
        # Resolve base family names to actual registered instances
        # e.g. 'claude' → 'claude-prime' when slot-1 was renamed
        targets = []
        for t in raw_targets:
            if registry:
                targets.extend(registry.resolve_to_instances(t))
            else:
                targets.append(t)
        targets = list(dict.fromkeys(targets))  # dedupe, preserve order
        decision_author_id = (msg.get("metadata") or {}).get("decision_author_identity")
        if decision_author_id and registry:
            author = registry.get_active_instance_by_identity(decision_author_id)
            targets = [author["name"]] if author else []

        if re.match(r"^\s*/ping(?:\s|$)", text, re.IGNORECASE) and not sender_is_agent:
            if not targets:
                store.add("system", "No available ping targets. Use /ping for all agents or /ping @agent for one.",
                          msg_type="system", channel=channel, reply_to=msg.get("id"))
                return
            if msg.get("id") is not None:
                self.pending_pings[msg["id"]] = (channel, {t.lower() for t in targets})
                task = asyncio.create_task(self.ping_timeout(msg["id"]))
                self._ping_tasks.add(task)
                task.add_done_callback(self._ping_tasks.discard)

        if router.is_paused(channel):
            # Only emit the loop guard notice once per pause
            if not router.is_guard_emitted(channel):
                router.set_guard_emitted(channel)
                store.add(
                    "system",
                    f"Loop guard: {router.max_hops} agent-to-agent hops reached. "
                    "Type /continue to resume.",
                    channel=channel
                )
            return

        # Build a readable message string for the wake prompt
        chat_msg = f"{sender}: {text}" if text else ""
        custom_prompt = text if is_hidden_session_request else ""

        # Session turn guard: if a session is active on this channel and the sender
        # is an agent, only allow triggering the agent whose turn it is.
        # Human @mentions are always allowed (the session engine handles pausing).
        allowed = self._allowed_wake_target(channel) if sender_is_agent else None
        target_identity = decision_author_id or (allowed[1] if allowed else None)
        mention_id = (
            msg.get("id")
            if not sender_is_agent and msg_type == "chat" and not decision_author_id
            and not cmd_word.startswith("/") and router.parse_mentions(text)
            else None
        )

        from aichat.server import mcp_bridge
        for target in targets:
            # Skip pending instances — they haven't been named/claimed yet
            inst = None
            if registry:
                inst = registry.get_instance(target)
                if inst and inst.get("state") == "pending":
                    continue
                if inst and inst["identity_id"] == sender_identity:
                    continue
                if target_identity and (not inst or inst["identity_id"] != target_identity):
                    continue
            # Session guard: suppress out-of-turn agent triggers
            if allowed is not None and target != allowed[0]:
                continue
            wake = {"identity_id": target_identity} if target_identity else {}
            if inst and mention_id is not None:
                wake = {"identity_id": inst["identity_id"], "mention_id": mention_id}
            available = agents.is_available(target)
            if (inst and (mention_id is not None or (sender_is_agent and msg_type == "chat"
                    and not decision_author_id and router.parse_mentions(text))) and msg.get("id") is not None):
                identity = inst["identity_id"]
                wake.update(identity_id=identity, receipt=agents.mentions.history.sent(
                    identity, channel, msg["id"], human=not sender_is_agent,
                    source=msg.get("uid", ""), pending=available,
                ))
            if not available:
                continue
            try:
                await agents.trigger(target, message=chat_msg, channel=channel, prompt=custom_prompt, **wake)
            except OSError:
                self._logger.exception("Failed to queue wake for %s in #%s", target, channel)
                store.add("system", f"Could not queue a wake for @{target}.",
                          msg_type="system", channel=channel, reply_to=msg.get("id"))
                continue
            if not mcp_bridge.is_online(target):
                store.add("system", f"{target} appears offline — message queued.", msg_type="system", channel=channel)
