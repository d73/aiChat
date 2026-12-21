"""Text interchange and matching for the active rule list."""

from collections import defaultdict
from urllib.parse import quote, unquote


MAX_IMPORT_TEXT_CHARS = 159

RuleLine = tuple[str, str]  # text, tag


class RuleTextError(ValueError):
    def __init__(self, errors: list[dict]):
        super().__init__("Invalid rules text")
        self.errors = errors


class StaleRulePreview(ValueError):
    pass


def _valid_text(text: object) -> bool:
    return (
        isinstance(text, str)
        and 1 <= len(text) <= MAX_IMPORT_TEXT_CHARS
        and text.strip() == text
        and text.splitlines() == [text]
        and "\x00" not in text
        and all(not 0xD800 <= ord(char) <= 0xDFFF for char in text)
    )


def parse_rules_text(text: str) -> list[RuleLine]:
    rows = []
    seen = set()
    errors = []
    for number, line in enumerate(text.removeprefix("\ufeff").replace("\r\n", "\n").split("\n"), 1):
        if "\r" in line:
            message = "Use LF or CRLF line endings."
        elif not line.strip():
            continue
        else:
            tag, space, rule_text = line.partition(" ")
            rule_text = rule_text.strip()
            row = (rule_text, tag)
            label = unquote(tag[1:])
            if (not space or not tag.startswith("#") or not _valid_text(label)
                    or len(label) > 20 or quote(label, safe="") != tag[1:]
                    or (label.casefold() == "all" and tag != "#all")):
                message = "Start with #all or a single encoded group or title, followed by a space."
            elif len(rule_text) > MAX_IMPORT_TEXT_CHARS:
                message = f"Rule text is too long ({len(rule_text)}/{MAX_IMPORT_TEXT_CHARS} characters)."
            elif not _valid_text(rule_text):
                message = f"Use 1 to {MAX_IMPORT_TEXT_CHARS} characters of single-line rule text."
            elif row in seen:
                message = "Duplicate tagged rule."
            else:
                seen.add(row)
                rows.append(row)
                continue
        errors.append({"line": number, "message": message})
    if not rows and not errors:
        errors.append({"line": 1, "message": "Enter at least one tagged rule."})
    if errors:
        raise RuleTextError(errors)
    return rows


def active_rule_lines(active: list[dict]) -> list[RuleLine]:
    rows = []
    seen = set()
    errors = []
    for number, rule in enumerate(active, 1):
        text = rule.get("text")
        roles = rule.get("roles", [])
        tag = None
        if isinstance(roles, list):
            if not roles:
                tag = "#all"
            elif len(roles) == 1 and isinstance(roles[0], str):
                candidate = roles[0].casefold()
                if _valid_text(candidate) and len(candidate) <= 20 and candidate != "all":
                    tag = "#" + quote(candidate, safe="")
        message = None
        if tag is None:
            message = "The text format supports only untagged rules or a single group or title."
        elif not _valid_text(text):
            message = f"Rule text must be trimmed, single-line and 1 to {MAX_IMPORT_TEXT_CHARS} characters."
        elif (text, tag) in seen:
            message = "Duplicate tagged rule."
        if message:
            errors.append({"line": number, "message": f"Active rule #{rule['id']}: {message}"})
        else:
            seen.add((text, tag))
            rows.append((text, tag))
    if errors:
        raise RuleTextError(errors)
    return rows


def set_rule_tag(rule: dict, tag: str) -> dict:
    return dict(rule, roles=[] if tag == "#all" else [unquote(tag[1:])])


def _remaining_positions(rows: list[RuleLine], matched: set[int]) -> dict[str, list[int]]:
    positions = defaultdict(list)
    for index, (text, _) in enumerate(rows):
        if index not in matched:
            positions[text].append(index)
    return positions


def _match_rules(old: list[RuleLine], new: list[RuleLine]) -> dict[int, int]:
    old_positions = {row: index for index, row in enumerate(old)}
    matches = {index: old_positions[row] for index, row in enumerate(new) if row in old_positions}
    old_remaining = _remaining_positions(old, set(matches.values()))
    new_remaining = _remaining_positions(new, set(matches))
    for text, new_indices in new_remaining.items():
        old_indices = old_remaining.get(text, [])
        if len(old_indices) == len(new_indices) == 1:
            matches[new_indices[0]] = old_indices[0]
    return matches


def plan_rule_import(old: list[RuleLine], new: list[RuleLine]) -> tuple[list[dict], dict, dict[int, int]]:
    matches = _match_rules(old, new)
    surviving_old = set(matches.values())
    old_rank = {index: rank for rank, index in enumerate(sorted(surviving_old))}
    new_rank = {index: rank for rank, index in enumerate(sorted(matches))}
    changes = []
    summary = dict(added=0, archived=0, changed=0, unchanged=0)

    for new_index, (text, tag) in enumerate(new):
        old_index = matches.get(new_index)
        old_tag = None if old_index is None else old[old_index][1]
        if old_index is None:
            kind, category = "add", "added"
        elif old_tag != tag:
            kind, category = "role", "changed"
        elif old_rank[old_index] != new_rank[new_index]:
            kind, category = "reorder", "changed"
        else:
            kind = category = "unchanged"
        changes.append(dict(kind=kind, text=text, old_line=None if old_index is None else old_index + 1,
                            new_line=new_index + 1, old_tag=old_tag, new_tag=tag))
        summary[category] += 1

    for index, (text, tag) in enumerate(old):
        if index not in surviving_old:
            changes.append(dict(kind="archive", text=text, old_line=index + 1,
                                new_line=None, old_tag=tag, new_tag=None))
            summary["archived"] += 1

    return changes, summary, matches
