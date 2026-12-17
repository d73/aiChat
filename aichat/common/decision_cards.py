"""Metadata shared by ordinary decision cards and Job closure."""


from typing import TypeGuard


def ordinary_decision(card: dict | None) -> TypeGuard[dict]:
    if not card or card.get("type") != "decision":
        return False
    metadata = card.get("metadata")
    return isinstance(metadata, dict) and not metadata.keys() - {"choices", "resolved", "chosen"}


def closed_decision_card(card, owner):
    metadata = dict(card["metadata"])
    metadata.pop("chosen", None)
    return {**card, "metadata": dict(metadata, resolved=True, closed_by_job=owner)}
