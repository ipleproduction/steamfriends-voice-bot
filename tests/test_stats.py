from __future__ import annotations

import pytest

from bot.stats import add_months, compute_month, month_bounds, parse_month, previous_month
from bot.store import Observation, Segment, VoiceState

from .conftest import kst


def seg(uid: int, start: float, end: float | None, *, afk: bool = False, excluded: bool = False) -> Segment:
    state = VoiceState(uid, 1, False, False, False, False, False, afk, excluded)
    return Segment(id=0, state=state, started_at=start, ended_at=end)


def obs(start: float, end: float) -> Observation:
    return Observation(0, start, end)


def test_month_bounds_are_kst():
    start, end = month_bounds("2026-12")
    assert start == kst(2026, 12, 1)
    assert end == kst(2027, 1, 1)


@pytest.mark.parametrize(
    "bad",
    ["2026-13", "2026-00", "26-11", "2026/11", "", "2026-1", "abcd-ef", "2026-11\n", "٢٠٢٦-11"],
)
def test_parse_month_rejects_bad_input(bad):
    with pytest.raises(ValueError):
        parse_month(bad)


def test_previous_month_wraps_the_year():
    assert previous_month(kst(2027, 1, 1, 9, 0)) == "2026-12"
    assert previous_month(kst(2026, 12, 1, 0, 0)) == "2026-11"
    # 2026-12-01 00:30 KST is still November in UTC; KST must win
    assert previous_month(kst(2026, 12, 1, 0, 30)) == "2026-11"


def test_month_before_install_is_unavailable():
    s = compute_month("2026-10", [obs(kst(2026, 11, 23, 14), kst(2026, 11, 25))], [], kst(2026, 11, 23, 14), kst(2026, 11, 25), 3600)
    assert s.coverage == "unavailable"
    assert s.observed_from is None and s.totals == {}


def test_future_month_is_unavailable():
    s = compute_month("2027-01", [obs(kst(2026, 11, 23, 14), kst(2026, 11, 25))], [], kst(2026, 11, 23, 14), kst(2026, 11, 25), 3600)
    assert s.coverage == "unavailable"


def test_install_month_is_partial_even_when_finished():
    install = kst(2026, 11, 23, 14)
    s = compute_month("2026-11", [obs(install, kst(2026, 12, 2))], [], install, kst(2026, 12, 2), 3600)
    assert s.coverage == "partial"
    assert s.observed_from == install
    assert s.observed_until == kst(2026, 12, 1)
    assert s.missing_seconds == 0


def test_full_month_with_small_gap_is_complete_and_big_gap_is_partial():
    install = kst(2026, 11, 23)
    small = [obs(install, kst(2026, 12, 10)), obs(kst(2026, 12, 10, 0, 59), kst(2027, 1, 2))]
    big = [obs(install, kst(2026, 12, 10)), obs(kst(2026, 12, 10, 1, 1), kst(2027, 1, 2))]
    s1 = compute_month("2026-12", small, [], install, kst(2027, 1, 2), 3600)
    s2 = compute_month("2026-12", big, [], install, kst(2027, 1, 2), 3600)
    assert (s1.coverage, s1.missing_seconds) == ("complete", 59 * 60)
    assert (s2.coverage, s2.missing_seconds) == ("partial", 61 * 60)
    assert s2.gaps == [(kst(2026, 12, 10), kst(2026, 12, 10, 1, 1))]


def test_bot_dead_at_month_end_leaves_a_trailing_gap():
    install = kst(2026, 11, 1)
    s = compute_month(
        "2026-12",
        [obs(install, kst(2026, 12, 31, 20)), obs(kst(2027, 1, 1, 8), kst(2027, 1, 1, 9))],
        [],
        install,
        kst(2027, 1, 1, 9),
        3600,
    )
    assert s.gaps == [(kst(2026, 12, 31, 20), kst(2027, 1, 1))]
    assert s.coverage == "partial"


def test_open_segment_counts_to_as_of_and_afk_excluded_skip():
    as_of = kst(2026, 11, 23, 21)
    segments = [
        seg(1, kst(2026, 11, 23, 20), None),
        seg(2, kst(2026, 11, 23, 20), kst(2026, 11, 23, 20, 30), afk=True),
        seg(3, kst(2026, 11, 23, 20), kst(2026, 11, 23, 20, 30), excluded=True),
    ]
    s = compute_month("2026-11", [obs(kst(2026, 11, 23), as_of)], segments, kst(2026, 11, 23), as_of, 3600)
    assert s.totals == {1: 3600}


def test_ranked_orders_by_time_then_id_and_drops_zero():
    s = compute_month(
        "2026-11",
        [obs(kst(2026, 11, 1), kst(2026, 12, 1))],
        [
            seg(5, kst(2026, 11, 2, 10), kst(2026, 11, 2, 11)),
            seg(3, kst(2026, 11, 2, 10), kst(2026, 11, 2, 11)),
            seg(9, kst(2026, 11, 2, 10), kst(2026, 11, 2, 12)),
            seg(7, kst(2026, 11, 2, 10), kst(2026, 11, 2, 10)),
        ],
        kst(2026, 11, 1),
        kst(2026, 12, 1),
        3600,
    )
    assert s.ranked() == [(9, 7200), (3, 3600), (5, 3600)]


def test_add_months():
    assert add_months("2026-11", 1) == "2026-12"
    assert add_months("2026-12", 1) == "2027-01"
    assert add_months("2027-01", -1) == "2026-12"
    assert add_months("2026-11", -14) == "2025-09"


def test_month_after_install_with_no_observation_is_unavailable():
    install = kst(2026, 11, 23)
    s = compute_month("2026-12", [obs(install, kst(2026, 11, 30))], [], install, kst(2027, 1, 5), 3600)
    assert s.coverage == "unavailable"


def test_sub_second_holes_are_not_gaps():
    install = kst(2026, 11, 1)
    s = compute_month("2026-11", [obs(install, kst(2026, 11, 20) - 0.0002)], [], install, kst(2026, 11, 20), 3600)
    assert s.gaps == [] and s.missing_seconds == 0
