"""Message routing based on @mentions with per-channel loop guard."""

import re
from dataclasses import dataclass

from aichat.common.role_labels import profile_mention, role_memberships
from aichat.common.profile_groups import active_groups

_TARGET_COMMAND = re.compile(
    r"^\s*/(?:summary|summarise|ping|status)(?![\w-])", re.IGNORECASE
)


def without_code(text: str) -> str:
    """Remove Markdown backtick code so examples do not become mentions."""
    lines = []
    fence = ""
    for line in text.splitlines(keepends=True):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            if marker and marker[1].startswith(fence):
                fence = ""
                lines.append(line[marker.end() :])
        elif marker:
            fence = marker[1]
            lines.append("\n" if line.endswith("\n") else "")
        else:
            lines.append(line)
    return re.sub(r"(`+)([\s\S]*?)\1", " ", "".join(lines))


@dataclass
class _ChannelGuard:
    hop_count: int = 0
    paused: bool = False
    guard_emitted: bool = False

    def reset(self) -> None:
        self.hop_count = 0
        self.paused = False
        self.guard_emitted = False

    def advance(self, max_hops: int) -> bool:
        self.hop_count += 1
        if self.hop_count > max_hops:
            self.paused = True
        return not self.paused


def _role_targets(
    agent_names: frozenset[str], roles: dict[str, str]
) -> dict[str, set[str]]:
    groups = {}
    labels = {}
    for name, role in roles.items():
        for alias, label in role_memberships(role):
            if alias in {"all", "both"}:
                continue
            groups.setdefault(alias, set()).add(name.lower())
            if label.lower() != alias:
                labels[label.lower()] = alias
    # The selected profile wins over any same-named title.
    by_group = {}
    for name, group in active_groups().items():
        mention = profile_mention(group)
        if mention and name in agent_names:
            alias, label = mention
            by_group.setdefault(alias, set()).add(name)
            labels[label.lower()] = alias
    groups.update(by_group)
    # An exact agent handle takes precedence over a role alias.
    aliases = groups | {label: groups[alias] for label, alias in labels.items()}
    return {
        alias: names for alias, names in aliases.items() if alias not in agent_names
    }


def _human_targets(
    mentions: list[str],
    *,
    use_default: bool,
    default_mention: str,
    agent_names: frozenset[str],
) -> list[str]:
    if mentions:
        return mentions
    if not use_default or default_mention == "none":
        return []
    if default_mention in ("both", "all"):
        return list(agent_names)
    return [default_mention]


class Router:
    def __init__(
        self,
        agent_names: list[str],
        default_mention: str = "both",
        max_hops: int = 4,
        online_checker=None,
        roles_checker=None,
    ):
        self.default_mention = default_mention
        self.max_hops = max_hops
        self._online_checker = online_checker  # callable() -> set of online agent names
        self._roles_checker = roles_checker  # callable() -> {agent name: role}
        self._channels: dict[str, _ChannelGuard] = {}
        self.update_agents(agent_names)

    def _get_ch(self, channel: str) -> _ChannelGuard:
        if channel not in self._channels:
            self._channels[channel] = _ChannelGuard()
        return self._channels[channel]

    def parse_mentions(self, text: str) -> list[str]:
        return self._parse_mentions(text, self._mention_roster)[0]

    def _parse_mentions(self, text, roster, *, targets_only=False):
        agent_names, mention_pattern = roster
        role_targets = (
            _role_targets(agent_names, self._roles_checker())
            if self._roles_checker is not None
            else {}
        )
        if role_targets:
            mention_pattern = _mention_pattern(agent_names | role_targets.keys())
        mentions = set()
        matched_role = False
        online = None
        # Code can contain example mentions, but is invalid in a command's target list.
        text = text.strip() if targets_only else without_code(text)
        matches = mention_pattern.finditer(text)
        if targets_only:
            matches = list(matches)
            if not matches or matches[0].start() != 0 or matches[-1].end() != len(text):
                return [], False
            if any(not text[previous.end():current.start()].isspace()
                   for previous, current in zip(matches, matches[1:])):
                return [], False
        for match in matches:
            name = match.group(1).lower()
            if name in ("both", "all") or name in role_targets:
                if online is None:
                    online = (
                        agent_names.intersection(self._online_checker())
                        if self._online_checker
                        else agent_names
                    )
                if name in role_targets:
                    matched_role = True
                    mentions.update(online.intersection(role_targets[name]))
                else:
                    mentions.update(online)
            else:
                mentions.add(name)
        return list(mentions), matched_role

    def get_targets(
        self,
        text: str,
        channel: str = "general",
        *,
        sender_is_agent: bool,
        allow_default: bool = True,
    ) -> list[str]:
        """Apply the loop guard before callers resolve mentions to identities."""
        ch = self._get_ch(channel)
        roster = self._mention_roster
        command = _TARGET_COMMAND.match(text)
        if command:
            arguments = text[command.end():]
            if arguments and not arguments[0].isspace():
                mentions, matched_role = [], False
            else:
                mentions, matched_role = self._parse_mentions(arguments.strip() or "@all", roster, targets_only=True)
        else:
            mentions, matched_role = self._parse_mentions(text, roster)

        if not sender_is_agent:
            ch.reset()
            return _human_targets(
                mentions,
                use_default=allow_default and not (command or matched_role),
                default_mention=self.default_mention,
                agent_names=roster[0],
            )
        if ch.paused or not mentions:
            return []
        return mentions if ch.advance(self.max_hops) else []

    def continue_routing(self, channel: str = "general"):
        """Resume after loop guard pause."""
        self._get_ch(channel).reset()

    def is_paused(self, channel: str = "general") -> bool:
        return self._get_ch(channel).paused

    def is_guard_emitted(self, channel: str = "general") -> bool:
        return self._get_ch(channel).guard_emitted

    def set_guard_emitted(self, channel: str = "general"):
        self._get_ch(channel).guard_emitted = True

    def update_agents(self, names: list[str]):
        """Publish the matching pattern and its agent names together."""
        agent_names = frozenset(n.lower() for n in names)
        self._mention_roster = (agent_names, _mention_pattern(agent_names))


def _mention_pattern(names):
    alternatives = "|".join(
        re.escape(name)
        for name in sorted(
            set(names) | {"both", "all"}, key=lambda name: (-len(name), name)
        )
    )
    return re.compile(rf"@({alternatives})(?![\w-])", re.IGNORECASE)
