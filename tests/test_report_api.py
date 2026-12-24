from __future__ import annotations

import csv
import io

import pytest

from bot.api import make_app
from bot.report import csv_bytes, format_duration, ranking
from bot.service import StatsService
from bot.stats import MonthStats
from bot.tracker import Occupant, Tracker, desired_states

from .conftest import Clock, kst

KEY = "k" * 40
BIG_ID = 123456789012345678  # beyond JavaScript's safe integer range


def test_csv_has_bom_fixed_columns_and_string_ids():
    stats = MonthStats("2026-11", "partial", 0.0, 1.0, 0, totals={BIG_ID: 5400, 5: 60})
    raw = csv_bytes(stats, {BIG_ID: "멤버A, 쉼표"})
    assert raw.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    assert rows == [
        ["month", "discord_user_id", "display_name", "voice_seconds"],
        ["2026-11", str(BIG_ID), "멤버A, 쉼표", "5400"],
        ["2026-11", "5", "5", "60"],
    ]


def test_format_duration():
    assert format_duration(0) == "0분"
    assert format_duration(59) == "0분"
    assert format_duration(3599) == "59분"
    assert format_duration(45296) == "12시간 34분"


def test_ranking_escapes_names_and_limits_to_top_n():
    totals = {i: 1000 * i for i in range(1, 13)}
    stats = MonthStats("2026-11", "complete", 0.0, 1.0, 0, totals=totals)
    r = ranking(stats, {12: "**굵게** @everyone"}, 10)
    assert len(r.lines) == 10
    assert r.lines[0].startswith("**1.** \\*\\*굵게\\*\\*")
    assert "@​everyone" in r.lines[0]
    assert r.note is None
    assert r.title == "2026년 11월 음성방 체류시간 TOP 10"


@pytest.fixture
def service(store):
    clock = Clock(kst(2026, 11, 23, 14, 0))
    tracker = Tracker(store, clock, monotonic=clock, max_silence_seconds=float("inf"))
    tracker.begin_observation()
    clock.set(kst(2026, 11, 23, 20, 0))
    occupant = Occupant(BIG_ID, False, False, False, False)
    tracker.sync(desired_states({1: [occupant]}, None, set()))
    store.upsert_name(BIG_ID, "멤버A", clock())
    clock.set(kst(2026, 11, 23, 21, 30))
    tracker.sync({})
    clock.set(kst(2026, 12, 1, 9, 0))
    return StatsService(store, tracker, 3600, clock), clock


async def test_api_requires_the_key(aiohttp_client, service):
    svc, clock = service
    client = await aiohttp_client(make_app(svc, KEY, clock))
    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": KEY}):
        resp = await client.get("/api/v1/voice-stats?month=2026-11", headers=headers)
        assert resp.status == 401


async def test_api_rejects_bad_month(aiohttp_client, service):
    svc, clock = service
    client = await aiohttp_client(make_app(svc, KEY, clock))
    for query in ("", "?month=2026-13", "?month=2026-1"):
        resp = await client.get(f"/api/v1/voice-stats{query}", headers={"Authorization": f"Bearer {KEY}"})
        assert resp.status == 400


async def test_api_returns_the_month(aiohttp_client, service):
    svc, clock = service
    client = await aiohttp_client(make_app(svc, KEY, clock))
    resp = await client.get("/api/v1/voice-stats?month=2026-11", headers={"Authorization": f"Bearer {KEY}"})
    assert resp.status == 200
    body = await resp.json()
    assert body == {
        "month": "2026-11",
        "timezone": "Asia/Seoul",
        "coverage": "partial",
        "observed_from": "2026-11-23T14:00:00+09:00",
        "observed_until": "2026-12-01T00:00:00+09:00",
        "missing_seconds": 0,
        "gaps": [],
        "generated_at": "2026-12-01T09:00:00+09:00",
        "members": [{"discord_user_id": str(BIG_ID), "display_name": "멤버A", "voice_seconds": 5400}],
    }


async def test_api_unavailable_month(aiohttp_client, service):
    svc, clock = service
    client = await aiohttp_client(make_app(svc, KEY, clock))
    resp = await client.get("/api/v1/voice-stats?month=2026-10", headers={"Authorization": f"Bearer {KEY}"})
    body = await resp.json()
    assert (body["coverage"], body["observed_from"], body["members"]) == ("unavailable", None, [])


async def test_health_needs_no_key(aiohttp_client, service):
    svc, clock = service
    client = await aiohttp_client(make_app(svc, KEY, clock))
    resp = await client.get("/healthz")
    assert resp.status == 200


def test_csv_neutralises_spreadsheet_formulas():
    stats = MonthStats("2026-11", "complete", 0.0, 1.0, 0, totals={1: 60, 2: 30})
    raw = csv_bytes(stats, {1: '=HYPERLINK("http://x")', 2: "-1+2"})
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    assert rows[1][2] == "'=HYPERLINK(\"http://x\")"
    assert rows[2][2] == "'-1+2"
