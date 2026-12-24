"""Glue between the store, the tracker and the month computation."""

from __future__ import annotations

from typing import Callable

from .stats import MonthStats, compute_month, month_bounds
from .store import Store
from .tracker import Tracker


class StatsService:
    def __init__(
        self,
        store: Store,
        tracker: Tracker,
        max_missing_seconds: int,
        clock: Callable[[], float],
    ) -> None:
        self.store = store
        self.tracker = tracker
        self.max_missing_seconds = max_missing_seconds
        self.clock = clock

    def as_of(self) -> float:
        """Latest moment the bot vouches for."""
        if self.tracker.connected:
            now = self.clock()
            self.tracker.heartbeat(now)
            return now
        last = self.tracker.last_observed()
        return last if last is not None else self.clock()

    def month_stats(self, month: str) -> MonthStats:
        as_of = self.as_of()
        start, end = month_bounds(month)
        return compute_month(
            month=month,
            observations=self.store.observations_overlapping(start, end),
            segments=self.store.segments_overlapping(start, end),
            first_observation_start=self.store.first_observation_start(),
            as_of=as_of,
            max_missing_seconds=self.max_missing_seconds,
        )

    def names_for(self, stats: MonthStats) -> dict[int, str]:
        return self.store.names(stats.totals.keys())
