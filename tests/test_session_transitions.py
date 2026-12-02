"""Characterize phase changes through the engine's message callback."""

import ast
import sys
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from dchatroom.server.registry import RuntimeRegistry
from dchatroom.sessions.session_engine import SessionEngine
from dchatroom.sessions.session_store import SessionStore
from dchatroom.server.store import MessageStore


class SessionTransitionTests(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        registry = RuntimeRegistry(data_dir=str(self.root))
        registry.seed({"codex": {}})
        self.worker = registry.register("codex", requested_name="reviewer")
        self.sessions = SessionStore(str(self.root / "runs.json"))
        self.messages = MessageStore(str(self.root / "messages.jsonl"))
        self.events = []
        self.timers = []
        self.sessions.on_change(self.record_session_event)
        self.messages.on_message(self.record_message_event)
        trigger = Mock()
        trigger.trigger_sync.side_effect = lambda name, **kwargs: self.events.append(
            ("wake", name, kwargs["identity_id"])
        )
        self.engine = SessionEngine(self.sessions, self.messages, trigger, registry)
        self.enterContext(patch("dchatroom.sessions.session_engine.threading.Timer", self.defer))

    def defer(self, delay: float, callback: Callable, args: tuple[dict, int]) -> Mock:
        return Mock(start=lambda: self.timers.append(lambda: callback(*args)))

    def record_session_event(self, action: str, session: dict) -> None:
        self.events.append((action, session["state"], session["current_phase"], session["current_turn"]))

    def record_message_event(self, message: dict) -> None:
        self.events.append((message["type"], message["text"]))

    def start_session(self, channel: str, *, final_phase_is_output: bool) -> dict:
        self.sessions.save_custom_template({
            "id": "phase-transition",
            "name": "Phase transition",
            "roles": ["author", "reviewer"],
            "phases": [
                {"name": "Draft", "participants": ["author"], "is_output": not final_phase_is_output},
                {"name": "Review", "participants": ["reviewer"], "is_output": final_phase_is_output},
            ],
        })
        session = self.engine.start_session(
            "phase-transition", channel, {"author": "Human", "reviewer": "reviewer"}, "Human"
        )
        assert session is not None
        return session

    def test_phase_transition_commits_before_banner_and_wake(self) -> None:
        session = self.start_session("general", final_phase_is_output=True)
        self.events.clear()
        first = self.messages.add("Human", "Draft", channel="general", sender_kind="human")
        self.messages.add("Human", "Another draft", channel="general", sender_kind="human")
        self.assertEqual(self.events, [("chat", "Draft"), ("chat", "Another draft")])

        self.timers.pop(0)()
        self.timers.pop(0)()
        self.assertEqual(self.events, [
            ("chat", "Draft"),
            ("chat", "Another draft"),
            ("update", "active", 1, 0),
            ("session_phase", "Phase: Review"),
            ("update", "waiting", 1, 0),
            ("wake", "reviewer", self.worker["identity_id"]),
        ])
        banner = self.messages.get_recent(1, channel="general")[0]
        self.assertEqual(banner["metadata"], {
            "session_id": session["id"], "phase": 1, "phase_name": "Review",
        })
        restored = SessionStore(str(self.root / "runs.json")).get(session["id"])
        self.assertEqual(restored["last_message_id"], first["id"])
        self.assertFalse(restored.get("wake_pending"))

    def test_completion_records_only_a_final_output_phase_response(self) -> None:
        for final_phase_is_output in (True, False):
            with self.subTest(final_phase_is_output=final_phase_is_output):
                channel = f"output-{final_phase_is_output}"
                session = self.start_session(channel, final_phase_is_output=final_phase_is_output)
                self.messages.add("Human", "Draft", channel=channel, sender_kind="human")
                self.timers.pop()()
                final = self.messages.add("reviewer", "Review", channel=channel, sender_kind="agent",
                                          sender_identity=self.worker["identity_id"])
                self.timers.pop()()

                restored = SessionStore(str(self.root / "runs.json")).get(session["id"])
                self.assertEqual((restored["state"], restored["current_phase"]), ("complete", 1))
                self.assertEqual(restored["output_message_id"], final["id"] if final_phase_is_output else None)
                self.assertEqual(self.events[-2:], [("chat", "Review"), ("complete", "complete", 1, 0)])


class SessionTransitionBoundaryTests(TestCase):
    def test_transition_policy_depends_only_on_the_standard_library(self) -> None:
        path = Path(__file__).resolve().parents[1] / "dchatroom/sessions/session_transitions.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.add((node.module or "").split(".")[0] if node.level == 0 else ".")
        self.assertLessEqual(imports, sys.stdlib_module_names)
