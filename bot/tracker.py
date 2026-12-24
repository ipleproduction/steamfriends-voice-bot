"""Turns voice-state snapshots into stored segments, and tracks observation coverage.

The Discord layer calls:
  begin_observation()  whenever it (re)gains a trustworthy view of the guild:
                       startup, guild becoming available again, gateway RESUME or
                       re-IDENTIFY. Anything that happened while not observing is a gap.
  sync(desired)        after every voice event, with the guild's full current voice state
  mark_disconnected()  when the gateway drops or the guild becomes unavailable
  heartbeat()          periodically, to bound the gap a crash can leave unrecorded
  shutdown()           on graceful stop

Invariants:
  - at most one open segment per member
  - segments only exist inside observations: a segment left open by a crash,
    disconnect or clock discontinuity is closed at the end of the observation it
    belonged to, so unobserved time is never counted and never counted twice

A RESUME is treated as a new observation on purpose: Discord replays the missed
events, but they carry no timestamps, so the time between the drop and the
resume cannot be attributed correctly. Routine reconnects cost a second or two
of recorded gap, well inside the monthly allowance.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Iterable, Mapping

from .store import Store, VoiceState

# If wall-clock and monotonic time disagree by more than this between two
# extensions, the clock jumped (NTP correction) and the interval is not trusted.
MAX_CLOCK_SKEW_SECONDS = 30.0


@dataclass(frozen=True)
class Occupant:
    """One non-bot member found in a voice channel."""

    user_id: int
    self_mute: bool
    self_deaf: bool
    server_mute: bool
    server_deaf: bool


def desired_states(
    channels: Mapping[int, Iterable[Occupant]],
    afk_channel_id: int | None,
    excluded_channel_ids: set[int],
) -> dict[int, VoiceState]:
    """Map user_id -> VoiceState from the guild's current voice channels (bots already removed)."""
    out: dict[int, VoiceState] = {}
    for channel_id, occupants in channels.items():
        people = list(occupants)
        alone = len(people) == 1
        for o in people:
            out[o.user_id] = VoiceState(
                user_id=o.user_id,
                channel_id=channel_id,
                self_mute=o.self_mute,
                self_deaf=o.self_deaf,
                server_mute=o.server_mute,
                server_deaf=o.server_deaf,
                alone=alone,
                afk=channel_id == afk_channel_id,
                excluded=channel_id in excluded_channel_ids,
            )
    return out


class Tracker:
    def __init__(
        self,
        store: Store,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        max_silence_seconds: float = 180.0,
    ) -> None:
        self.store = store
        self.clock = clock
        self.monotonic = monotonic
        self.max_silence_seconds = max_silence_seconds
        self.observation_id: int | None = None
        self.connected = False
        # set when open segments were closed by a discontinuity; cleared by sync()
        self.needs_resync = False
        # called after a discontinuity found by heartbeat(); should sync() from a fresh snapshot
        self.on_resync: Callable[[], None] | None = None
        self._last_wall = 0.0
        self._last_mono = 0.0

    # internal -----------------------------------------------------------

    def _close_open_segments(self, at: float, reason: str) -> None:
        for seg in self.store.open_segments():
            self.store.close_segment(seg.id, at, reason)

    def _set_observation(self, obs_id: int, now: float) -> None:
        """Adopt a new observation row. Call only after its transaction committed."""
        self.observation_id = obs_id
        self._last_wall = now
        self._last_mono = self.monotonic()
        self.connected = True

    def last_observed(self) -> float | None:
        """End of the most recent observation, never later than now.

        Segments only belong to the latest observation, and after a backwards
        clock step an older observation may end in the "future"."""
        end = self.store.latest_observation_end()
        return None if end is None else min(end, self.clock())

    def _extend(self, now: float) -> bool:
        """Extend the current observation to `now`.

        Returns False (and starts a fresh observation, closing open segments at
        the last trusted moment) when the time since the last extension cannot
        be trusted: the process was frozen, or the wall clock jumped.
        """
        assert self.observation_id is not None
        mono = self.monotonic()
        wall_delta = now - self._last_wall
        mono_delta = mono - self._last_mono
        trusted = (
            0 <= wall_delta
            and mono_delta <= self.max_silence_seconds
            and abs(wall_delta - mono_delta) <= MAX_CLOCK_SKEW_SECONDS
        )
        if trusted:
            self.store.extend_observation(self.observation_id, now)
            self._last_wall = now
            self._last_mono = mono
            return True
        with self.store.transaction():
            self._close_open_segments(min(self._last_wall, now), "discontinuity")
            obs_id = self.store.open_observation(now)
        self._set_observation(obs_id, now)
        self.needs_resync = True
        return False

    # public -------------------------------------------------------------

    def begin_observation(self) -> None:
        """Start a new observation. Close anything left open at the last observed moment."""
        now = self.clock()
        with self.store.transaction():
            cutoff = self.last_observed()
            for seg in self.store.open_segments():
                end = seg.started_at if cutoff is None else cutoff
                self.store.close_segment(seg.id, end, "gap")
            obs_id = self.store.open_observation(now)
        self._set_observation(obs_id, now)
        self.needs_resync = True

    def mark_disconnected(self) -> None:
        if self.connected and self.observation_id is not None:
            self._extend(self.clock())
        self.connected = False

    def heartbeat(self, now: float | None = None) -> bool:
        """Extend the observation. Returns True when open segments were closed and
        still need a sync() from a fresh snapshot (also kept in needs_resync)."""
        if self.connected and self.observation_id is not None:
            if not self._extend(self.clock() if now is None else now) and self.on_resync:
                self.on_resync()
        return self.needs_resync

    def sync(self, desired: Mapping[int, VoiceState]) -> None:
        """Make the open segments match `desired`, splitting wherever a state changed."""
        if not self.connected or self.observation_id is None:
            return
        now = self.clock()
        with self.store.transaction():
            self._extend(now)
            kept: dict[int, VoiceState] = {}
            for seg in self.store.open_segments():
                want = desired.get(seg.user_id)
                if want is None or want != seg.state or seg.user_id in kept:
                    self.store.close_segment(seg.id, now, "change")
                else:
                    kept[seg.user_id] = seg.state
            for user_id, want in desired.items():
                if user_id not in kept:
                    self.store.insert_segment(want, now)
        self.needs_resync = False

    def shutdown(self) -> None:
        if self.observation_id is None:
            return
        if self.connected:
            self._extend(self.clock())
        end = self.last_observed()
        with self.store.transaction():
            self._close_open_segments(end if end is not None else self.clock(), "shutdown")
        self.connected = False
