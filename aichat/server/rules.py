"""Rules store — shared working style for agents. Agents propose, humans approve."""

import json
import time
import threading
import uuid
from copy import deepcopy
from pathlib import Path

from aichat.common.atomic_io import atomic_write_text
from aichat.common.role_labels import normalize_role, rule_audience
from aichat.server.rules_text import (
    StaleRulePreview, active_rule_lines, parse_rules_text, plan_rule_import, set_rule_tag,
)

MAX_TEXT_CHARS = 160
MAX_REASON_CHARS = 240
MAX_ROLE_CHARS = 20
MAX_RULE_ROLES = 20
_UNSET = object()


def _normalize_roles(roles: object) -> list[str]:
    if not isinstance(roles, list):
        raise ValueError("Rule roles must be an array of role names.")
    normalized = {}
    for value in roles:
        if not isinstance(value, str):
            raise ValueError("Rule roles must be an array of role names.")
        role = value.strip()
        if not 1 <= len(role) <= MAX_ROLE_CHARS or value.splitlines() != [value]:
            raise ValueError(f"Each rule role must be a single line of 1 to {MAX_ROLE_CHARS} characters.")
        key = role.casefold()
        if key == "all":
            raise ValueError("All is reserved for untagged rules.")
        normalized.setdefault(key, role)
        if len(normalized) > MAX_RULE_ROLES:
            raise ValueError(f"A rule can have at most {MAX_RULE_ROLES} distinct roles.")
    return list(normalized.values())


def _rule_role_key(role: str) -> str:
    key = normalize_role(role)
    return key + "s" if key in {"leader", "worker"} else key


class RuleStore:
    def __init__(self, path: str):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._rules: list[dict] = []
        self._next_id = 1
        self._epoch = 0
        self._agent_sync: dict[str, int] = {}  # agent_name -> last_epoch_seen
        self._lock = threading.Lock()
        self._callbacks: list = []
        self._load()

    def _load(self):
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text("utf-8"))
            # Support both legacy list format and new dict format
            if isinstance(raw, dict):
                self._rules = raw.get("rules", [])
                self._epoch = raw.get("epoch", 0)
            elif isinstance(raw, list):
                # Migration from decisions.json
                self._rules = raw
                self._migrate_legacy()
                self._epoch = 1
            else:
                raise ValueError("expected a JSON object or list")
            if not isinstance(self._rules, list):
                raise ValueError("rules must be a list")
            if self._rules:
                self._next_id = max(d["id"] for d in self._rules) + 1
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Cannot load rules from {self._path.resolve()}: {exc}. The file was not changed.") from exc

    def _migrate_legacy(self):
        """Migrate legacy decision format to rules format."""
        for r in self._rules:
            # Rename 'decision' field to 'text'
            if "decision" in r and "text" not in r:
                r["text"] = r.pop("decision")
            # Map statuses
            if r.get("status") == "approved":
                r["status"] = "active"
            elif r.get("status") == "proposed":
                r["status"] = "draft"
            # Ensure author field
            if "owner" in r and "author" not in r:
                r["author"] = r.pop("owner")
            elif "author" not in r:
                r["author"] = r.get("owner", "user")

    def _save(self):
        self._write_snapshot(self._rules, self._epoch)

    def _write_snapshot(self, rules: list[dict], epoch: int):
        data = {"epoch": epoch, "rules": rules}
        atomic_write_text(
            self._path,
            json.dumps(data, indent=2, ensure_ascii=False) + "\n",
            "utf-8",
        )

    def on_change(self, callback):
        """Register a callback(action, rule) fired on any change.
        An 'import' event carries the full list in its 'rules' field."""
        self._callbacks.append(callback)

    def _fire(self, action: str, rule: dict):
        for cb in self._callbacks:
            try:
                cb(action, deepcopy(rule))
            except Exception:
                pass

    def _bump_epoch(self):
        """Bump epoch when the active rule set changes."""
        self._epoch += 1

    def _find_index(self, rule_id: int, *, statuses: tuple[str, ...] | None = None) -> int | None:
        """Find the first eligible record in persisted order. Caller holds the lock."""
        for index, rule in enumerate(self._rules):
            if rule["id"] == rule_id and (statuses is None or rule.get("status") in statuses):
                return index
        return None

    def _commit_change(self, index: int, updated: dict | None, bump: bool) -> dict:
        """Publish only persisted changes. Caller holds the store lock."""
        rules = self._rules.copy()
        if updated is None:
            result = rules.pop(index)
        else:
            rules[index] = result = updated
        epoch = self._epoch + int(bump)
        self._write_snapshot(rules, epoch)
        self._rules, self._epoch = rules, epoch
        return deepcopy(result)

    # --- Reads ---

    def list_all(self) -> list[dict]:
        with self._lock:
            return deepcopy(self._rules)

    def get(self, rule_id: int) -> dict | None:
        with self._lock:
            index = self._find_index(rule_id)
            return None if index is None else deepcopy(self._rules[index])

    def active_list(self, role: str | None = None) -> dict:
        """Return active rules for the operator or the specified agent audience."""
        with self._lock:
            records = self._active_records()
            if role is None:
                return {"epoch": self._epoch, "rules": [r["text"] for r in records]}
            audience = rule_audience(role)
            texts = dict.fromkeys(
                record["text"] for record in records
                if not record.get("roles")
                or any(_rule_role_key(tag) in audience for tag in record["roles"])
            )
            return {"epoch": self._epoch, "rules": list(texts), "audience": audience}

    def _active_records(self) -> list[dict]:
        return [rule for rule in self._rules if rule.get("status") == "active"]

    def export_text(self) -> str:
        with self._lock:
            rows = active_rule_lines(self._active_records())
        return "".join(f"{tag} {text}\n" for text, tag in rows)

    def preview_text(self, text: str) -> dict:
        with self._lock:
            new = parse_rules_text(text)
            old = active_rule_lines(self._active_records())
            changes, summary, _ = plan_rule_import(old, new)
            return dict(epoch=self._epoch, active_count=len(new), changes=changes, summary=summary)

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    # --- Writes ---

    def apply_text(self, text: str, epoch: int, author: str) -> dict:
        with self._lock:
            if epoch != self._epoch:
                raise StaleRulePreview("Active rules changed. Preview again before applying.")
            new = parse_rules_text(text)
            active = self._active_records()
            old = active_rule_lines(active)
            _, summary, matches = plan_rule_import(old, new)
            if summary["unchanged"] == len(new) and not summary["archived"]:
                return dict(epoch=self._epoch, active_count=len(new), changed=False)

            now = time.time()
            next_id = self._next_id
            ordered = []
            for index, (rule_text, tag) in enumerate(new):
                old_index = matches.get(index)
                if old_index is None:
                    rule = dict(id=next_id, uid=str(uuid.uuid4()), text=rule_text, author=author, reason="",
                                status="active", created_at=now)
                    rule = set_rule_tag(rule, tag)
                    next_id += 1
                else:
                    rule = active[old_index]
                    if tag != old[old_index][1]:
                        rule = set_rule_tag(rule, tag)
                ordered.append(rule)

            # Preserve inactive records and replace the surviving active slots in file order.
            surviving = set(matches.values())
            replacements = iter(ordered)
            updated = []
            active_index = 0
            for rule in self._rules:
                if rule.get("status") == "active":
                    if active_index in surviving:
                        rule = next(replacements)
                    else:
                        rule = dict(rule, status="archived", archived_at=now)
                    active_index += 1
                updated.append(rule)
            updated.extend(replacements)

            # A failed write leaves the live state, epoch and ID allocator untouched.
            new_epoch = self._epoch + 1
            self._write_snapshot(updated, new_epoch)
            self._rules = updated
            self._epoch = new_epoch
            self._next_id = next_id
            snapshot = deepcopy(updated)

        self._fire("import", {"rules": snapshot})
        return dict(epoch=new_epoch, active_count=len(new), changed=True)

    def propose(self, text: str, author: str, reason: str = "",
                *, initial_status: str = "pending", roles: object = _UNSET) -> dict:
        if initial_status not in ("pending", "draft", "active"):
            raise ValueError("Invalid initial rule status")
        result = self._insert(text, author, reason, initial_status, roles)
        assert result is not None
        return result

    def restore_rule(self, uid: str, rule: dict) -> bool:
        """Restore identity, audience and status in the same write as the record."""
        status = rule.get("status", "pending")
        if status not in ("pending", "draft", "proposed", "active", "archived"):
            raise ValueError("Invalid archived rule status")
        return self._insert(
            rule.get("text", ""), rule.get("author", "import"), rule.get("reason", ""),
            status, rule.get("roles", _UNSET), uid=uid, archived_at=rule.get("archived_at"),
        ) is not None

    def _insert(self, text: str, author: str, reason: str, initial_status: str,
                roles: object, *, uid: str | None = None, archived_at=None) -> dict | None:
        tags = None if roles is _UNSET else _normalize_roles(roles)
        with self._lock:
            if uid is not None and any(item.get("uid") == uid for item in self._rules):
                return None
            r = {
                "id": self._next_id,
                "uid": uid if uid is not None else str(uuid.uuid4()),
                "text": text.strip()[:MAX_TEXT_CHARS],
                "author": author.strip(),
                "reason": reason.strip()[:MAX_REASON_CHARS],
                "status": initial_status,
                "created_at": time.time(),
            }
            if tags is not None:
                r["roles"] = tags
            if initial_status == "archived":
                r["archived_at"] = time.time() if archived_at is None else archived_at
            self._rules.append(r)
            previous_epoch = self._epoch
            if initial_status == "active":
                self._bump_epoch()
            try:
                self._save()
            except (OSError, ValueError, TypeError):
                self._rules.pop()
                self._epoch = previous_epoch
                raise
            self._next_id += 1
            result = deepcopy(r)
        self._fire("propose", result)
        return result

    def activate(self, rule_id: int) -> dict | None:
        with self._lock:
            index = self._find_index(rule_id)
            if index is None:
                return None
            rule = dict(self._rules[index], status="active")
            result = self._commit_change(index, rule, True)
        self._fire("activate", result)
        return result

    def make_draft(self, rule_id: int) -> dict | None:
        with self._lock:
            index = self._find_index(rule_id)
            if index is None:
                return None
            rule = dict(self._rules[index])
            was_active = rule.get("status") == "active"
            rule["status"] = "draft"
            rule.pop("archived_at", None)
            result = self._commit_change(index, rule, was_active)
        self._fire("edit", result)
        return result

    def deactivate(self, rule_id: int) -> dict | None:
        with self._lock:
            index = self._find_index(rule_id, statuses=("active", "proposed", "draft"))
            if index is None:
                return None
            rule = dict(self._rules[index])
            was_active = rule.get("status") == "active"
            rule["status"] = "archived"
            rule["archived_at"] = time.time()
            result = self._commit_change(index, rule, was_active)
        self._fire("deactivate", result)
        return result

    def edit(self, rule_id: int, text: str | None = None,
             reason: str | None = None, *, roles: object = _UNSET) -> dict | None:
        tags = None if roles is _UNSET else _normalize_roles(roles)
        with self._lock:
            index = self._find_index(rule_id)
            if index is None:
                return None
            rule = self._rules[index]
            updated = dict(rule)
            if text is not None:
                updated["text"] = text.strip()[:MAX_TEXT_CHARS]
            if reason is not None:
                updated["reason"] = reason.strip()[:MAX_REASON_CHARS]
            if tags is not None:
                updated["roles"] = tags
            previous_epoch = self._epoch
            if rule.get("status") == "active":
                self._bump_epoch()
            self._rules[index] = updated
            try:
                self._save()
            except (OSError, ValueError, TypeError):
                self._rules[index] = rule
                self._epoch = previous_epoch
                raise
            result = deepcopy(updated)
        self._fire("edit", result)
        return result

    def delete(self, rule_id: int) -> dict | None:
        with self._lock:
            index = self._find_index(rule_id)
            if index is None:
                return None
            result = self._commit_change(index, None, self._rules[index].get("status") == "active")
        self._fire("delete", result)
        return result

    # --- Remind ---

    def set_remind(self):
        """Bump epoch so all agents re-inject rules on next trigger."""
        with self._lock:
            self._bump_epoch()

    def clear_remind(self):
        """No-op — remind is now epoch-based, not flag-based."""
        pass

    # --- Agent sync tracking ---

    def report_agent_sync(self, agent_name: str, epoch: int):
        """Record that an agent has seen rules at this epoch."""
        with self._lock:
            self._agent_sync[agent_name] = epoch

    def agent_freshness(self) -> dict:
        """Return per-agent sync status."""
        with self._lock:
            current = self._epoch
            result = {}
            for name, last_epoch in self._agent_sync.items():
                if last_epoch >= current:
                    result[name] = {"last_epoch": last_epoch, "status": "fresh"}
                else:
                    result[name] = {"last_epoch": last_epoch, "status": "stale"}
            return {"epoch": current, "agents": result}

    # --- Counts ---

    def count_active(self) -> int:
        with self._lock:
            return sum(1 for r in self._rules if r.get("status") == "active")

    def count_draft(self) -> int:
        with self._lock:
            return sum(1 for r in self._rules if r.get("status") == "draft")

    # Legacy compat
    def count_proposed(self) -> int:
        return self.count_draft()
