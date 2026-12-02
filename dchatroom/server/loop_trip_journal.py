"""Bounded local evidence for loop-guard trips, owned by one guard instance.

Trip events add evidence, Debug Job linkage updates it, and rotation removes it
at 30 days or when displaced by newer trips beyond the 1,000-record cap.
The guard should also schedule rotate() to expire records during quiet periods.
The journal has no access to chat history or Job creation.
"""

from dataclasses import asdict, dataclass, fields, replace
import json
import logging
from pathlib import Path
import re
from threading import Lock
import time

from dchatroom.common.atomic_io import atomic_write_text


RETENTION_SECONDS = 30 * 24 * 60 * 60
RECORD_LIMIT = 1_000
_FILE_LIMIT = 32 * 1024 * 1024
_TRIP_ID = re.compile(r"[0-9a-f]{64}")
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:@-]{1,128}")
_SIGNALS = frozenset({"hop_limit", "global_burst"})
log = logging.getLogger(__name__)


def _identifier(value):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError("Invalid trip identifier field")
    return value


def _integer(value, *, minimum=0):
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError("Invalid trip integer field")
    return value


def _sequence(values, limit):
    if not isinstance(values, (list, tuple)) or len(values) > limit:
        raise ValueError("Invalid trip evidence list")
    return values


def _trip_id(value):
    if not isinstance(value, str) or not _TRIP_ID.fullmatch(value):
        raise ValueError("Invalid trip ID")
    return value


@dataclass(frozen=True)
class TripRecord:
    """Metadata only. The guard supplies the stable trip ID and Unix timestamp."""

    trip_id: str
    scope_kind: str
    scope_id: str
    timestamp: float
    agents: tuple[str, ...]
    pairs: tuple[tuple[str, str], ...]
    hop_count: int
    signals: tuple[str, ...]
    message_ids: tuple[int, ...]
    debug_job_id: int | None = None

    def __post_init__(self):
        _trip_id(self.trip_id)
        if self.scope_kind not in ("job", "channel"):
            raise ValueError("Invalid trip scope kind")
        _identifier(self.scope_id)
        if type(self.timestamp) not in (int, float) or not 0 <= self.timestamp <= 253402300799:
            raise ValueError("Invalid trip timestamp")
        agents = tuple(_identifier(agent) for agent in _sequence(self.agents, 64))
        pairs = []
        for pair in _sequence(self.pairs, 64):
            if len(_sequence(pair, 2)) != 2:
                raise ValueError("Invalid trip agent pair")
            pairs.append(tuple(map(_identifier, pair)))
        ids = tuple(_integer(value) for value in _sequence(self.message_ids, 256))
        if _integer(self.hop_count) != len(ids):
            raise ValueError("Trip hop count must match the counted messages")
        signals = tuple(_identifier(signal) for signal in _sequence(self.signals, len(_SIGNALS)))
        if not signals or len(set(signals)) != len(signals) or not set(signals) <= _SIGNALS:
            raise ValueError("Invalid trip signals")
        if self.debug_job_id is not None:
            _integer(self.debug_job_id, minimum=1)
        object.__setattr__(self, "agents", agents)
        object.__setattr__(self, "pairs", tuple(pairs))
        object.__setattr__(self, "message_ids", ids)
        object.__setattr__(self, "signals", signals)


_TRIP_FIELDS = frozenset(field.name for field in fields(TripRecord))


class TripJournal:
    """Atomically persist trip snapshots for a single server process and owner."""

    def __init__(self, path, *, clock=time.time):
        self._path = Path(path)
        self._clock = clock
        self._lock = Lock()
        self._needs_quarantine = False
        try:
            self._records, clean = self._load()
        except (OSError, ValueError) as exc:
            log.warning("Starting with an empty loop-guard trip journal (%s)", exc)
            self._records, clean = {}, True
            self._needs_quarantine = True
        retained = self._retained(self._records)
        self._needs_rewrite = not clean or retained != self._records
        self._records = retained
        self.rotate()

    def _load(self):
        try:
            with self._path.open("rb") as source:
                raw = source.read(_FILE_LIMIT + 1)
        except FileNotFoundError:
            return {}, True
        if len(raw) > _FILE_LIMIT:
            raise ValueError("Trip journal exceeds its size limit")
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise ValueError("Unreadable trip journal") from exc
        if (not isinstance(payload, dict) or type(payload.get("version")) is not int
                or payload["version"] != 1 or not isinstance(payload.get("trips"), list)):
            raise ValueError("Unsupported trip journal format")

        records = {}
        skipped = 0
        clean = set(payload) == {"version", "trips"}
        for row in payload["trips"]:
            try:
                if not isinstance(row, dict):
                    raise ValueError("Invalid trip row")
                record = TripRecord(**{key: row[key] for key in _TRIP_FIELDS & row.keys()})
                if record.trip_id in records:
                    raise ValueError("Duplicate trip")
            except (TypeError, ValueError):
                skipped += 1
                continue
            records[record.trip_id] = record
            clean = clean and row.keys() <= _TRIP_FIELDS
        if skipped:
            log.warning("Skipped %d invalid loop-guard trip journal record(s)", skipped)
        return records, clean and not skipped

    def _retained(self, records):
        cutoff = self._clock() - RETENTION_SECONDS
        recent = [record for record in records.values() if record.timestamp > cutoff]
        if len(recent) > RECORD_LIMIT:
            # Stable sorting evicts the earliest insertion first on timestamp ties.
            recent = sorted(recent, key=lambda record: record.timestamp)[-RECORD_LIMIT:]
        return {record.trip_id: record for record in recent}

    def _commit(self, records):
        if self._needs_quarantine:
            if self._path.is_dir():
                raise IsADirectoryError("Trip journal path is a directory")
            backup = self._path.with_name(f"{self._path.name}.corrupt")
            try:
                self._path.replace(backup)
            except FileNotFoundError:
                pass
            self._needs_quarantine = False
        if self._needs_rewrite or records != self._records:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"version": 1, "trips": [asdict(record) for record in records.values()]}
            atomic_write_text(self._path, json.dumps(payload, separators=(",", ":")) + "\n")
            self._records = records
            self._needs_rewrite = False

    def rotate(self):
        """Remove expired records or retry on the next rotation if storage fails."""
        with self._lock:
            try:
                self._commit(self._retained(self._records))
            except OSError:
                log.exception("Could not rotate loop-guard trip journal")

    def record_trip(self, record: TripRecord) -> TripRecord | None:
        """Keep the first durable record for a trip ID and return the retained record."""
        if type(record) is not TripRecord:
            raise TypeError("Expected trip metadata")
        with self._lock:
            records = self._retained(self._records)
            existing = records.get(record.trip_id)
            if existing is None:
                records[record.trip_id] = record
                records = self._retained(records)
            elif (existing.scope_kind, existing.scope_id) != (record.scope_kind, record.scope_id):
                raise ValueError("Trip ID belongs to a different scope")
            self._commit(records)
            return records.get(record.trip_id)

    def get_trip(self, trip_id: str) -> TripRecord | None:
        _trip_id(trip_id)
        with self._lock:
            record = self._records.get(trip_id)
            if record is None or record.timestamp <= self._clock() - RETENTION_SECONDS:
                return None
            return record

    def link_debug_job(self, trip_id: str, job_id: int) -> TripRecord | None:
        """Persist a Debug Job number once, allowing retries of the same link."""
        _trip_id(trip_id)
        _integer(job_id, minimum=1)
        with self._lock:
            records = self._retained(self._records)
            record = records.get(trip_id)
            if record is not None and record.debug_job_id != job_id:
                if record.debug_job_id is not None:
                    raise ValueError("Trip already has a different Debug Job")
                record = replace(record, debug_job_id=job_id)
                records[trip_id] = record
            self._commit(records)
            return record
