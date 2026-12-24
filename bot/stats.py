"""Monthly totals and coverage (KST months)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from .config import KST
from .store import Observation, Segment

MONTH_RE = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")
# Shorter holes come from reading the clock twice, not from real outages.
MIN_GAP_SECONDS = 1.0


def parse_month(value: str) -> str:
    if not isinstance(value, str) or not MONTH_RE.fullmatch(value):
        raise ValueError("month must be YYYY-MM")
    year = int(value[:4])
    if year < 2000 or year > 9998:
        raise ValueError("month out of range")
    return value


def month_bounds(month: str) -> tuple[float, float]:
    """[start, end) of a KST calendar month as epoch seconds."""
    parse_month(month)
    year, mon = int(month[:4]), int(month[5:])
    start = datetime(year, mon, 1, tzinfo=KST)
    end = datetime(year + (mon == 12), 1 if mon == 12 else mon + 1, 1, tzinfo=KST)
    return start.timestamp(), end.timestamp()


def month_of(ts: float) -> str:
    return datetime.fromtimestamp(ts, KST).strftime("%Y-%m")


def add_months(month: str, n: int) -> str:
    parse_month(month)
    index = int(month[:4]) * 12 + int(month[5:]) - 1 + n
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def previous_month(ts: float) -> str:
    local = datetime.fromtimestamp(ts, KST)
    year, mon = (local.year - 1, 12) if local.month == 1 else (local.year, local.month - 1)
    return f"{year:04d}-{mon:02d}"


@dataclass
class MonthStats:
    month: str
    coverage: str  # complete | partial | unavailable
    observed_from: float | None
    observed_until: float | None
    missing_seconds: int
    gaps: list[tuple[float, float]] = field(default_factory=list)
    totals: dict[int, int] = field(default_factory=dict)

    def ranked(self) -> list[tuple[int, int]]:
        """(user_id, seconds) with seconds > 0, longest first, ties by user id."""
        return sorted(
            ((uid, sec) for uid, sec in self.totals.items() if sec > 0),
            key=lambda item: (-item[1], item[0]),
        )


def _merge(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def compute_month(
    month: str,
    observations: list[Observation],
    segments: list[Segment],
    first_observation_start: float | None,
    as_of: float,
    max_missing_seconds: int,
) -> MonthStats:
    """Totals and coverage of `month`.

    as_of: the latest moment the bot vouches for (now while connected, otherwise
    the end of the last observation). Open segments are counted up to as_of.
    """
    ms, me = month_bounds(month)
    if first_observation_start is None:
        return MonthStats(month, "unavailable", None, None, 0)

    range_from = max(ms, first_observation_start)
    range_until = min(me, as_of)
    if range_until <= range_from:
        return MonthStats(month, "unavailable", None, None, 0)

    covered = _merge(
        [
            (max(o.started_at, range_from), min(o.ended_at, range_until))
            for o in observations
            if o.ended_at > range_from and o.started_at < range_until
        ]
    )
    if not covered:
        return MonthStats(month, "unavailable", None, None, 0)
    gaps: list[tuple[float, float]] = []
    cursor = range_from
    for start, end in covered:
        if start - cursor >= MIN_GAP_SECONDS:
            gaps.append((cursor, start))
        cursor = max(cursor, end)
    if range_until - cursor >= MIN_GAP_SECONDS:
        gaps.append((cursor, range_until))
    missing = sum(end - start for start, end in gaps)

    seconds: dict[int, float] = {}
    for seg in segments:
        if seg.state.afk or seg.state.excluded:
            continue
        end = seg.ended_at if seg.ended_at is not None else as_of
        start = max(seg.started_at, ms)
        end = min(end, me, as_of)
        if end > start:
            seconds[seg.user_id] = seconds.get(seg.user_id, 0.0) + (end - start)

    full_month = range_from == ms and range_until == me
    coverage = "complete" if full_month and missing <= max_missing_seconds else "partial"
    return MonthStats(
        month=month,
        coverage=coverage,
        observed_from=range_from,
        observed_until=range_until,
        missing_seconds=int(round(missing)),
        gaps=gaps,
        totals={uid: int(round(sec)) for uid, sec in seconds.items()},
    )
