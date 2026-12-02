"""Characterization tests for the Job transition policy."""

from copy import deepcopy
from unittest import TestCase

from dchatroom.jobs.job_lifecycle import ACTIVE, CLOSED, TODO, new_lifecycle, next_lifecycle
from dchatroom.jobs.job_reopen import create_request, record_decision


class JobTransitionPolicyTests(TestCase):
    def test_lifecycle_rejects_events_outside_actor_and_state_scope(self) -> None:
        completed = dict(new_lifecycle(CLOSED), close_outcome="completed")
        cases = (
            (new_lifecycle(TODO), "start", "job_leader", {}),
            (new_lifecycle(TODO), "complete", "assigning_agent", {}),
            (new_lifecycle(ACTIVE), "complete", "assigned_agent", {}),
            (new_lifecycle(ACTIVE), "cancel", "job_leader", {}),
            (completed, "set_flags", "human", {"flags": ["paused"]}),
            (completed, "reopen", "job_leader", {"approved_reopen": True, "reason": "Review"}),
            (completed, "reopen", "human", {"approved_reopen": 1, "reason": "Review"}),
            (completed, "reopen", "human", {"approved_reopen": True, "reason": ""}),
            ({**completed, "close_outcome": "cancelled"}, "reopen", "human",
             {"approved_reopen": True, "reason": "Review"}),
        )
        for state, event, actor, kwargs in cases:
            with self.subTest(event=event, actor=actor, state=state["core_id"], kwargs=kwargs):
                self.assertIsNone(next_lifecycle(state, event, actor, **kwargs))

    def test_closing_transitions_clear_flags_and_increment_version_once(self) -> None:
        state = dict(new_lifecycle(ACTIVE), flags=["attention"], version=8)
        for event, actor, outcome in (
            ("complete", "assigning_agent", "completed"),
            ("complete", "job_leader", "completed"),
            ("cancel", "human", "cancelled"),
        ):
            with self.subTest(event=event, actor=actor):
                self.assertEqual(next_lifecycle(state, event, actor), {
                    **state, "core_id": CLOSED, "close_outcome": outcome, "flags": [], "version": 9,
                })
                self.assertEqual(state, dict(new_lifecycle(ACTIVE), flags=["attention"], version=8))

    def test_reopen_validation_keeps_error_order_and_does_not_modify_votes(self) -> None:
        request = create_request(
            request_id="request", job_uid="job", job_version=3, requester="owner",
            reason=" Review ", now=100,
        )
        deadline = request["delegate_after"]
        clarified = record_decision(request, actor="owner", role="owner", decision="clarify", now=101)
        original = deepcopy(clarified)
        for role, decision, now, message in (
            ("agent", "clarify", deadline - 1, "This identity cannot decide reopen requests"),
            ("claude", "clarify", deadline - 1, "Invalid reopen decision"),
            ("claude", "approve", deadline - 1, "Delegated approval is unavailable before the deadline"),
            ("claude", "approve", deadline, "The configured owner must decide this reopen request"),
        ):
            with self.subTest(role=role, decision=decision, now=now):
                with self.assertRaises(ValueError) as error:
                    record_decision(clarified, actor=role, role=role, decision=decision, now=now)
                self.assertEqual(str(error.exception), message)
                self.assertEqual(clarified, original)
        self.assertEqual(request["decisions"], [])
