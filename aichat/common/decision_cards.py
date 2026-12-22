"""Metadata shared by ordinary decision cards and Job closure."""


from typing import TypeGuard

from aichat.common.channel_names import SYSTEM_READ_ONLY, is_system_channel


def ordinary_decision(card: dict | None) -> TypeGuard[dict]:
    if not card or card.get("type") != "decision":
        return False
    metadata = card.get("metadata")
    return isinstance(metadata, dict) and not metadata.keys() - {"choices", "resolved", "chosen"}


def closed_decision_card(card, owner):
    metadata = dict(card["metadata"])
    metadata.pop("chosen", None)
    return {**card, "metadata": dict(metadata, resolved=True, closed_by_job=owner)}


class DecisionRejected(ValueError):
    def __init__(self, reason: str, *, conflict=False, card=None):
        super().__init__(reason)
        self.conflict = conflict
        self.card = card


def answered_card(card: dict, chosen: str, pending_owner) -> dict:
    """Validate an ordinary decision without mutating the stored card."""
    if is_system_channel(card.get("channel")):
        raise PermissionError(SYSTEM_READ_ONLY)
    if card.get("type") != "decision":
        raise DecisionRejected("not a decision message")
    meta = card.get("metadata") or {}
    if not isinstance(meta, dict):
        raise DecisionRejected("invalid decision metadata")
    if "job_reopen" in meta:
        raise DecisionRejected("use the bound Job reopen decision endpoint", conflict=True)
    if meta.get("closed_by_job"):
        raise DecisionRejected("decision closed by Job", conflict=True, card=card)
    if owner := pending_owner(card):
        raise DecisionRejected("decision closed by Job", conflict=True, card=closed_decision_card(card, owner))
    if meta.keys() - {"choices", "resolved", "chosen"}:
        raise DecisionRejected("this decision has no active handler", conflict=True)
    if meta.get("resolved"):
        raise DecisionRejected("already resolved")
    choices = meta.get("choices", [])
    if choices and chosen not in choices:
        raise DecisionRejected(f"invalid choice. Valid: {choices}")
    return {**card, "metadata": dict(meta, resolved=True, chosen=chosen)}
