"""JSON storage for session runs and their templates."""

from copy import deepcopy
import json
from dchatroom.common.atomic_io import atomic_write_text
import time
import threading
import logging
from pathlib import Path
from uuid import uuid4

log = logging.getLogger(__name__)
_INLINE_TEMPLATE = "inline_template"
_TEMPLATE_END_NOTICE = "template_end_notice_pending"
_TEMPLATE_UNAVAILABLE = "its template is unavailable"


class SessionStore:
    def __init__(self, path: str, templates_dir: str | None = None):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._sessions: list[dict] = []
        self._next_id = 1
        self._lock = threading.Lock()
        self._callbacks: list = []
        self._custom_templates_path = self._path.parent / "custom_templates.json"
        self._template_lock = threading.Lock()
        self._templates: dict[str, dict] = {}
        self._load()

        # Warn about legacy file
        legacy = self._path.parent / "sessions.json"
        if legacy.exists() and legacy != self._path:
            log.info("Ignoring legacy sessions.json; Sessions uses %s", self._path.name)

        if templates_dir:
            self._load_builtin_templates(Path(templates_dir))
        self._load_custom_templates()

    # --- Persistence ---

    def _load(self):
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text("utf-8"))
            if not isinstance(raw, list):
                raise ValueError("expected a JSON list")
            if isinstance(raw, list):
                self._sessions = raw
                if self._sessions:
                    self._next_id = max(s["id"] for s in self._sessions) + 1
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Cannot load sessions from {self._path.resolve()}: {exc}. The file was not changed.") from exc

    def _save(self):
        atomic_write_text(self._path, 
            json.dumps(self._sessions, indent=2, ensure_ascii=False) + "\n",
            "utf-8",
        )

    # --- Templates ---

    def _load_builtin_templates(self, directory: Path):
        if not directory.exists():
            log.warning("Session templates directory not found: %s", directory)
            return
        for f in sorted(directory.glob("*.json")):
            try:
                tmpl = json.loads(f.read_text("utf-8"))
                tid = tmpl.get("id", f.stem)
                tmpl["id"] = tid
                tmpl.setdefault("is_custom", False)
                self._templates[tid] = tmpl
                log.info("Loaded session template: %s", tid)
            except (json.JSONDecodeError, KeyError) as exc:
                log.warning("Failed to load template %s: %s", f.name, exc)

    def _load_custom_templates(self):
        try:
            custom = self._read_custom_templates()
            for tmpl in (custom if isinstance(custom, list) else []):
                tid = tmpl.get("id", "")
                if tid:
                    tmpl["is_custom"] = True
                    self._templates[tid] = tmpl
                    log.info("Loaded custom template: %s", tid)
        except (json.JSONDecodeError, KeyError) as exc:
            log.warning("Failed to load custom templates: %s", exc)

    def _read_custom_templates(self):
        if not self._custom_templates_path.exists():
            return []
        return json.loads(self._custom_templates_path.read_text("utf-8"))

    def _custom_templates_for_write(self) -> list[dict]:
        try:
            return self._read_custom_templates()
        except (json.JSONDecodeError, KeyError):
            return []

    def _write_custom_templates(self, templates: list[dict]):
        atomic_write_text(
            self._custom_templates_path,
            json.dumps(templates, indent=2, ensure_ascii=False) + "\n",
            "utf-8",
        )

    def get_templates(self) -> list[dict]:
        with self._template_lock:
            return list(self._templates.values())

    def get_template(self, template_id: str) -> dict | None:
        with self._template_lock:
            return self._templates.get(template_id)

    def get_run_template(self, session: dict) -> dict | None:
        """Resolve the run-owned snapshot, or the current catalog entry for legacy/saved runs."""
        with self._lock:
            run = self._find(session["id"])
            if run is not None and _INLINE_TEMPLATE in run:
                return deepcopy(run[_INLINE_TEMPLATE])
        return self.get_template(session.get("template_id", ""))

    def has_recoverable_template(self, session: dict) -> bool:
        """Check whether the persisted run can resume from a valid definition."""
        template = self.get_run_template(session)
        if not isinstance(template, dict):
            return False
        phases = template.get("phases")
        roles = template.get("roles")
        if not isinstance(phases, list) or not phases or not isinstance(roles, list) or not roles:
            return False
        try:
            validate_inline_template(session.get("template_id", ""), template)
        except InvalidInlineTemplate:
            log.warning("Session %d uses an existing template outside current draft validation", session["id"])
        return True

    def save_custom_template(self, tmpl: dict) -> dict:
        with self._template_lock:
            custom = self._custom_templates_for_write()
            saved = dict(tmpl)
            saved["is_custom"] = True
            template_id = saved["id"]
            # Verify the index key before publishing the record to disk.
            hash(template_id)
            updated = [entry for entry in custom if entry.get("id") != template_id]
            updated.append(saved)
            self._write_custom_templates(updated)
            self._templates[template_id] = saved
            return saved

    def delete_custom_template(self, template_id: str) -> bool:
        with self._template_lock:
            tmpl = self._templates.get(template_id)
            if not tmpl or not tmpl.get("is_custom"):
                return False

            custom = self._custom_templates_for_write()
            updated = [entry for entry in custom if entry.get("id") != template_id]
            if len(updated) != len(custom):
                self._write_custom_templates(updated)

            self._templates.pop(template_id, None)
            return True

    # --- Callbacks ---

    def on_change(self, callback):
        """Register a callback(action, session) on any change.
        action: 'create', 'update', 'complete', 'interrupt'."""
        self._callbacks.append(callback)

    def _fire(self, action: str, session: dict):
        for cb in self._callbacks:
            try:
                cb(action, session)
            except Exception:
                pass

    # --- Session lifecycle ---

    def create(self, template_id: str, channel: str, cast: dict,
               started_by: str, goal: str = "", *, cast_identities: dict | None = None,
               inline_template: dict | None = None) -> dict | None:
        """Commit a new run and any inline template before publishing the creation."""
        if inline_template is not None:
            tmpl = deepcopy(inline_template)
            validate_inline_template(template_id, tmpl)
            tmpl["id"] = template_id
        else:
            tmpl = self.get_template(template_id)
            if not tmpl:
                return None

        with self._lock:
            # One active session per channel
            for s in self._sessions:
                if s.get("channel") == channel and s.get("state") in ("active", "waiting", "paused"):
                    return None

            session = {
                "id": self._next_id,
                "template_id": template_id,
                "template_name": tmpl.get("name", template_id),
                "channel": channel,
                "cast": cast,
                "state": "active",
                "current_phase": 0,
                "current_turn": 0,
                "started_by": started_by,
                "started_at": time.time(),
                "updated_at": time.time(),
                "last_message_id": None,
                "output_message_id": None,
                "goal": goal.strip()[:500],
            }
            if cast_identities is not None:
                session["cast_identities"] = dict(cast_identities)
            if inline_template is not None:
                session[_INLINE_TEMPLATE] = tmpl
            self._sessions.append(session)
            try:
                self._save()
            except Exception:
                self._sessions.pop()
                raise
            self._next_id += 1
            result = self._run_view(session)

        self._fire("create", result)
        return result

    @staticmethod
    def _run_view(session: dict) -> dict:
        result = dict(session)
        result.pop(_INLINE_TEMPLATE, None)
        result.pop(_TEMPLATE_END_NOTICE, None)
        return result

    def get(self, session_id: int) -> dict | None:
        with self._lock:
            for s in self._sessions:
                if s["id"] == session_id:
                    return self._run_view(s)
            return None

    def get_active(self, channel: str) -> dict | None:
        """Get the active/waiting/paused session for a channel."""
        with self._lock:
            for s in self._sessions:
                if s.get("channel") == channel and s.get("state") in ("active", "waiting", "paused"):
                    return self._run_view(s)
            return None

    def list_all(self, channel: str | None = None) -> list[dict]:
        with self._lock:
            result = [self._run_view(session) for session in self._sessions]
        if channel:
            result = [s for s in result if s.get("channel") == channel]
        return result

    def advance_turn(self, session_id: int, message_id: int | None = None) -> dict | None:
        """Advance to the next turn within the current phase."""
        with self._lock:
            session = self._find(session_id)
            if not session or session["state"] not in ("active", "waiting"):
                return None
            session["current_turn"] += 1
            session["state"] = "active"
            session.pop("wake_pending", None)
            session["updated_at"] = time.time()
            if message_id is not None:
                session["last_message_id"] = message_id
            self._save()
            result = self._run_view(session)
        self._fire("update", result)
        return result

    def advance_phase(self, session_id: int, message_id: int | None = None) -> dict | None:
        """Advance to the next phase, resetting turn to 0."""
        with self._lock:
            session = self._find(session_id)
            if not session or session["state"] not in ("active", "waiting"):
                return None
            session["current_phase"] += 1
            session["current_turn"] = 0
            session["state"] = "active"
            session.pop("wake_pending", None)
            session["updated_at"] = time.time()
            if message_id is not None:
                session["last_message_id"] = message_id
            self._save()
            result = self._run_view(session)
        self._fire("update", result)
        return result

    def set_waiting(self, session_id: int, agent: str, *, wake_pending: bool = False) -> dict | None:
        """Persist the participant and whether a wake still needs to be queued."""
        with self._lock:
            session = self._find(session_id)
            if not session or session["state"] not in ("active", "waiting"):
                return None
            session["state"] = "waiting"
            session["waiting_on"] = agent
            if wake_pending:
                session["wake_pending"] = True
            else:
                session.pop("wake_pending", None)
            session["updated_at"] = time.time()
            self._save()
            result = self._run_view(session)
        self._fire("update", result)
        return result

    def mark_wake_dispatched(self, session_id: int):
        """Record a successful wake without changing the turn or notifying clients."""
        with self._lock:
            session = self._find(session_id)
            if session and session.pop("wake_pending", False):
                self._save()

    def set_choice(self, session_id: int, message_id: int | None) -> dict | None:
        """Keep the current turn while its participant asks the human a question."""
        with self._lock:
            session = self._find(session_id)
            if not session or session["state"] not in ("active", "waiting", "paused"):
                return None
            session["choice_message_id"] = message_id
            if message_id is not None:
                session["last_choice_message_id"] = message_id
            session["updated_at"] = time.time()
            self._save()
            result = self._run_view(session)
        self._fire("update", result)
        return result

    def pause(self, session_id: int) -> dict | None:
        """Pause session (human interruption)."""
        with self._lock:
            session = self._find(session_id)
            if not session or session["state"] not in ("active", "waiting"):
                return None
            session["state"] = "paused"
            session["updated_at"] = time.time()
            self._save()
            result = self._run_view(session)
        self._fire("update", result)
        return result

    def resume(self, session_id: int) -> dict | None:
        """Resume a paused session."""
        with self._lock:
            session = self._find(session_id)
            if not session or session["state"] != "paused":
                return None
            session["state"] = "active"
            session["updated_at"] = time.time()
            self._save()
            result = self._run_view(session)
        self._fire("update", result)
        return result

    def complete(self, session_id: int, output_message_id: int | None = None) -> dict | None:
        """Mark session as complete."""
        with self._lock:
            session = self._find(session_id)
            if not session:
                return None
            session["state"] = "complete"
            session["updated_at"] = time.time()
            if output_message_id is not None:
                session["output_message_id"] = output_message_id
            self._save()
            result = self._run_view(session)
        self._fire("complete", result)
        return result

    def interrupt(self, session_id: int, reason: str = "ended by user") -> dict | None:
        """End session early."""
        with self._lock:
            session = self._find(session_id)
            if not session or session["state"] in ("complete", "interrupted"):
                return None
            session["state"] = "interrupted"
            session["interrupt_reason"] = reason
            session["updated_at"] = time.time()
            self._save()
            result = self._run_view(session)
        self._fire("interrupt", result)
        return result

    def end_unrecoverable_run(self, session_id: int) -> None:
        """Commit an orphan's end and pending system notice in the same write."""
        with self._lock:
            session = self._find(session_id)
            if session is None or session.get("state") not in ("active", "waiting", "paused"):
                return
            before = dict(session)
            session.update(
                state="interrupted", interrupt_reason=_TEMPLATE_UNAVAILABLE, updated_at=time.time(),
            )
            session[_TEMPLATE_END_NOTICE] = f"session-template-unavailable:{uuid4().hex}"
            try:
                self._save()
            except Exception:
                session.clear()
                session.update(before)
                raise
        # Startup owns the one durable notice rather than the ordinary interrupt callback.

    def pending_template_end_notices(self) -> list[tuple[int, str, str]]:
        with self._lock:
            return [
                (session["id"], session.get("channel", "general"), session[_TEMPLATE_END_NOTICE])
                for session in self._sessions if _TEMPLATE_END_NOTICE in session
            ]

    def mark_template_end_notice_sent(self, session_id: int, notice_uid: str) -> None:
        with self._lock:
            session = self._find(session_id)
            if session is None or session.get(_TEMPLATE_END_NOTICE) != notice_uid:
                return
            del session[_TEMPLATE_END_NOTICE]
            try:
                self._save()
            except Exception:
                session[_TEMPLATE_END_NOTICE] = notice_uid
                raise

    def _find(self, session_id: int) -> dict | None:
        """Find session by ID (caller must hold lock)."""
        for s in self._sessions:
            if s["id"] == session_id:
                return s
        return None


def _validate_template_phase(phase: object, number: int, roles: set, errors: list[str]) -> bool:
    prefix = f"Phase {number}:"
    if not isinstance(phase, dict):
        errors.append(f"{prefix} must be an object")
        return False
    if not phase.get("name"):
        errors.append(f"{prefix} missing 'name'")
    participants = phase.get("participants", [])
    if not isinstance(participants, list) or len(participants) == 0:
        errors.append(f"{prefix} 'participants' must be a non-empty array")
    elif len(participants) > 4:
        errors.append(f"{prefix} too many participants ({len(participants)}, max 4)")
    for participant in (participants if isinstance(participants, list) else []):
        if participant not in roles:
            errors.append(f"{prefix} participant '{participant}' not in roles list")
    prompt = phase.get("prompt", "")
    if isinstance(prompt, str) and len(prompt) > 200:
        errors.append(f"{prefix} prompt too long ({len(prompt)} chars, max 200)")
    return bool(phase.get("is_output"))


def validate_session_template(tmpl: dict) -> list[str]:
    """Validate a session template dict. Returns list of errors (empty = valid)."""
    errors = []

    if not isinstance(tmpl, dict):
        return ["Template must be a JSON object"]

    if not tmpl.get("name") or not isinstance(tmpl.get("name"), str):
        errors.append("Missing or invalid 'name' (string required)")

    roles = tmpl.get("roles", [])
    if not isinstance(roles, list) or len(roles) == 0:
        errors.append("'roles' must be a non-empty array")
    elif len(roles) > 6:
        errors.append(f"Too many roles ({len(roles)}, max 6)")

    phases = tmpl.get("phases", [])
    if not isinstance(phases, list) or len(phases) == 0:
        errors.append("'phases' must be a non-empty array")
    elif len(phases) > 6:
        errors.append(f"Too many phases ({len(phases)}, max 6)")

    roles_set = set(roles) if isinstance(roles, list) else set()
    output_count = 0
    if isinstance(phases, list):
        for number, phase in enumerate(phases, start=1):
            if _validate_template_phase(phase, number, roles_set, errors):
                output_count += 1

    if output_count == 0 and isinstance(phases, list) and len(phases) > 0:
        errors.append("No phase marked as 'is_output: true'")
    elif output_count > 1:
        errors.append(f"Multiple phases marked as output ({output_count}, expected 1)")

    return errors


class InvalidInlineTemplate(ValueError):
    """An inline draft cannot be used as the durable definition of a run."""


def validate_inline_template(template_id: str, tmpl: dict) -> None:
    """Validate the draft and the role strings used by casting and wake prompts."""
    if not isinstance(template_id, str) or not template_id:
        raise InvalidInlineTemplate("Inline template ID must be a non-empty string")
    roles = tmpl.get("roles") if isinstance(tmpl, dict) else None
    if isinstance(roles, list) and any(not isinstance(role, str) or not role for role in roles):
        raise InvalidInlineTemplate("Inline template roles must be non-empty strings")
    try:
        errors = validate_session_template(tmpl)
    except TypeError as exc:
        raise InvalidInlineTemplate("Inline template participants must be role names") from exc
    if errors:
        raise InvalidInlineTemplate(". ".join(errors))
