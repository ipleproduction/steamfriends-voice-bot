"""Read-only HTTP API for the Steam Friends site."""

from __future__ import annotations

import hmac
import json
import logging
from typing import Callable

from aiohttp import web

from .report import api_payload
from .service import StatsService
from .stats import parse_month

log = logging.getLogger(__name__)


def _json(data: dict, status: int = 200) -> web.Response:
    return web.Response(
        status=status,
        text=json.dumps(data, ensure_ascii=False),
        content_type="application/json",
        charset="utf-8",
        headers={"Cache-Control": "no-store"},
    )


def make_app(service: StatsService, api_key: str, clock: Callable[[], float]) -> web.Application:
    expected = f"Bearer {api_key}".encode("utf-8")

    async def health(_: web.Request) -> web.Response:
        return _json({"ok": True, "discord_connected": service.tracker.connected})

    async def voice_stats(request: web.Request) -> web.Response:
        given = request.headers.get("Authorization", "").encode("utf-8", "surrogateescape")
        if not hmac.compare_digest(given, expected):
            response = _json({"error": "unauthorized"}, status=401)
            response.headers["WWW-Authenticate"] = "Bearer"
            return response
        try:
            month = parse_month(request.query.get("month", ""))
        except ValueError:
            return _json({"error": "invalid_month", "expected": "YYYY-MM"}, status=400)
        stats = service.month_stats(month)
        return _json(api_payload(stats, service.names_for(stats), clock()))

    app = web.Application()
    app.router.add_get("/healthz", health)
    app.router.add_get("/api/v1/voice-stats", voice_stats)
    return app
