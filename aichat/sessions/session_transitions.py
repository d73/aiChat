"""Decide whether and how a session progresses from its current turn."""

from enum import Enum, auto


class TurnAction(Enum):
    NEXT_TURN = auto()
    NEXT_PHASE = auto()
    COMPLETE = auto()
    COMPLETE_WITH_OUTPUT = auto()


def matches_scheduled_turn(current: dict, scheduled: dict, message_id: int) -> bool:
    """Check whether a deferred response still applies to this turn."""
    if (
        current["state"] not in ("active", "waiting")
        or current.get("choice_message_id") is not None
        or message_id <= current.get("last_choice_message_id", -1)
    ):
        return False
    return (
        (current["current_phase"], current["current_turn"])
        == (scheduled["current_phase"], scheduled["current_turn"])
    )


def next_turn_action(phases: list[dict], phase_index: int, turn_index: int) -> TurnAction:
    """Select the next action for a turn in an existing phase."""
    phase = phases[phase_index]
    if turn_index + 1 < len(phase.get("participants", [])):
        return TurnAction.NEXT_TURN
    if phase_index + 1 < len(phases):
        return TurnAction.NEXT_PHASE
    if phase.get("is_output", False):
        return TurnAction.COMPLETE_WITH_OUTPUT
    return TurnAction.COMPLETE
