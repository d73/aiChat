"""Validate decision mail configuration before constructing a relay."""

from dataclasses import dataclass
from email.errors import HeaderParseError
from email.headerregistry import Address
import re


@dataclass(frozen=True)
class DeliverySettings:
    recipient: str
    reply_from: str
    reply_check_options: dict[str, int]


def delivery_settings(settings, log) -> DeliverySettings | None:
    reply_check_options = {}
    for key in ("reply_check_seconds", "reply_check_max_age_seconds"):
        if key in settings:
            value = settings[key]
            if type(value) is not int or value <= 0:
                log.warning(f"Decision email disabled. {key} must be a positive integer")
                return
            reply_check_options[key] = value
    recipient = settings.get("recipient")
    if not isinstance(recipient, str) or not re.fullmatch(r"[^\s@<>,;]+@[^\s@<>,;]+", recipient):
        log.warning("Decision email disabled. One configured recipient is required")
        return

    reply_from = settings.get("reply_from", recipient)
    if "reply_from" in settings:
        try:
            if not isinstance(reply_from, str) or Address(addr_spec=reply_from).addr_spec != reply_from:
                raise ValueError
        except (ValueError, HeaderParseError):
            log.warning("Decision email disabled. reply_from must be one bare email address")
            return

    return DeliverySettings(recipient, reply_from, reply_check_options)


def build_leader_relay(settings, registry, agents, *, get_role, is_online, log):
    from aichat.mail.leader_relay import LeaderRelay, valid_leader_name

    leader_names = settings.get("gmail_leaders", [])
    if not isinstance(leader_names, list) or not leader_names or not all(map(valid_leader_name, leader_names)):
        log.warning("Decision email disabled. Exact Gmail leader chat names are required")
        return
    cleanup_names = settings.get("gmail_cleanup_leaders", [])
    if not isinstance(cleanup_names, list) or not all(
        valid_leader_name(name) and name in leader_names for name in cleanup_names
    ):
        log.warning("Decision email disabled. gmail_cleanup_leaders must be a list of names in gmail_leaders")
        return
    attachment_names = settings.get("gmail_attachment_leaders", [])
    if not isinstance(attachment_names, list) or not all(
        valid_leader_name(name) and name in leader_names for name in attachment_names
    ):
        log.warning("Decision email disabled. gmail_attachment_leaders must be a list of names in gmail_leaders")
        return
    try:
        return LeaderRelay(
            registry, agents, leader_names, get_role=get_role, is_online=is_online,
            html_only_leaders=settings.get("gmail_html_only_leaders", ()), cleanup_leaders=cleanup_names,
            attachment_leaders=attachment_names,
        )
    except ValueError:
        log.warning("Decision email disabled. gmail_html_only_leaders must be a list of names in gmail_leaders")
        return
