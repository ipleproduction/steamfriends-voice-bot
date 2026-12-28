"""Rendering: CSV export, ranking text, API payload."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import datetime
from typing import Mapping

from discord.utils import escape_markdown, escape_mentions

from .config import KST
from .stats import MonthStats

ANNOUNCE_MARKER = "voice-ranking:"
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}
CSV_COLUMNS = ("month", "discord_user_id", "display_name", "voice_seconds")


def iso_kst(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, KST).isoformat(timespec="seconds")


def short_kst(ts: float) -> str:
    return datetime.fromtimestamp(ts, KST).strftime("%m/%d %H:%M")


def format_duration(seconds: int) -> str:
    minutes = seconds // 60
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}시간 {minutes}분"
    return f"{minutes}분"


def display_name(user_id: int, names: Mapping[int, str]) -> str:
    return names.get(user_id) or str(user_id)


def spreadsheet_safe(text: str) -> str:
    """Keep a nickname like =HYPERLINK(...) from becoming a live formula in Excel."""
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def csv_bytes(stats: MonthStats, names: Mapping[int, str]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for user_id, seconds in stats.ranked():
        name = spreadsheet_safe(display_name(user_id, names))
        writer.writerow((stats.month, str(user_id), name, seconds))
    # BOM so Excel opens Korean names correctly.
    return ("﻿" + buf.getvalue()).encode("utf-8")


def api_payload(stats: MonthStats, names: Mapping[int, str], generated_at: float) -> dict:
    return {
        "month": stats.month,
        "timezone": "Asia/Seoul",
        "coverage": stats.coverage,
        "observed_from": iso_kst(stats.observed_from),
        "observed_until": iso_kst(stats.observed_until),
        "missing_seconds": stats.missing_seconds,
        "gaps": [{"from": iso_kst(a), "until": iso_kst(b)} for a, b in stats.gaps],
        "generated_at": iso_kst(generated_at),
        "members": [
            {
                "discord_user_id": str(uid),
                "display_name": display_name(uid, names),
                "voice_seconds": sec,
            }
            for uid, sec in stats.ranked()
        ],
    }


def coverage_note(stats: MonthStats) -> str | None:
    if stats.coverage == "complete":
        return None
    if stats.coverage == "unavailable":
        return "이 달에는 수집한 기록이 없어요."
    assert stats.observed_from is not None and stats.observed_until is not None
    note = f"부분 집계: {short_kst(stats.observed_from)} ~ {short_kst(stats.observed_until)} 수집"
    if stats.missing_seconds >= 60:
        note += f", 그 사이 누락 {format_duration(stats.missing_seconds)}"
    return note


@dataclass(frozen=True)
class Ranking:
    title: str
    lines: list[str]
    note: str | None
    footer: str


def ranking(stats: MonthStats, names: Mapping[int, str], top_n: int) -> Ranking:
    year, mon = stats.month.split("-")
    title = f"{year}년 {int(mon)}월 통화 시간 TOP {top_n}"
    if stats.coverage != "complete":
        title += " (부분 집계)"
    lines = []
    for rank, (uid, sec) in enumerate(stats.ranked()[:top_n], start=1):
        name = escape_mentions(escape_markdown(display_name(uid, names)))
        place = MEDALS.get(rank, f"**{rank}.**")
        lines.append(f"{place} {name} · {format_duration(sec)}")
    if not lines:
        lines.append("이 달에는 통화 기록이 없어요.")
    return Ranking(
        title=title,
        lines=lines,
        note=coverage_note(stats),
        footer=f"한국 시간 기준 · {ANNOUNCE_MARKER}{stats.month}",
    )
