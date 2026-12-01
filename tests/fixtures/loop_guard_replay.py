"""Synthetic policy oracle and burst calibration. Never imports or wakes the app."""

from argparse import ArgumentParser
from collections import deque
from dataclasses import dataclass, field

RECEIPT_LIMIT = 256
EXCLUDED = frozenset({"watchdog", "schedule", "system", "session-turn", "assignment"})

CHANNEL = ("channel", "channel-a")
JOB_A = ("job", "job-a")
JOB_B = ("job", "job-b")


@dataclass(frozen=True)
class Wake:
    second: float
    scope: tuple[str, str]
    event_id: int
    generation: int
    sender: str
    recipients: tuple[str, ...]
    kind: str = "mention"


@dataclass
class Lifetime:
    generation: int = 0
    open: bool = True
    activated: bool = False
    closed_once: bool = False
    reviews: set[int] = field(default_factory=set)


@dataclass
class ScopeBudget:
    hops: int = 0
    paused: bool = False
    receipts: deque[int] = field(default_factory=lambda: deque(maxlen=RECEIPT_LIMIT))

    def reset(self):
        self.hops = 0
        self.paused = False


class UpstreamAuthority:
    """Models facts the real upstream receipt/lifecycle owner must durably supply."""

    def __init__(self):
        self.lifetimes = {}
        self.receipts = set()

    def lifetime(self, scope):
        return self.lifetimes.setdefault(scope, Lifetime())

    def admit(self, wake):
        lifetime = self.lifetime(wake.scope)
        if not lifetime.open or wake.generation != lifetime.generation:
            return "stale"
        receipt = (wake.scope, wake.event_id)
        if receipt in self.receipts:
            return "duplicate"
        self.receipts.add(receipt)
        return None


class Replay:
    """Reference policy, with injected synthetic times and no I/O or live delivery."""

    def __init__(
        self, *, hop_limit: int, burst=None, upstream=None, count_recipients=True
    ):
        if hop_limit < 1:
            raise ValueError("The replay hop limit must be positive")
        self.hop_limit = hop_limit
        self.upstream = upstream
        self.live = {}
        self.burst = burst
        self.wake_times = deque()
        self.count_recipients = count_recipients

    def budget(self, scope):
        return self.live.setdefault(scope, ScopeBudget())

    def route(self, wake):
        if wake.kind in EXCLUDED or not wake.recipients:
            return "excluded"
        if self.upstream:
            verdict = self.upstream.admit(wake)
            if verdict:
                return verdict
        budget = self.budget(wake.scope)
        if wake.event_id in budget.receipts:
            return "duplicate"
        budget.receipts.append(wake.event_id)
        if budget.paused:
            return "paused"
        if budget.hops >= self.hop_limit:
            budget.paused = True
            return "scope-trip"
        if self.burst:
            ceiling, window = self.burst
            while self.wake_times and self.wake_times[0] <= wake.second - window:
                self.wake_times.popleft()
            # Preflight a resolved fan-out atomically. Only admitted wakes use capacity.
            cost = len(wake.recipients) if self.count_recipients else 1
            if len(self.wake_times) + cost > ceiling:
                return "burst"
            self.wake_times.extend([wake.second] * cost)
        budget.hops += 1
        return "allow"

    def human_reset(self, scope, *, authorized):
        if authorized:
            self.budget(scope).reset()
        return authorized

    def activate(self, scope):
        lifetime = self.upstream.lifetime(scope)
        if lifetime.activated:
            return False
        lifetime.activated = True
        self.budget(scope).reset()
        return True

    def review(self, scope, recorded_cycle):
        reviews = self.upstream.lifetime(scope).reviews
        if recorded_cycle in reviews or len(reviews) == 3:
            return False
        reviews.add(recorded_cycle)
        self.budget(scope).reset()
        return True

    def close_job(self, scope):
        lifetime = self.upstream.lifetime(scope)
        first_close = not lifetime.closed_once
        lifetime.closed_once = True
        lifetime.open = False
        self.live.pop(scope, None)
        return first_close

    def reopen_job(self, scope):
        lifetime = self.upstream.lifetime(scope)
        lifetime.open = True
        lifetime.generation += 1
        self.budget(scope).reset()

    def delete_channel(self, scope):
        self.upstream.lifetime(scope).open = False
        self.live.pop(scope, None)


def event(
    index, *, second=None, scope=CHANNEL, generation=0, recipients=1, kind="mention"
):
    sender = "agent-a" if index % 2 else "agent-b"
    targets = (
        "agent-b" if index % 2 else "agent-a",
        *("observer-" + str(i) for i in range(1, recipients)),
    )
    return Wake(
        index if second is None else second,
        scope,
        index,
        generation,
        sender=sender,
        recipients=targets[:recipients],
        kind=kind,
    )


def sequence(count, *, spacing, scopes, start=0, initial_id=0, recipients=1):
    return [
        event(
            initial_id + i,
            second=start + spacing * i,
            scope=scopes[i % len(scopes)],
            recipients=recipients,
        )
        for i in range(count)
    ]


def workloads():
    breadth = [("job", f"spread-{n}") for n in range(16)]
    team = [CHANNEL, JOB_A, JOB_B, ("job", "job-c")]
    return {
        "healthy-146-paced": sequence(60, spacing=180, scopes=team),
        "healthy-fanout": sequence(13, spacing=2, scopes=team, recipients=4),
        "healthy-two-waves": (
            sequence(10, spacing=1, scopes=team, recipients=4)
            + sequence(
                10, spacing=1, scopes=team, start=65, initial_id=10, recipients=4
            )
        ),
        "loop-fast": sequence(150, spacing=0.2, scopes=breadth),
        "loop-fanout": sequence(25, spacing=0.2, scopes=breadth, recipients=4),
        "loop-moderate": sequence(120, spacing=0.8, scopes=breadth),
        "loop-slow": sequence(120, spacing=2, scopes=breadth),
    }


def measure(events, burst, *, hop_limit: int, count_recipients=True):
    replay = Replay(
        hop_limit=hop_limit,
        burst=burst,
        upstream=UpstreamAuthority(),
        count_recipients=count_recipients,
    )
    blocked = 0
    first = None
    for wake in events:
        if replay.route(wake) == "burst":
            blocked += len(wake.recipients)
            if first is None:
                first = wake.second
    return blocked, first


def print_matrix(hop_limit: int):
    cases = workloads()
    print(f"Per-scope fixture hop limit: {hop_limit}")
    print("ceiling/window | " + " | ".join(cases))
    print("Cells count only burst refusals: recipient wakes @ second of first refusal.")
    for burst in ((40, 60), (60, 30), (60, 60), (60, 120), (80, 60)):
        cells = []
        for events in cases.values():
            blocked, first = measure(events, burst, hop_limit=hop_limit)
            cells.append(f"{blocked} @ {first:g}" if first is not None else "0")
        print(f"{burst[0]}/{burst[1]}s | " + " | ".join(cells))
    print(
        "60/60s per-event fallback, fan-out blocked:",
        measure(
            cases["loop-fanout"], (60, 60), hop_limit=hop_limit, count_recipients=False
        )[0],
    )


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--hop-limit", type=int, required=True)
    print_matrix(parser.parse_args().hop_limit)
