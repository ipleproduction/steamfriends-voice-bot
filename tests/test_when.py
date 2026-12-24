from __future__ import annotations

from datetime import datetime, timezone

import pytest

from bot.config import KST
from bot.when import BAD_HOUR, IMPOSSIBLE, NO_TIME, PAST, UNCLEAR, parse_when

NOW = datetime(2026, 12, 24, 15, 0, tzinfo=KST)  # a Thursday


def at(*args):
    return datetime(*args, tzinfo=KST)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("12/28 19:00", at(2026, 12, 28, 19)),
        ("12월 28일 저녁 7시", at(2026, 12, 28, 19)),
        ("내일 7시 반", at(2026, 12, 25, 19, 30)),
        ("모레 오후 8시", at(2026, 12, 26, 20)),
        ("토요일 20시", at(2026, 12, 26, 20)),
        ("다음주 금요일 9시", at(2027, 1, 1, 21)),
        ("2027-01-03 18:30", at(2027, 1, 3, 18, 30)),
        # spellings
        ("  12월28일19시30분 ", at(2026, 12, 28, 19, 30)),
        ("１２/２８　１９：００", at(2026, 12, 28, 19)),
        ("12/28(월) 19:00", at(2026, 12, 28, 19)),
        ("12월 28일 월요일 저녁 일곱 시", at(2026, 12, 28, 19)),
        ("12.28. 7시", at(2026, 12, 28, 19)),
        ("12-28 7시", at(2026, 12, 28, 19)),
        ("27.1.3 오후 6시", at(2027, 1, 3, 18)),
        ("2027년 1월 3일 18시", at(2027, 1, 3, 18)),
        ("내일모레 8시", at(2026, 12, 26, 20)),
        ("저녁 8시, 내일", at(2026, 12, 25, 20)),
        ("토욜 저녁 8시쯤", at(2026, 12, 26, 20)),
        ("다음 주 토 8시", at(2027, 1, 2, 20)),
        ("이번 토요일에 8시", at(2026, 12, 26, 20)),
        ("담주 월요일 밤 11시", at(2026, 12, 28, 23)),
        ("28일 저녁 7시", at(2026, 12, 28, 19)),
        ("3일 7시", at(2027, 1, 3, 19)),
        ("3일 뒤 7시", at(2026, 12, 27, 19)),
        ("다음 달 5일 7시", at(2027, 1, 5, 19)),
        ("내일 점심 12시 반", at(2026, 12, 25, 12, 30)),
        ("내일 오후 19시", at(2026, 12, 25, 19)),
        ("내일 정오", at(2026, 12, 25, 12)),
        ("일요일 8시", at(2026, 12, 27, 20)),
        # morning and evening
        ("내일 오전 9시", at(2026, 12, 25, 9)),
        ("내일 9:00", at(2026, 12, 25, 21)),
        ("내일 09:00", at(2026, 12, 25, 9)),
        ("내일 11시", at(2026, 12, 25, 23)),
        ("내일 12시", at(2026, 12, 25, 12)),
        ("내일 1시", at(2026, 12, 25, 13)),
        # midnight
        ("오늘 밤 12시", at(2026, 12, 25, 0)),
        ("오늘 자정", at(2026, 12, 25, 0)),
        ("12/28 24:00", at(2026, 12, 29, 0)),
        ("12/28 0시", at(2026, 12, 28, 0)),
        ("12/28 00:30", at(2026, 12, 28, 0, 30)),
        ("내일 새벽 1시", at(2026, 12, 25, 1)),
        ("내일 밤 1시", at(2026, 12, 26, 1)),
        ("내일 오전 12시", at(2026, 12, 25, 0)),
        ("토요일 밤 12시 반", at(2026, 12, 27, 0, 30)),
        # year end
        ("12/31 밤 12시", at(2027, 1, 1, 0)),
        ("12월 31일 자정", at(2027, 1, 1, 0)),
        ("1/3 일요일 19시", at(2027, 1, 3, 19)),
        ("12/23 19:00", at(2027, 12, 23, 19)),
        ("내년 1월 3일 7시", at(2027, 1, 3, 19)),
        # no date: the next time the clock shows it
        ("저녁 8시", at(2026, 12, 24, 20)),
        ("오후 2시", at(2026, 12, 25, 14)),
        ("새벽 1시", at(2026, 12, 25, 1)),
        ("밤 1시", at(2026, 12, 25, 1)),
        ("4시", at(2026, 12, 24, 16)),
        ("2시", at(2026, 12, 25, 2)),
        ("12시", at(2026, 12, 25, 0)),
        ("자정", at(2026, 12, 25, 0)),
    ],
)
def test_reads(text, expected):
    result = parse_when(text, NOW)
    assert result == expected and result.utcoffset() == KST.utcoffset(None)


@pytest.mark.parametrize(
    "text, reason",
    [
        ("", NO_TIME),
        ("토요일", NO_TIME),
        ("내일 저녁", NO_TIME),
        ("12/28", NO_TIME),
        ("언젠가", UNCLEAR),
        ("주말 7시", UNCLEAR),
        ("다음주 7시", UNCLEAR),
        ("다음 토요일 7시", UNCLEAR),
        ("7-9시", UNCLEAR),
        ("12/28 19:00~21:00", UNCLEAR),
        ("12/28 12/29 7시", UNCLEAR),
        ("토요일 일요일 7시", UNCLEAR),
        ("다음주 토요일 12/28 7시", UNCLEAR),
        ("3시간 뒤", UNCLEAR),
        ("1.5시간 뒤", UNCLEAR),
        ("내일 1930", UNCLEAR),
        ("내일 7시 아니면 8시", UNCLEAR),
        ("9999-12-31 24:00", UNCLEAR),
        ("13/1 7시", IMPOSSIBLE),
        ("2/30 7시", IMPOSSIBLE),
        ("2/29 7시", IMPOSSIBLE),  # neither 2026 nor 2027
        ("32일 7시", IMPOSSIBLE),
        ("0일 7시", IMPOSSIBLE),
        ("2027-02-29 19:00", IMPOSSIBLE),
        ("내일 25시", BAD_HOUR),
        ("내일 19:60", BAD_HOUR),
        ("내일 오전 19시", BAD_HOUR),
        ("내일 저녁 3시", BAD_HOUR),
        ("오늘 오후 2시", PAST),
        ("오늘 오후 3시", PAST),  # this very minute
        ("12/24 14:00", PAST),
        ("24일 14:00", PAST),
        ("이번주 월요일 7시", PAST),
        ("올해 12/23 7시", PAST),
        ("2026-12-23 19:00", PAST),
    ],
)
def test_refuses(text, reason):
    with pytest.raises(ValueError) as caught:
        parse_when(text, NOW)
    assert str(caught.value) == reason


def test_wrong_weekday_is_pointed_out():
    with pytest.raises(ValueError, match="12월 28일은 월요일이에요"):
        parse_when("12/28(화) 19:00", NOW)


@pytest.mark.parametrize(
    "now, text, expected",
    [
        (at(2027, 12, 24, 15), "2/29 7시", at(2028, 2, 29, 19)),
        (at(2028, 2, 28, 15), "내일 7시", at(2028, 2, 29, 19)),
        (at(2028, 2, 29, 15), "2월 29일 밤 12시", at(2028, 3, 1, 0)),
        (at(2026, 12, 31, 23, 50), "내일 새벽 1시", at(2027, 1, 1, 1)),
        (at(2026, 12, 31, 23, 50), "밤 12시", at(2027, 1, 1, 0)),
        (at(2026, 12, 31, 23, 50), "1시", at(2027, 1, 1, 1)),
        (at(2027, 1, 1, 0, 30), "밤 1시", at(2027, 1, 1, 1)),
        (at(2027, 1, 1, 0, 30), "12/31 밤 1시", at(2028, 1, 1, 1)),
        (at(2026, 12, 24, 22), "9시", at(2026, 12, 25, 21)),
        (at(2026, 12, 24, 22), "목요일 8시", at(2026, 12, 31, 20)),
        (at(2026, 12, 24, 22), "목요일 밤 12시", at(2026, 12, 25, 0)),
        (at(2027, 4, 30, 22), "31일 7시", at(2027, 5, 31, 19)),
        # the same instant, given in UTC while it is already tomorrow in Korea
        (datetime(2026, 12, 24, 16, tzinfo=timezone.utc), "오늘 7시", at(2026, 12, 25, 19)),
    ],
)
def test_around_the_edges_of_the_calendar(now, text, expected):
    assert parse_when(text, now) == expected


def test_leap_day_long_past_is_impossible():
    # 2028-02-29 is over and 2029 has none.
    with pytest.raises(ValueError):
        parse_when("2/29 7시", at(2028, 3, 1, 12))
