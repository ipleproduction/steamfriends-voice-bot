"""Game data from Steam and Epic, without API keys.

Several of these addresses are unofficial and may change or fail at any time. Every public
method answers None (or an empty dict) then, and never raises. Responses are untrusted:
the parse functions check each type and drop what does not fit.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable

import aiohttp

log = logging.getLogger("voicebot.steamapi")

SEARCH_URL = "https://store.steampowered.com/api/storesearch/"
DETAILS_URL = "https://store.steampowered.com/api/appdetails"
BROWSE_URL = "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/"
PLAYERS_URL = "https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/"
EPIC_URL = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
EPIC_FREE_PAGE = "https://store.epicgames.com/ko/free-games"

HOUR = 3600
PLAYERS_TTL = 300
EPIC_TTL = 600
REQUEST_TIMEOUT_SECONDS = 8
MAX_BYTES = 3_000_000
MAX_CACHED = 500
MAX_NUMBER = 1 << 32  # as a time this is the year 2106, which can still be shown
BACKOFF_SECONDS = 300  # Steam counts requests per five minutes
PRICES_PER_REQUEST = 50

# Steam's category numbers for the ways to play. The first match in each group is shown.
PLAY_MODES = (
    ((38, "온라인 협동"), (9, "협동")),
    ((36, "온라인 대전"), (49, "대전")),
    ((20, "대규모 온라인"),),
    ((39, "한 화면 협동"), (24, "한 화면에서 같이")),
)
MULTIPLAYER, SINGLE = 1, 2


@dataclass(frozen=True)
class Price:
    """In won."""

    initial: int
    final: int
    percent: int


@dataclass(frozen=True)
class Hit:
    appid: int
    title: str
    image: str | None
    price: Price | None


@dataclass(frozen=True)
class Game:
    appid: int
    title: str
    image: str | None = None
    description: str = ""
    price: Price | None = None
    is_free: bool = False
    release: str | None = None  # set only while the game is not out yet
    modes: tuple[str, ...] = ()
    korean: str | None = None  # "voice", "text", "none"; None when unknown

    @property
    def url(self) -> str:
        return store_url(self.appid)


@dataclass(frozen=True)
class Extras:
    review: str | None = None
    review_percent: int = 0
    review_count: int = 0
    sale_ends: int | None = None


@dataclass(frozen=True)
class Overview:
    game: Game
    extras: Extras = Extras()
    players: int | None = None


@dataclass(frozen=True)
class Giveaway:
    offer_id: str
    title: str
    url: str
    image: str | None
    description: str
    original: int  # in won, 0 when Epic does not say
    starts_at: float
    ends_at: float


def store_url(appid: int) -> str:
    return f"https://store.steampowered.com/app/{appid}/"


# reading untrusted JSON ---------------------------------------------------


def _dig(data: Any, *path: str | int) -> Any:
    """data[a][b]..., or None as soon as a step does not fit."""
    for step in path:
        if isinstance(step, int):
            if not isinstance(data, list) or len(data) <= step:
                return None
            data = data[step]
        elif isinstance(data, dict):
            data = data.get(step)
        else:
            return None
    return data


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _int(value: Any) -> int | None:
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    return value if 0 <= value <= MAX_NUMBER else None


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", value)).split())[:limit]


def _image(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.replace(" ", "%20")
    return url if re.fullmatch(r"https://[\w.-]+/[!-~]{1,1000}", url, re.ASCII) else None


def _time(value: Any) -> float | None:
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        return None
    ts = moment.timestamp()
    return ts if 0 <= ts <= MAX_NUMBER else None


def _price(data: Any, percent: Any) -> Price | None:
    """Steam gives hundredths of a won."""
    initial, final = _int(_dig(data, "initial")), _int(_dig(data, "final"))
    if _dig(data, "currency") != "KRW" or initial is None or final is None or final > initial:
        return None
    if percent is None:  # the search does not say
        percent = round(100 * (initial - final) / initial) if initial else 0
    percent = _int(percent)
    if percent is None or percent > 100:
        return None
    return Price(initial // 100, final // 100, percent)


# parsing ------------------------------------------------------------------


def parse_search(data: Any) -> list[Hit] | None:
    if not isinstance(_dig(data, "items"), list):
        return None
    hits = []
    for item in data["items"]:
        appid, title = _int(_dig(item, "id")), _text(_dig(item, "name"), 200)
        if appid and title and item.get("type") == "app":
            price = _price(item.get("price"), None)
            hits.append(Hit(appid, title, _image(item.get("tiny_image")), price))
    return hits


def _modes(ids: set[int]) -> tuple[str, ...]:
    found = [next((name for number, name in group if number in ids), "") for group in PLAY_MODES]
    modes = [name for name in found if name]
    if not modes and MULTIPLAYER in ids:
        modes.append("여럿이 함께")
    if SINGLE in ids:
        modes.append("혼자서도 가능" if modes else "혼자 하는 게임")
    return tuple(modes)


def _korean(languages: Any) -> str | None:
    if not isinstance(languages, str) or not languages:
        return None
    if "한국어" not in languages:
        return "none"
    return "voice" if re.search(r"한국어\s*<strong>\*", languages) else "text"


def parse_game(data: Any, appid: int) -> Game | None:
    entry = _dig(data, str(appid))
    info, title = _dig(entry, "data"), _text(_dig(entry, "data", "name"), 200)
    if _dig(entry, "success") is not True or not title:
        return None
    price = info.get("price_overview")
    coming = _dig(info, "release_date", "coming_soon") is True
    numbers = {_int(_dig(c, "id")) for c in _list(info.get("categories"))}
    return Game(
        appid=appid,
        title=title,
        image=_image(info.get("header_image")) or _image(info.get("capsule_image")),
        description=_text(info.get("short_description"), 1000),
        price=_price(price, _dig(price, "discount_percent") or 0),
        is_free=info.get("is_free") is True,
        release=_text(_dig(info, "release_date", "date"), 40) or "미정" if coming else None,
        modes=_modes({n for n in numbers if n is not None}),
        korean=_korean(info.get("supported_languages")),
    )


def parse_prices(data: Any) -> dict[int, Price] | None:
    """Games without a readable price are left out: unknown, not "no discount"."""
    if not isinstance(data, dict):
        return None
    prices = {}
    for key, entry in data.items():
        overview = _dig(entry, "data", "price_overview")
        price = _price(overview, _dig(overview, "discount_percent"))
        if price is not None and key.isascii() and key.isdigit():
            prices[int(key)] = price
    return prices


def parse_extras(data: Any) -> Extras | None:
    item = _dig(data, "response", "store_items", 0)
    if not isinstance(item, dict):
        return None
    review = _dig(item, "reviews", "summary_filtered")
    percent, count = _int(_dig(review, "percent_positive")), _int(_dig(review, "review_count"))
    discount = _dig(item, "best_purchase_option", "active_discounts", 0)
    return Extras(
        review=_text(_dig(review, "review_score_label"), 40) or None,
        review_percent=min(percent or 0, 100),
        review_count=count or 0,
        sale_ends=_int(_dig(discount, "discount_end_date")),
    )


def parse_players(data: Any) -> int | None:
    return _int(_dig(data, "response", "player_count"))


def _epic_url(offer: dict[str, Any]) -> str:
    for slug in (
        _dig(offer, "offerMappings", 0, "pageSlug"),
        _dig(offer, "catalogNs", "mappings", 0, "pageSlug"),
        offer.get("productSlug"),
    ):
        slug = slug.removesuffix("/home") if isinstance(slug, str) else ""
        if re.fullmatch(r"[A-Za-z0-9-]{1,200}", slug):
            kind = "bundles" if offer.get("offerType") == "BUNDLE" else "p"
            return f"https://store.epicgames.com/ko/{kind}/{slug}"
    return EPIC_FREE_PAGE  # unrevealed games have no page


def _epic_image(offer: dict[str, Any]) -> str | None:
    images = {_dig(i, "type"): _image(_dig(i, "url")) for i in _list(offer.get("keyImages"))
              if isinstance(_dig(i, "type"), str)}
    wide = ("OfferImageWide", "DieselStoreFrontWide", "Thumbnail")
    return next((images[kind] for kind in wide if images.get(kind)), None)


def parse_epic(data: Any) -> list[Giveaway] | None:
    """Offers that cost nothing for a limited time, now or later. Permanently free games
    carry no promotion, and ordinary sales have a price percentage above 0."""
    offers = _dig(data, "data", "Catalog", "searchStore", "elements")
    if not isinstance(offers, list):
        return None
    found = []
    for offer in offers:
        offer_id, title = _dig(offer, "id"), _text(_dig(offer, "title"), 200)
        if not isinstance(offer_id, str) or not offer_id or not title:
            continue
        total = _dig(offer, "price", "totalPrice")
        original = _int(_dig(total, "originalPrice")) or 0
        decimals = _int(_dig(total, "currencyInfo", "decimals")) or 0
        known = _dig(total, "currencyCode") == "KRW" and decimals <= 4
        for kind in ("promotionalOffers", "upcomingPromotionalOffers"):
            for group in _list(_dig(offer, "promotions", kind)):
                for promotion in _list(_dig(group, "promotionalOffers")):
                    pays = _int(_dig(promotion, "discountSetting", "discountPercentage"))
                    starts = _time(_dig(promotion, "startDate"))
                    ends = _time(_dig(promotion, "endDate"))
                    if pays != 0 or starts is None or ends is None or ends <= starts:
                        continue
                    found.append(
                        Giveaway(
                            offer_id=offer_id[:100],
                            title=title,
                            url=_epic_url(offer),
                            image=_epic_image(offer),
                            description=_text(offer.get("description"), 1000),
                            original=original // 10**decimals if known else 0,
                            starts_at=starts,
                            ends_at=ends,
                        )
                    )
    return sorted(found, key=lambda g: g.starts_at)


# requests -----------------------------------------------------------------


class SteamApi:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._session: aiohttp.ClientSession | None = None
        self._slots = asyncio.Semaphore(3)
        self._cache: dict[tuple, tuple[float, Any]] = {}
        self._running: dict[tuple, asyncio.Task[Any]] = {}
        self._paused_until: dict[str, float] = {}

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()

    async def _get(self, url: str, params: dict[str, str]) -> Any:
        """The decoded JSON. Replaced in tests."""
        if self._paused_until.get(url, 0) > self._clock():
            raise RuntimeError("paused after too many requests")
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
                headers={"User-Agent": "Mozilla/5.0"},
            )
        # A redirect means the address no longer serves data.
        async with self._slots, self._session.get(
            url, params=params, allow_redirects=False
        ) as response:
            if response.status in (403, 429):
                self._paused_until[url] = self._clock() + BACKOFF_SECONDS
            if response.status != 200:
                raise RuntimeError(f"status {response.status}")
            body = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                body += chunk
                if len(body) > MAX_BYTES:
                    raise RuntimeError("response too large")
        return json.loads(body)

    async def _cached(self, key: tuple, ttl: float, load: Callable[[], Awaitable[Any]]) -> Any:
        """Failures are not cached. Callers with the same key share one request, and a
        caller that gives up does not stop it, so its answer is there for the next one."""
        hit = self._cache.get(key)
        if hit is not None and hit[0] > self._clock():
            return hit[1]
        task = self._running.get(key)
        if task is None:
            task = asyncio.create_task(self._load(key, ttl, load))
            self._running[key] = task
            task.add_done_callback(lambda _: self._running.pop(key, None))
        return await asyncio.shield(task)

    async def _load(self, key: tuple, ttl: float, load: Callable[[], Awaitable[Any]]) -> Any:
        try:
            value = await load()
        except Exception as exc:
            log.warning("%s failed: %s %s", key[0], type(exc).__name__, exc)
            return None
        if value is not None:
            while len(self._cache) >= MAX_CACHED:
                del self._cache[next(iter(self._cache))]
            self._cache.pop(key, None)  # so that the oldest entry stays first
            self._cache[key] = (self._clock() + ttl, value)
        return value

    async def search(self, term: str) -> list[Hit] | None:
        """None when Steam did not answer."""
        term = " ".join(term.split()).casefold()[:100]
        if not term:
            return []

        async def load() -> list[Hit] | None:
            params = {"term": term, "l": "koreana", "cc": "KR"}
            return parse_search(await self._get(SEARCH_URL, params))

        return await self._cached(("search", term), HOUR, load)

    async def game(self, appid: int) -> Game | None:
        async def load() -> Game | None:
            params = {"appids": str(appid), "cc": "kr", "l": "koreana"}
            return parse_game(await self._get(DETAILS_URL, params), appid)

        return await self._cached(("game", appid), HOUR, load)

    async def extras(self, appid: int) -> Extras | None:
        async def load() -> Extras | None:
            query = {
                "ids": [{"appid": appid}],
                "context": {"language": "koreana", "country_code": "KR"},
                "data_request": {"include_reviews": True},
            }
            return parse_extras(await self._get(BROWSE_URL, {"input_json": json.dumps(query)}))

        return await self._cached(("extras", appid), HOUR, load)

    async def players(self, appid: int) -> int | None:
        async def load() -> int | None:
            return parse_players(await self._get(PLAYERS_URL, {"appid": str(appid)}))

        return await self._cached(("players", appid), PLAYERS_TTL, load)

    async def overview(self, appid: int) -> Overview | None:
        game, extras, players = await asyncio.gather(
            self.game(appid), self.extras(appid), self.players(appid)
        )
        return Overview(game, extras or Extras(), players) if game is not None else None

    async def prices(self, appids: list[int], *, fresh: bool = False) -> dict[int, Price] | None:
        """None when any part is missing; games without a price are left out. `fresh` asks
        Steam again, for prices that decide what a member gets told."""
        prices: dict[int, Price] = {}
        ordered = sorted(set(appids))
        for start in range(0, len(ordered), PRICES_PER_REQUEST):
            ids = ",".join(map(str, ordered[start : start + PRICES_PER_REQUEST]))

            async def load(ids: str = ids) -> dict[int, Price] | None:
                params = {"appids": ids, "cc": "kr", "l": "koreana", "filters": "price_overview"}
                return parse_prices(await self._get(DETAILS_URL, params))

            if fresh:
                self._cache.pop(("prices", ids), None)
            part = await self._cached(("prices", ids), HOUR, load)
            if part is None:
                return None
            prices |= part
        return prices

    async def giveaways(self) -> list[Giveaway] | None:
        async def load() -> list[Giveaway] | None:
            params = {"locale": "ko", "country": "KR", "allowCountries": "KR"}
            return parse_epic(await self._get(EPIC_URL, params))

        return await self._cached(("epic",), EPIC_TTL, load)
