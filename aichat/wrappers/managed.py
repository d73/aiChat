"""TermGrid v1 client. Only protocol snapshots can establish readiness."""
import os
import secrets
import time

from aichat.common.pty_bridge import BridgeClient, send_frame, receive_frame
from aichat.common.activity_labels import WAITING_FOR_APPROVAL, WORKING_ACTIVITY_LABELS


class Managed:
    def __init__(self, client):
        self.client = client
        self.state = {}
        self.observed = 0

    def exchange(self, kind, **fields):
        with self.client.lock:
            connection = self.client.socket
            if connection is None:
                raise ConnectionError("managed channel closed")
            try:
                connection.settimeout(5)
                send_frame(connection, {"version": 1, "type": kind, **fields})
                response = receive_frame(connection)
                if (not isinstance(response, dict) or response.get("type") != "managed"
                        or response.get("version") != 1 or not response.get("generation")
                        or type(response.get("revision")) is not int or self.state and (
                            response["generation"] != self.state["generation"]
                            or response["revision"] < self.state["revision"])):
                    raise ConnectionError("invalid runtime snapshot")
            except (OSError, ValueError, EOFError, KeyError, TypeError) as exc:
                # A late response after timeout could acknowledge the next command.
                self.observed = float("-inf")
                self.client.socket = None
                connection.close()
                raise ConnectionError("managed exchange failed") from exc
            self.state = response
            self.observed = time.monotonic()
            return response

    def __call__(self):
        if time.monotonic() - self.observed > 3 or self.state.get("state") not in ("idle", "working"):
            return None
        return self.state["busy"]

    def input_ready(self):
        return self() is False and self.state.get("ready") is True

    def needs_input(self):
        return bool(self.state.get("needsInput") or self.state.get("incident"))

    def label(self):
        active = self()
        if active is None:
            return "Status unavailable"
        if self.state.get("incident") == "reconcile":
            return "Check prior work"
        if self.state.get("incident"):
            return "Sign-in required" if self.state["incident"] == "auth" else "Rate-Limited"
        if self.needs_input():
            if self.state.get("activity") == "waiting_for_approval":
                return WAITING_FOR_APPROVAL
            return "Blocked on You"
        if not active:
            return "Idle"
        activity = self.state.get("activity")
        if isinstance(activity, str):
            return WORKING_ACTIVITY_LABELS.get(activity, "Working")
        return "Working"

    def pending(self):
        state = self.state
        if state.get("request") and self() is True:
            return dict(state["request"], generation=state["generation"])
        return None

    def _command(self, kind, state, *, delivery_id=None, **fields):
        return self.exchange(kind, generation=state["generation"], revision=state["revision"],
                             id=delivery_id or secrets.token_hex(16), **fields)["result"]

    def resolve(self, answer):
        state = self.state
        if (isinstance(answer, dict) and state.get("generation") == answer.get("generation")
                and state.get("request", {}).get("id") == answer.get("request")):
            return self._command("managed_answer", state, request=answer["request"],
                                 answer=answer["answer"]) == "queued"
        return False

    def chat_ready(self):
        return self.input_ready() or (self() is True and self.state.get("chatReady") is True)

    def submit(self, prompt, *, delivery_id=None):
        direct = bool(delivery_id)
        state = self.state
        if not self.input_ready() and not (direct and self.chat_ready()):
            return False
        action = "chat" if direct and "chatReady" in state else "send"
        result = self._command("managed_send", state, action=action, text=prompt, delivery_id=delivery_id)
        if action == "chat" and result == "duplicate":
            return True
        if result in ("stale", "busy", "full"):
            return False
        if result != "queued":
            raise RuntimeError("managed dispatch was not accepted")
        return True


def run_managed(proxy, start_watcher, set_activity_checker, get_identity_id, room_port):
    client = BridgeClient(int(os.environ["TERMGRID_BRIDGE_PORT"]), os.environ["TERMGRID_BRIDGE_TOKEN"])
    runtime = Managed(client)
    try:
        identity = get_identity_id()
        if not identity:
            raise ValueError("Managed sessions require an active registration")
        runtime.exchange("managed_start", proxy=proxy, identity=f"{room_port}/{identity}")
        set_activity_checker(runtime)
        start_watcher(runtime.submit)
        while runtime.state["state"] != "offline" and get_identity_id() == identity:
            time.sleep(.25)
            try:
                runtime.exchange("managed_snapshot")
            except (ConnectionError, OSError):
                if not runtime.state.get("generation"):
                    raise
                return
    finally:
        set_activity_checker(None)
        with client.lock:
            client.close()
