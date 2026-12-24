"""Monthly ranking post: due once per month, at most one message per month.

State per month (announcements table):
  missing  -> not attempted yet (or the last attempt failed for certain)
  posting  -> a send was started; it may or may not have reached Discord
  posted   -> message id recorded
  skipped  -> nothing to announce (no observation in that month)

Before every send the target channel (and the channel of an unfinished earlier
attempt) is searched for our footer marker, so a crash or a lost database write
between "send" and "record" never produces a second post.

Months missed while the bot was down are posted oldest first, one per call,
looking back at most CATCH_UP_MONTHS months.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Protocol

from .config import KST
from .report import ANNOUNCE_MARKER, Ranking
from .stats import MonthStats, add_months, previous_month
from .store import Store

log = logging.getLogger(__name__)

ANNOUNCE_CHANNEL_KEY = "announce_channel_id"
CATCH_UP_MONTHS = 3


class PermanentSendError(Exception):
    """The post certainly did not happen (channel gone, no permission)."""


class LookupUnavailable(Exception):
    """The channel exists but its history cannot be read, so an earlier post may be there."""


class Poster(Protocol):
    async def send(self, channel_id: int, ranking: Ranking) -> int:
        """Post the ranking, return the message id. Raise PermanentSendError when
        the message certainly was not created."""
        ...

    async def find(self, channel_id: int, marker: str) -> int | None:
        """Return the id of our earlier message carrying `marker`, if any.
        Return None when the channel no longer exists; raise LookupUnavailable
        when it exists but cannot be read."""
        ...


@dataclass(frozen=True)
class AnnounceResult:
    month: str
    outcome: str  # already | skipped | no_channel | posted | recovered


class Announcer:
    def __init__(
        self,
        store: Store,
        poster: Poster,
        month_stats: Callable[[str], MonthStats],
        build_ranking: Callable[[MonthStats], Ranking],
        first_month: Callable[[], str | None],
        announce_hour_kst: int,
        clock: Callable[[], float],
    ) -> None:
        self.store = store
        self.poster = poster
        self.month_stats = month_stats
        self.build_ranking = build_ranking
        self.first_month = first_month
        self.announce_hour_kst = announce_hour_kst
        self.clock = clock
        self._lock = asyncio.Lock()

    def due_month(self, now: float) -> str:
        """Latest month that may be announced now: last month once the 1st at the
        announce hour has passed, otherwise the month before."""
        local = datetime.fromtimestamp(now, KST)
        if local.day == 1 and local.hour < self.announce_hour_kst:
            return add_months(previous_month(now), -1)
        return previous_month(now)

    def pending_months(self, now: float) -> list[str]:
        latest = self.due_month(now)
        first = self.first_month()
        if first is None or first > latest:
            return []
        start = max(first, add_months(latest, -(CATCH_UP_MONTHS - 1)))
        months = []
        month = start
        while month <= latest:
            existing = self.store.get_announcement(month)
            if existing is None or existing.state == "posting":
                months.append(month)
            month = add_months(month, 1)
        return months

    async def run_once(self) -> AnnounceResult | None:
        """Handle the oldest pending month. None when nothing has ever been observed."""
        async with self._lock:
            now = self.clock()
            latest = self.due_month(now)
            if self.first_month() is None:
                return None
            pending = self.pending_months(now)
            if not pending:
                return AnnounceResult(latest, "already")
            return await self._announce(pending[0])

    async def _announce(self, month: str) -> AnnounceResult:
        existing = self.store.get_announcement(month)
        stats = self.month_stats(month)
        if stats.coverage == "unavailable":
            self.store.set_announcement(month, "skipped", self.clock())
            log.info("announcement for %s skipped: no observation in that month", month)
            return AnnounceResult(month, "skipped")

        raw_channel = self.store.get_setting(ANNOUNCE_CHANNEL_KEY)
        channel_id = int(raw_channel) if raw_channel else None

        marker = f"{ANNOUNCE_MARKER}{month}"
        candidates: list[int] = []
        if existing is not None and existing.channel_id:
            candidates.append(existing.channel_id)
        if channel_id is not None and channel_id not in candidates:
            candidates.append(channel_id)
        for candidate in candidates:
            try:
                found = await self.poster.find(candidate, marker)
            except LookupUnavailable:
                if existing is not None and existing.state == "posting" and candidate == existing.channel_id:
                    # an earlier attempt may have landed there; never risk a second post
                    raise
                found = None
            if found is not None:
                self.store.set_announcement(month, "posted", self.clock(), candidate, found)
                return AnnounceResult(month, "recovered")

        if channel_id is None:
            return AnnounceResult(month, "no_channel")

        self.store.set_announcement(month, "posting", self.clock(), channel_id)
        try:
            message_id = await self.poster.send(channel_id, self.build_ranking(stats))
        except PermanentSendError:
            self.store.delete_announcement(month)
            raise
        self.store.set_announcement(month, "posted", self.clock(), channel_id, message_id)
        log.info("announced %s in channel %s (message %s)", month, channel_id, message_id)
        return AnnounceResult(month, "posted")
