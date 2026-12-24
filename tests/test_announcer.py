from __future__ import annotations

import pytest

from bot.announcer import ANNOUNCE_CHANNEL_KEY, Announcer, LookupUnavailable, PermanentSendError
from bot.report import ANNOUNCE_MARKER, ranking
from bot.stats import MonthStats

from .conftest import Clock, kst

CHANNEL = 555
OTHER_CHANNEL = 777


class FakePoster:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.existing: dict[tuple[int, str], int] = {}
        self.fail_after_send = False
        self.fail_before_send = False

    async def send(self, channel_id, r):
        if self.fail_before_send:
            raise PermanentSendError("channel deleted")
        self.sent.append((channel_id, r.title))
        message_id = 1000 + len(self.sent)
        self.existing[(channel_id, r.footer)] = message_id
        if self.fail_after_send:
            raise ConnectionError("dropped after Discord accepted the message")
        return message_id

    async def find(self, channel_id, marker):
        for (cid, footer), message_id in self.existing.items():
            if cid == channel_id and marker in footer:
                return message_id
        return None


def make(store, now: float, coverage: str = "complete", first_month: str | None = "2026-11"):
    clock = Clock(now)
    poster = FakePoster()

    def month_stats(month: str) -> MonthStats:
        observed = coverage != "unavailable"
        return MonthStats(month, coverage, 0.0 if observed else None, 1.0 if observed else None, 0, totals={7: 3600})

    announcer = Announcer(
        store=store,
        poster=poster,
        month_stats=month_stats,
        build_ranking=lambda s: ranking(s, {7: "멤버A"}, 10),
        first_month=lambda: first_month,
        announce_hour_kst=9,
        clock=clock,
    )
    return announcer, poster, clock


async def test_not_due_before_nine_on_the_first(store):
    store.set_setting(ANNOUNCE_CHANNEL_KEY, str(CHANNEL))
    announcer, poster, clock = make(store, kst(2026, 12, 1, 8, 59))
    await announcer.run_once()
    assert poster.sent == []
    clock.set(kst(2026, 12, 1, 9, 0))
    result = await announcer.run_once()
    assert result is not None and (result.month, result.outcome) == ("2026-11", "posted")
    assert len(poster.sent) == 1


async def test_nothing_observed_yet_does_nothing(store):
    announcer, poster, _ = make(store, kst(2026, 12, 1, 9, 0), first_month=None)
    assert await announcer.run_once() is None


async def test_posts_once_per_month_even_when_retried(store):
    store.set_setting(ANNOUNCE_CHANNEL_KEY, str(CHANNEL))
    announcer, poster, clock = make(store, kst(2026, 12, 1, 9, 0))
    await announcer.run_once()
    for minutes in range(1, 5):
        clock.set(kst(2026, 12, 1, 9, minutes))
        result = await announcer.run_once()
        assert result is not None and result.outcome == "already"
    assert len(poster.sent) == 1


async def test_late_start_posts_the_missed_announcement(store):
    store.set_setting(ANNOUNCE_CHANNEL_KEY, str(CHANNEL))
    announcer, poster, _ = make(store, kst(2026, 12, 3, 15, 0))
    result = await announcer.run_once()
    assert result is not None and (result.month, result.outcome) == ("2026-11", "posted")


async def test_several_missed_months_are_posted_oldest_first(store):
    store.set_setting(ANNOUNCE_CHANNEL_KEY, str(CHANNEL))
    announcer, poster, _ = make(store, kst(2027, 1, 5, 12, 0), first_month="2026-11")
    months = [(await announcer.run_once()).month for _ in range(3)]
    assert months == ["2026-11", "2026-12", "2026-12"]
    assert [title for _, title in poster.sent] == [
        "2026년 11월 음성방 체류시간 TOP 10",
        "2026년 12월 음성방 체류시간 TOP 10",
    ]


async def test_catch_up_is_limited_to_three_months(store):
    store.set_setting(ANNOUNCE_CHANNEL_KEY, str(CHANNEL))
    announcer, poster, _ = make(store, kst(2027, 6, 2, 12, 0), first_month="2026-11")
    assert announcer.pending_months(kst(2027, 6, 2, 12, 0)) == ["2027-03", "2027-04", "2027-05"]


async def test_crash_after_send_is_recovered_without_a_second_post(store):
    store.set_setting(ANNOUNCE_CHANNEL_KEY, str(CHANNEL))
    announcer, poster, clock = make(store, kst(2026, 12, 1, 9, 0))
    poster.fail_after_send = True
    with pytest.raises(ConnectionError):
        await announcer.run_once()
    assert store.get_announcement("2026-11").state == "posting"
    poster.fail_after_send = False
    clock.set(kst(2026, 12, 1, 9, 10))
    result = await announcer.run_once()
    assert result is not None and result.outcome == "recovered"
    assert len(poster.sent) == 1
    assert store.get_announcement("2026-11").state == "posted"


async def test_lost_database_write_still_finds_the_earlier_post(store):
    store.set_setting(ANNOUNCE_CHANNEL_KEY, str(CHANNEL))
    announcer, poster, _ = make(store, kst(2026, 12, 1, 9, 0))
    await announcer.run_once()
    store.delete_announcement("2026-11")  # e.g. power cut rolled the row back
    result = await announcer.run_once()
    assert result is not None and result.outcome == "recovered"
    assert len(poster.sent) == 1


async def test_send_that_never_arrived_is_retried(store):
    store.set_setting(ANNOUNCE_CHANNEL_KEY, str(CHANNEL))
    announcer, poster, _ = make(store, kst(2026, 12, 1, 9, 0))
    store.set_announcement("2026-11", "posting", 0.0, CHANNEL)
    result = await announcer.run_once()
    assert result is not None and result.outcome == "posted"
    assert len(poster.sent) == 1


async def test_definite_failure_unsticks_and_a_new_channel_works(store):
    store.set_setting(ANNOUNCE_CHANNEL_KEY, str(CHANNEL))
    announcer, poster, _ = make(store, kst(2026, 12, 1, 9, 0))
    poster.fail_before_send = True
    with pytest.raises(PermanentSendError):
        await announcer.run_once()
    assert store.get_announcement("2026-11") is None
    poster.fail_before_send = False
    store.set_setting(ANNOUNCE_CHANNEL_KEY, str(OTHER_CHANNEL))
    result = await announcer.run_once()
    assert result is not None and result.outcome == "posted"
    assert poster.sent[0][0] == OTHER_CHANNEL


async def test_without_channel_waits_until_one_is_set(store):
    announcer, poster, _ = make(store, kst(2026, 12, 1, 9, 0))
    result = await announcer.run_once()
    assert result is not None and result.outcome == "no_channel"
    store.set_setting(ANNOUNCE_CHANNEL_KEY, str(CHANNEL))
    result = await announcer.run_once()
    assert result is not None and result.outcome == "posted"


async def test_month_without_observation_is_skipped(store):
    store.set_setting(ANNOUNCE_CHANNEL_KEY, str(CHANNEL))
    announcer, poster, _ = make(store, kst(2026, 12, 1, 9, 0), coverage="unavailable")
    result = await announcer.run_once()
    assert result is not None and result.outcome == "skipped"
    assert poster.sent == []


async def test_partial_month_title_says_so(store):
    store.set_setting(ANNOUNCE_CHANNEL_KEY, str(CHANNEL))
    announcer, poster, _ = make(store, kst(2026, 12, 1, 9, 0), coverage="partial")
    await announcer.run_once()
    assert poster.sent == [(CHANNEL, "2026년 11월 음성방 체류시간 TOP 10 (부분 집계)")]


async def test_unreadable_channel_after_unclear_attempt_never_posts_twice(store):
    store.set_setting(ANNOUNCE_CHANNEL_KEY, str(CHANNEL))
    announcer, poster, _ = make(store, kst(2026, 12, 1, 9, 0))
    store.set_announcement("2026-11", "posting", 0.0, CHANNEL)

    async def unreadable(channel_id, marker):
        raise LookupUnavailable("missing Read Message History")

    poster.find = unreadable
    with pytest.raises(LookupUnavailable):
        await announcer.run_once()
    assert poster.sent == []
    assert store.get_announcement("2026-11").state == "posting"


async def test_unreadable_channel_without_earlier_attempt_still_posts(store):
    store.set_setting(ANNOUNCE_CHANNEL_KEY, str(CHANNEL))
    announcer, poster, _ = make(store, kst(2026, 12, 1, 9, 0))

    async def unreadable(channel_id, marker):
        raise LookupUnavailable("missing Read Message History")

    poster.find = unreadable
    result = await announcer.run_once()
    assert result is not None and result.outcome == "posted"


def test_marker_of_one_month_does_not_match_another():
    assert f"{ANNOUNCE_MARKER}2026-01" not in f"한국 시간 기준 · {ANNOUNCE_MARKER}2026-11"
