"""Tracker + month computation, end to end through the store."""

from __future__ import annotations

from bot.service import StatsService
from bot.tracker import Occupant, Tracker, desired_states

from .conftest import Clock, kst

A, B, C = 101, 202, 303
GAME, CHAT, AFK, HIDDEN = 1, 2, 3, 4


def occ(uid: int, *, mute: bool = False, deaf: bool = False) -> Occupant:
    return Occupant(uid, self_mute=mute, self_deaf=deaf, server_mute=False, server_deaf=False)


class Harness:
    """Drives a Tracker the way the Discord layer does."""

    def __init__(self, store, start: float, excluded: set[int] | None = None) -> None:
        self.store = store
        self.clock = Clock(start)
        # monotonic follows the fake wall clock; silence limit off unless a test sets it
        self.tracker = Tracker(store, self.clock, monotonic=self.clock, max_silence_seconds=float("inf"))
        self.service = StatsService(store, self.tracker, 3600, self.clock)
        self.channels: dict[int, list[Occupant]] = {}
        self.excluded = excluded or set()

    def restart(self) -> None:
        """Simulate a crash: a new process with the same database."""
        self.tracker = Tracker(self.store, self.clock, monotonic=self.clock, max_silence_seconds=float("inf"))
        self.service = StatsService(self.store, self.tracker, 3600, self.clock)

    def sync(self) -> None:
        self.tracker.sync(desired_states(self.channels, AFK, self.excluded))

    def at(self, ts: float) -> "Harness":
        self.clock.set(ts)
        return self

    def put(self, channel: int, *people: Occupant) -> None:
        for members in self.channels.values():
            members[:] = [o for o in members if o.user_id not in {p.user_id for p in people}]
        self.channels.setdefault(channel, []).extend(people)
        self.channels = {c: m for c, m in self.channels.items() if m}
        self.sync()

    def leave(self, uid: int) -> None:
        for members in self.channels.values():
            members[:] = [o for o in members if o.user_id != uid]
        self.channels = {c: m for c, m in self.channels.items() if m}
        self.sync()

    def stats(self, month: str):
        return self.service.month_stats(month)


def test_join_and_leave_counts_the_stay(store):
    h = Harness(store, kst(2026, 11, 23, 10, 0))
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 23, 20, 0)).put(GAME, occ(A))
    h.at(kst(2026, 11, 23, 21, 30)).leave(A)
    assert h.stats("2026-11").totals == {A: 5400}


def test_mute_alone_and_moves_do_not_change_the_total(store):
    h = Harness(store, kst(2026, 11, 23, 10, 0))
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 23, 20, 0)).put(GAME, occ(A))
    h.at(kst(2026, 11, 23, 20, 10)).put(GAME, occ(B))  # A no longer alone
    h.at(kst(2026, 11, 23, 20, 20)).put(GAME, occ(A, mute=True))  # A mutes
    h.at(kst(2026, 11, 23, 20, 30)).put(CHAT, occ(A, deaf=True))  # A moves, deafened
    h.at(kst(2026, 11, 23, 21, 0)).leave(A)
    h.at(kst(2026, 11, 23, 21, 0)).leave(B)
    stats = h.stats("2026-11")
    assert stats.totals == {A: 3600, B: 3000}
    # every state change became its own segment, so a stricter rule can be applied later
    segs = store.segments_overlapping(0, kst(2027, 1, 1))
    a_states = [(s.state.channel_id, s.state.alone, s.state.self_mute, s.state.self_deaf) for s in segs if s.user_id == A]
    assert a_states == [
        (GAME, True, False, False),
        (GAME, False, False, False),
        (GAME, False, True, False),
        (CHAT, True, False, True),
    ]


def test_afk_and_excluded_channels_are_not_counted(store):
    h = Harness(store, kst(2026, 11, 23, 10, 0), excluded={HIDDEN})
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 23, 20, 0)).put(GAME, occ(A))
    h.at(kst(2026, 11, 23, 20, 30)).put(AFK, occ(A))
    h.at(kst(2026, 11, 23, 21, 0)).put(HIDDEN, occ(A))
    h.at(kst(2026, 11, 23, 22, 0)).put(GAME, occ(A))
    h.at(kst(2026, 11, 23, 22, 15)).leave(A)
    assert h.stats("2026-11").totals == {A: 1800 + 900}


def test_excluding_a_channel_applies_from_now_on(store):
    h = Harness(store, kst(2026, 11, 23, 10, 0))
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 23, 20, 0)).put(GAME, occ(A))
    h.at(kst(2026, 11, 23, 20, 30))
    h.excluded.add(GAME)
    h.sync()
    h.at(kst(2026, 11, 23, 21, 0)).leave(A)
    assert h.stats("2026-11").totals == {A: 1800}


def test_stay_across_midnight_is_split_at_the_month_boundary(store):
    h = Harness(store, kst(2026, 11, 1, 0, 0))
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 30, 23, 0)).put(GAME, occ(A))
    h.at(kst(2026, 12, 1, 1, 0)).leave(A)
    assert h.stats("2026-11").totals == {A: 3600}
    assert h.stats("2026-12").totals == {A: 3600}


def test_crash_closes_open_stays_at_last_heartbeat_and_records_the_gap(store):
    h = Harness(store, kst(2026, 11, 1, 0, 0))
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 10, 20, 0)).put(GAME, occ(A), occ(B))
    h.at(kst(2026, 11, 10, 20, 30))
    h.tracker.heartbeat()
    # process dies here; comes back 10 minutes later, A and B still in voice
    h.restart()
    h.at(kst(2026, 11, 10, 20, 40))
    h.tracker.begin_observation()
    h.sync()
    h.at(kst(2026, 11, 10, 21, 0)).leave(A)
    h.leave(B)
    h.at(kst(2026, 12, 1, 9, 0))
    stats = h.stats("2026-11")
    assert stats.totals == {A: 1800 + 1200, B: 1800 + 1200}
    assert stats.gaps == [(kst(2026, 11, 10, 20, 30), kst(2026, 11, 10, 20, 40))]
    assert stats.missing_seconds == 600
    assert stats.coverage == "complete"  # 10 minutes is within the 60 minute allowance


def test_restart_twice_never_counts_twice(store):
    h = Harness(store, kst(2026, 11, 1, 0, 0))
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 10, 20, 0)).put(GAME, occ(A))
    for minute in (10, 20):
        h.at(kst(2026, 11, 10, 20, minute))
        h.tracker.heartbeat()
        h.restart()
        h.tracker.begin_observation()
        h.sync()
    h.at(kst(2026, 11, 10, 20, 30)).leave(A)
    assert h.stats("2026-11").totals == {A: 1800}
    assert len(store.open_segments()) == 0


def test_resume_is_a_short_gap_and_replayed_leaves_are_not_credited(store):
    h = Harness(store, kst(2026, 11, 1, 0, 0))
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 10, 20, 0)).put(GAME, occ(A), occ(B))
    h.at(kst(2026, 11, 10, 20, 10))
    h.tracker.mark_disconnected()
    # B leaves during the outage; the replayed event arrives while not observing
    h.at(kst(2026, 11, 10, 20, 11)).leave(B)
    h.at(kst(2026, 11, 10, 20, 15))
    h.tracker.begin_observation()  # what on_resumed does
    h.sync()
    h.at(kst(2026, 11, 10, 20, 30)).leave(A)
    h.at(kst(2026, 12, 1, 9, 0))
    stats = h.stats("2026-11")
    assert stats.totals == {A: 600 + 900, B: 600}
    assert stats.missing_seconds == 300


def test_reidentify_after_disconnect_is_a_gap(store):
    h = Harness(store, kst(2026, 11, 1, 0, 0))
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 10, 20, 0)).put(GAME, occ(A))
    h.at(kst(2026, 11, 10, 20, 5))
    h.tracker.mark_disconnected()
    h.at(kst(2026, 11, 10, 20, 15))
    h.tracker.begin_observation()  # RESUME failed, fresh session
    h.sync()
    h.at(kst(2026, 11, 10, 20, 30)).leave(A)
    h.at(kst(2026, 12, 1, 9, 0))
    stats = h.stats("2026-11")
    assert stats.totals == {A: 300 + 900}
    assert stats.missing_seconds == 600


def test_events_while_disconnected_are_ignored(store):
    h = Harness(store, kst(2026, 11, 1, 0, 0))
    h.tracker.begin_observation()
    h.tracker.mark_disconnected()
    h.at(kst(2026, 11, 10, 20, 0)).put(GAME, occ(A))
    assert store.open_segments() == []


def test_shutdown_closes_everything(store):
    h = Harness(store, kst(2026, 11, 1, 0, 0))
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 10, 20, 0)).put(GAME, occ(A))
    h.at(kst(2026, 11, 10, 20, 45))
    h.tracker.shutdown()
    assert store.open_segments() == []
    h.at(kst(2026, 11, 10, 23, 0))
    assert h.stats("2026-11").totals == {A: 2700}


def test_duplicate_open_segments_are_repaired(store):
    h = Harness(store, kst(2026, 11, 1, 0, 0))
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 10, 20, 0)).put(GAME, occ(A))
    # corrupt state: a second open row for the same member
    state = store.open_segments()[0].state
    store.insert_segment(state, kst(2026, 11, 10, 20, 0))
    h.at(kst(2026, 11, 10, 20, 10)).sync()
    assert len(store.open_segments()) == 1


def test_open_stay_counts_up_to_now_while_connected(store):
    h = Harness(store, kst(2026, 11, 23, 10, 0))
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 23, 20, 0)).put(GAME, occ(A))
    h.at(kst(2026, 11, 23, 20, 20))
    stats = h.stats("2026-11")
    assert stats.totals == {A: 1200}
    assert stats.coverage == "partial"  # month still running and started mid-month


def test_open_stay_stops_at_last_observation_while_disconnected(store):
    h = Harness(store, kst(2026, 11, 23, 10, 0))
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 23, 20, 0)).put(GAME, occ(A))
    h.at(kst(2026, 11, 23, 20, 20))
    h.tracker.mark_disconnected()
    h.at(kst(2026, 11, 23, 23, 0))
    assert h.stats("2026-11").totals == {A: 1200}


def test_frozen_process_or_clock_jump_becomes_a_gap(store):
    h = Harness(store, kst(2026, 11, 10, 19, 59))
    h.tracker.max_silence_seconds = 180
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 10, 20, 0)).put(GAME, occ(A))
    h.at(kst(2026, 11, 10, 20, 1))
    assert h.tracker.heartbeat() is False
    h.at(kst(2026, 11, 10, 20, 30))  # 29 minutes without a heartbeat
    assert h.tracker.heartbeat() is True  # caller must resync
    h.sync()
    assert h.tracker.needs_resync is False
    h.at(kst(2026, 11, 10, 20, 31)).sync()
    h.at(kst(2026, 11, 10, 20, 32)).leave(A)
    h.at(kst(2026, 11, 10, 20, 33)).sync()
    stats = h.stats("2026-11")
    assert stats.totals == {A: 60 + 120}
    assert stats.gaps == [(kst(2026, 11, 10, 20, 1), kst(2026, 11, 10, 20, 30))]


def test_wall_clock_jump_without_monotonic_progress_is_a_gap(store):
    h = Harness(store, kst(2026, 11, 1, 0, 0))
    mono = Clock(1000.0)
    h.tracker.monotonic = mono
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 10, 20, 0))
    mono.advance(60)
    h.put(GAME, occ(A))  # wall jumped days but only 60 s really passed
    h.at(kst(2026, 11, 10, 20, 10))
    mono.advance(600)
    h.leave(A)
    stats = h.stats("2026-11")
    assert stats.totals == {A: 600}


def test_backwards_clock_across_restart_does_not_double_count(store):
    h = Harness(store, kst(2026, 11, 1, 0, 0))
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 10, 20, 0)).put(GAME, occ(A))
    h.at(kst(2026, 11, 10, 20, 30))
    h.tracker.heartbeat()
    h.restart()
    h.at(kst(2026, 11, 10, 20, 20))  # clock went back 10 minutes
    h.tracker.begin_observation()
    h.sync()
    h.at(kst(2026, 11, 10, 20, 40)).leave(A)
    assert h.stats("2026-11").totals == {A: 1200 + 1200}


def test_shutdown_after_backwards_clock_step_uses_the_latest_observation(store):
    h = Harness(store, kst(2026, 11, 11, 20, 0))  # wall clock is a day ahead
    mono = Clock(0.0)
    h.tracker.monotonic = mono
    h.tracker.begin_observation()
    mono.advance(60)
    h.at(kst(2026, 11, 11, 20, 1))
    h.tracker.heartbeat()
    mono.advance(60)
    h.at(kst(2026, 11, 10, 20, 20)).put(GAME, occ(A))  # NTP stepped the clock back a day
    mono.advance(300)
    h.at(kst(2026, 11, 10, 20, 25))
    h.tracker.shutdown()
    segs = store.segments_overlapping(0, kst(2027, 1, 1))
    assert [s.ended_at - s.started_at for s in segs] == [300]


def test_discontinuity_found_by_heartbeat_resyncs_immediately(store):
    h = Harness(store, kst(2026, 11, 10, 19, 59))
    h.tracker.max_silence_seconds = 180
    h.tracker.on_resync = h.sync
    h.tracker.begin_observation()
    h.at(kst(2026, 11, 10, 20, 0)).put(GAME, occ(A))
    h.at(kst(2026, 11, 10, 20, 30))
    assert h.tracker.heartbeat() is False  # the callback already reopened A
    assert [s.user_id for s in store.open_segments()] == [A]
    assert store.open_segments()[0].started_at == kst(2026, 11, 10, 20, 30)
