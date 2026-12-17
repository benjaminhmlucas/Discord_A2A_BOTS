import math
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace

from bridge_contracts import LIMIT_TYPES, reset_time

STATUSES = frozenset({"allowed", "warning", "rejected"})
LIMIT_REASONS = frozenset({"usage_limited", "rate_limited"})
CLAUDE_STATUSES = {"allowed": "allowed", "allowed_warning": "warning", "rejected": "rejected"}
BACKOFF = {"rate_limited": (60, 900), "usage_limited": (900, 21600)}
HELD_UNTIL_SUCCESS = frozenset({"prepaid_credit"})
DEFAULT_TTL = 600


@dataclass(frozen=True)
class Observation:
    window: str
    status: str
    utilization: float | None = None
    resets_at: int | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.window not in LIMIT_TYPES or self.status not in STATUSES:
            raise ValueError("Invalid usage observation")
        if self.utilization is not None and not (
            type(self.utilization) is float and 0.0 <= self.utilization <= 1.0
        ):
            raise ValueError("Invalid usage utilization")
        if self.resets_at is not None and reset_time(self.resets_at) != self.resets_at:
            raise ValueError("Invalid usage reset time")
        if (self.status == "rejected") != (self.reason in LIMIT_REASONS):
            raise ValueError("Invalid usage rejection reason")


@dataclass(frozen=True)
class Eligibility:
    state: str
    reason: str | None = None
    until: int | None = None
    utilization: float | None = None

    def summary(self) -> dict[str, object]:
        return {
            "state": self.state,
            "reason": self.reason,
            "until": self.until,
            "utilization": self.utilization,
        }


class Reply(str):
    usage: tuple[Observation, ...]

    def __new__(cls, text: str, usage: tuple[Observation, ...] = ()) -> "Reply":
        reply = super().__new__(cls, text)
        reply.usage = usage
        return reply


def fraction(value: object) -> float | None:
    if not isinstance(value, int | float) or isinstance(value, bool):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if not 0 <= value <= 1:
        return None
    return float(value)


def merge(old: Observation | None, new: Observation) -> Observation:
    if old is None or old.status != new.status:
        return new
    return replace(
        new,
        utilization=old.utilization if new.utilization is None else new.utilization,
        resets_at=old.resets_at if new.resets_at is None else new.resets_at,
    )


def claude_observation(info: object) -> Observation | None:
    if not isinstance(info, dict):
        return None
    raw = info.get("status")
    status = CLAUDE_STATUSES.get(raw) if isinstance(raw, str) else None
    if status is None:
        return None
    kind = info.get("rateLimitType")
    return Observation(
        kind if isinstance(kind, str) and kind in LIMIT_TYPES else "unknown",
        status,
        fraction(info.get("utilization")),
        reset_time(info.get("resetsAt")),
        "usage_limited" if status == "rejected" else None,
    )


def backoff(reason: str, strikes: int) -> int:
    base, ceiling = BACKOFF[reason]
    return int(min(ceiling, base * 2 ** min(max(strikes, 1) - 1, 16)))


class Usage:
    def __init__(self, path: str, ttl: int = DEFAULT_TTL):
        self.path, self.ttl = str(path), ttl
        with self.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS provider_usage(bot INTEGER, window TEXT, status TEXT, "
                "utilization REAL, resets_at INTEGER, reason TEXT, observed_at REAL, "
                "source TEXT, strikes INTEGER, PRIMARY KEY(bot, window))"
            )

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def record(
        self, bot: int, observations: Iterable[Observation], source: str, now: float | None = None
    ) -> None:
        now = time.time() if now is None else now
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for item in observations:
                old = db.execute(
                    "SELECT * FROM provider_usage WHERE bot=? AND window=?", (bot, item.window)
                ).fetchone()
                same = old is not None and old["status"] == item.status
                fresh = same and now - old["observed_at"] <= self.ttl
                utilization = item.utilization
                resets_at = item.resets_at
                if fresh and utilization is None:
                    utilization = old["utilization"]
                if same and resets_at is None:
                    resets_at = old["resets_at"]
                if resets_at is not None and resets_at <= now:
                    resets_at = None
                strikes = old["strikes"] + 1 if same and item.status == "rejected" else 1
                db.execute(
                    "INSERT OR REPLACE INTO provider_usage VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        bot,
                        item.window,
                        item.status,
                        utilization,
                        resets_at,
                        item.reason,
                        now,
                        source,
                        strikes,
                    ),
                )

    def succeeded(
        self, bot: int, observations: Iterable[Observation], source: str, now: float | None = None
    ) -> None:
        self.record(bot, [item for item in observations if item.status != "rejected"], source, now)
        with self.connect() as db:
            db.execute("DELETE FROM provider_usage WHERE bot=? AND status='rejected'", (bot,))

    def eligibility(self, bot: int, now: float | None = None) -> Eligibility:
        now = time.time() if now is None else now
        with self.connect() as db:
            rows = db.execute("SELECT * FROM provider_usage WHERE bot=?", (bot,)).fetchall()
        limited: list[tuple[int | None, str]] = []
        warnings: list[float | None] = []
        allowed = False
        for row in rows:
            if row["status"] == "rejected":
                if row["resets_at"] is not None:
                    until = row["resets_at"]
                elif row["window"] in HELD_UNTIL_SUCCESS:
                    until = None
                else:
                    until = int(row["observed_at"] + backoff(row["reason"], row["strikes"]))
                if until is None or now < until:
                    limited.append((until, row["reason"]))
            elif now - row["observed_at"] <= self.ttl:
                if row["status"] == "warning":
                    warnings.append(row["utilization"])
                else:
                    allowed = True
        if limited:
            held = [entry for entry in limited if entry[0] is None]
            until, reason = held[0] if held else max(limited, key=lambda entry: entry[0] or 0)
            return Eligibility("limited", reason, until)
        if warnings:
            known = [value for value in warnings if value is not None]
            return Eligibility("warning", utilization=max(known) if known else None)
        return Eligibility("ok" if allowed else "unknown")


def choose(
    order: Sequence[int],
    available: Callable[[int], bool],
    eligibility: Callable[[int], Eligibility],
    exhausted: Callable[[int], bool],
) -> tuple[int | None, list[tuple[int, str, int | None]]]:
    skipped: list[tuple[int, str, int | None]] = []
    warned: list[tuple[float, int, int]] = []
    for position, bot in enumerate(order):
        if not available(bot):
            skipped.append((bot, "bot_offline", None))
            continue
        if exhausted(bot):
            skipped.append((bot, "admission_limited", None))
            continue
        status = eligibility(bot)
        if status.state == "limited":
            skipped.append((bot, str(status.reason), status.until))
        elif status.state == "warning":
            score = math.inf if status.utilization is None else status.utilization
            warned.append((score, position, bot))
            skipped.append((bot, "usage_warning", None))
        else:
            return bot, skipped
    if warned:
        chosen = min(warned)[2]
        return chosen, [entry for entry in skipped if entry[0] != chosen]
    return None, skipped
