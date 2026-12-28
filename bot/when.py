"""Reads a date and time the way Koreans type them: "토요일 저녁 8시", "12/28 19:00".

Rules where the text leaves room:
- 1 to 11 o'clock without 오전/오후 is the afternoon or evening: "내일 7시" is 19:00. A
  leading zero means the 24-hour clock: "07:30" is the morning. Bare 12 is noon.
- "밤 12시", "자정" and "24시" are the midnight that ends the named day, and "밤 1시" follows
  it. "0시", "오전 12시" and "새벽 1시" are on the named day itself.
- Without a date it is the next time the clock shows it. A bare 1 to 5 may then also be the
  small hours, and a bare 12 midnight, whichever comes first.
- A month and day already past mean next year, a day of the month next month, a weekday the
  coming one. Weeks start on Monday. Today with a time already past is refused.
Anything left over after a date and a time have been read makes the text unclear.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, time, timedelta

from .config import KST

UNCLEAR = "언제인지 알아보지 못했어요. “12/28 19:00”이나 “토요일 저녁 8시”처럼 적어 주세요."
NO_TIME = "몇 시인지도 적어 주세요. 예: 토요일 저녁 8시"
IMPOSSIBLE = "달력에 없는 날짜예요. 날짜를 다시 확인해 주세요."
BAD_HOUR = "시간이 맞지 않아요. “저녁 8시”나 “20:00”처럼 적어 주세요."
PAST = "이미 지난 시간이에요. 날짜와 오전, 오후를 확인해 주세요."

WEEKDAYS = "월화수목금토일"
_DAY = f"[{WEEKDAYS}]"
_WEEK = r"(?P<week>다다음\s*주|다음\s*주|담\s*주|이번\s*주)"
_WEEKDAY = re.compile(
    rf"(?:{_WEEK}\s*|이번\s*)?\(?\s*(?P<long>{_DAY})\s*(?:요일|욜)\s*\)?"
    rf"|{_WEEK.replace('week', 'week2')}\s*(?P<short>{_DAY})(?![가-힣])"
    rf"|\(\s*(?P<paren>{_DAY})\s*\)"
)
_END = r"(?:\s*일|\.?(?!\s*[시:]|\d))"  # so that "7-9시" is not the 9th of July
_FULL = re.compile(
    r"(?<!\d)(20\d\d|\d\d)\s*(?:년|[/.\-])\s*(\d{1,2})\s*(?:월|[/.\-])\s*(\d{1,2})" + _END
)
_MONTH_DAY = re.compile(r"(?:(올해|내년)\s*)?(?<!\d)(\d{1,2})\s*(?:월|[/.\-])\s*(\d{1,2})" + _END)
_DAYS_LATER = re.compile(r"(?<!\d)(\d{1,3})\s*일\s*(?:뒤|후)")
_DAY_ONLY = re.compile(r"(?:(이번|다음)\s*달\s*)?(?<!\d)(\d{1,2})\s*일(?![가-힣])")
_WORD = re.compile(r"(?:(?:내일|낼)\s*)?모레|내일|낼|오늘|글피")
_WORD_DAYS = {"오늘": 0, "내일": 1, "낼": 1, "글피": 3}

# Written hour -> hours after the start of the named day; 24 and more is the next day.
_PERIODS: dict[str, dict[int, int]] = {
    "새벽": {12: 0, **{h: h for h in range(7)}},
    "아침": {h: h for h in range(5, 12)},
    "오전": {12: 0, **{h: h for h in range(12)}},
    "점심": {11: 11, 12: 12, **{h: h + 12 for h in range(1, 4)}},
    "낮": {**{h: h for h in range(10, 18)}, **{h: h + 12 for h in range(1, 6)}},
    "오후": {**{h: h for h in range(12, 24)}, **{h: h + 12 for h in range(1, 12)}},
    "저녁": {**{h: h for h in range(17, 24)}, **{h: h + 12 for h in range(5, 12)}},
    "밤": {
        **{h: h for h in range(18, 24)},
        **{h: h + 12 for h in range(6, 12)},
        **{h: 24 for h in (0, 12, 24)},
        **{h: h + 24 for h in range(1, 5)},
    },
}
_PERIOD = f"(?:({'|'.join(_PERIODS)})(?:에)?)?"
_TIME = re.compile(
    rf"{_PERIOD}\s*(\d{{1,2}})\s*(?::\s*(\d\d)|시\s*(?:(\d{{1,2}})\s*분?|(반))?)"
    r"\s*(?:정각)?\s*(?:쯤|경)?\s*(?:에|부터)?"
)
_NAMED_TIME = re.compile(r"(자정|정오)\s*(?:에|부터)?")
_NUMERALS = {
    "열한": 11, "열두": 12, "한": 1, "두": 2, "세": 3, "네": 4, "다섯": 5,
    "여섯": 6, "일곱": 7, "여덟": 8, "아홉": 9, "열": 10,
}  # fmt: skip
_NUMERAL = re.compile(rf"(?<![가-힣])({'|'.join(_NUMERALS)})\s*시")


def _day(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _next_month(day: date, steps: int) -> tuple[int, int]:
    months = day.year * 12 + day.month - 1 + steps
    return months // 12, months % 12 + 1


def _take(pattern: re.Pattern[str], text: str) -> tuple[re.Match[str] | None, str]:
    """The first match and the text without it."""
    match = pattern.search(text)
    return match, text if match is None else f"{text[: match.start()]} {text[match.end() :]}"


def _written_date(text: str, today: date) -> tuple[list[date] | None, str]:
    """Possible days in order of preference (None: no date written) and the remaining text."""
    match, rest = _take(_FULL, text)
    if match:
        year, month, day = (int(g) for g in match.groups())
        return _existing([_day(year if year > 99 else 2000 + year, month, day)]), rest

    match, rest = _take(_MONTH_DAY, text)
    if match:
        month, day = int(match[2]), int(match[3])
        years = {"올해": [today.year], "내년": [today.year + 1]}.get(
            match[1], [today.year, today.year + 1]
        )
        return _unless_today(_existing([_day(y, month, day) for y in years]), today), rest

    match, rest = _take(_DAYS_LATER, text)
    if match:
        return [today + timedelta(days=int(match[1]))], rest

    match, rest = _take(_DAY_ONLY, text)
    if match:
        steps = {"이번": [0], "다음": [1]}.get(match[1], range(3))
        days = [_day(*_next_month(today, n), int(match[2])) for n in steps]
        return _unless_today(_existing(days), today), rest

    match, rest = _take(_WORD, text)
    if match:
        word = match[0]
        days_ahead = 2 if word.endswith("모레") else _WORD_DAYS[word]
        return [today + timedelta(days=days_ahead)], rest
    return None, text


def _existing(days: list[date | None]) -> list[date]:
    found = [d for d in days if d is not None]
    if not found:
        raise ValueError(IMPOSSIBLE)
    return found


def _unless_today(days: list[date], today: date) -> list[date]:
    """Today's date with a time gone by is a slip, not a plan for next month or year."""
    return [today] if today in days else days


def _weekday_dates(match: re.Match[str], weekday: int, today: date) -> list[date]:
    week = re.sub(r"\s", "", match["week"] or match["week2"] or "")
    if not week:
        first = today + timedelta(days=(weekday - today.weekday()) % 7)
        return [first, first + timedelta(days=7)]
    weeks = {"이번주": 0, "다음주": 1, "담주": 1, "다다음주": 2}[week]
    return [today + timedelta(days=weekday - today.weekday() + 7 * weeks)]


def _written_time(text: str, dated: bool) -> list[timedelta]:
    """Possible distances from the start of the day."""
    text = re.sub(r"^에(?=\s|\d)", "", text.strip()).strip()
    if not text or text in _PERIODS:
        raise ValueError(NO_TIME)
    named = _NAMED_TIME.fullmatch(text)
    if named:
        return [timedelta(hours=24 if named[1] == "자정" else 12)]
    match = _TIME.fullmatch(text)
    if match is None:
        raise ValueError(UNCLEAR)
    period, digits = match[1], match[2]
    hour = int(digits)
    minute = 30 if match[5] else int(match[3] or match[4] or 0)
    if hour > 24 or minute > 59:
        raise ValueError(BAD_HOUR)
    if period:
        if hour not in _PERIODS[period]:
            raise ValueError(BAD_HOUR)
        hours = [_PERIODS[period][hour]]
    elif len(digits) == 2 and digits[0] == "0" or hour == 0 or hour > 12:
        hours = [hour]
    elif hour == 12:
        hours = [12] if dated else [12, 24]
    else:
        hours = [hour + 12] if dated or hour > 5 else [hour, hour + 12]
    return [timedelta(hours=h, minutes=minute) for h in hours]


def parse_when(text: str, now: datetime) -> datetime:
    """The moment meant, in KST. ValueError carries a Korean sentence for the member."""
    now = now.astimezone(KST)
    today = now.date()
    rest = " ".join(unicodedata.normalize("NFKC", text).replace(",", " ").split())
    rest = _NUMERAL.sub(lambda m: f"{_NUMERALS[m[1]]}시", rest)

    weekday_match, rest = _take(_WEEKDAY, rest)
    days, rest = _written_date(rest, today)
    if weekday_match:
        letter = weekday_match["long"] or weekday_match["short"] or weekday_match["paren"]
        weekday = WEEKDAYS.index(letter)
        if days is None:
            days = _weekday_dates(weekday_match, weekday, today)
        elif weekday_match["week"] or weekday_match["week2"]:
            raise ValueError(UNCLEAR)
    offsets = _written_time(rest, dated=days is not None)
    if days is None:
        # Yesterday too: after midnight, "밤 1시" still belongs to the night before.
        days = [today + timedelta(days=n) for n in (-1, 0, 1)]

    moments = sorted(datetime.combine(d, time(), KST) + o for d in days for o in offsets)
    moment = next((m for m in moments if m > now), None)
    if moment is None:
        raise ValueError(PAST)
    if weekday_match:
        # The named day, which "밤 12시" leaves behind; with a date there is one offset.
        day = (moment - offsets[0]).date()
        if day.weekday() != weekday:
            raise ValueError(
                f"{day.month}월 {day.day}일은 {WEEKDAYS[day.weekday()]}요일이에요."
                " 날짜와 요일을 맞춰 주세요."
            )
    return moment
