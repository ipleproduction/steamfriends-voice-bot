from __future__ import annotations

import asyncio
import copy
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from bot import steamapi
from bot.steamapi import (
    EPIC_FREE_PAGE,
    Price,
    SteamApi,
    parse_epic,
    parse_extras,
    parse_game,
    parse_players,
    parse_prices,
    parse_search,
)

from .conftest import Clock, kst

# Real answers of 2026-12-24, shortened.
SEARCH = json.loads(r"""{"total":10,"items":[
{"type":"app","name":"Lethal Company","id":1966720,"price":{"currency":"KRW","initial":1100000,"final":1100000},"tiny_image":"https:\/\/shared.akamai.steamstatic.com\/store_item_assets\/steam\/apps\/1966720\/capsule_231x87.jpg?t=1775380053","metascore":""},
{"type":"app","name":"Lethal League Blaze","id":553310,"price":{"currency":"KRW","initial":2050000,"final":1025000},"tiny_image":"https:\/\/shared.akamai.steamstatic.com\/store_item_assets\/steam\/apps\/553310\/capsule_231x87.jpg?t=1785851690","metascore":""}]}""")
DETAILS = json.loads(r"""{"1966720":{"success":true,"data":{"type":"game","name":"Lethal Company","steam_appid":1966720,"is_free":false,
"short_description":"A co-op horror about scavenging at abandoned moons to sell scrap to the Company.",
"supported_languages":"영어<strong>*<\/strong><br><strong>*<\/strong>음성이 지원되는 언어",
"header_image":"https:\/\/shared.akamai.steamstatic.com\/store_item_assets\/steam\/apps\/1966720\/header.jpg?t=1775380053",
"price_overview":{"currency":"KRW","initial":1100000,"final":1100000,"discount_percent":0,"initial_formatted":"","final_formatted":"₩ 11,000"},
"categories":[{"id":2,"description":"싱글 플레이어"},{"id":1,"description":"멀티플레이어"},{"id":9,"description":"협동"},{"id":38,"description":"온라인 협동"}],
"release_date":{"coming_soon":false,"date":"2023년 10월 23일"}}}}""")
PRICES = json.loads(r"""{"1966720":{"success":true,"data":{"price_overview":{"currency":"KRW","initial":1100000,"final":1100000,"discount_percent":0}}},
"892970":{"success":true,"data":{"price_overview":{"currency":"KRW","initial":3200000,"final":2560000,"discount_percent":20}}},"730":{"success":true,"data":[]}}""")
BROWSE = json.loads(r"""{"response":{"store_items":[{"item_type":0,"id":892970,"success":1,"name":"Valheim","appid":892970,
"reviews":{"summary_filtered":{"review_count":504246,"percent_positive":93,"review_score":8,"review_score_label":"매우 긍정적"}},
"best_purchase_option":{"packageid":285032,"discount_pct":20,"active_discounts":[{"discount_amount":"640000","discount_description":"#discount_desc_preset_special","discount_end_date":1799085600}]}}]}}""")
EPIC = json.loads(r"""{"data":{"Catalog":{"searchStore":{"elements":[
{"title":"Mystery Game 9 - Holiday Sale 2026","id":"b515df1279a240a493e3841f3e6a0dc3","description":"Mystery Game 9 - Holiday Sale 2026","offerType":"OTHERS",
"keyImages":[{"type":"OfferImageWide","url":"https://cdn1.epicgames.com/offer/d5241c76f178492ea1540fce45616757/free-games-teaser-2560x1440.jpg"}],
"productSlug":"[]","catalogNs":{"mappings":[]},"offerMappings":[],
"price":{"totalPrice":{"discountPrice":0,"originalPrice":0,"currencyCode":"KRW","currencyInfo":{"decimals":0}}},
"promotions":{"promotionalOffers":[],"upcomingPromotionalOffers":[{"promotionalOffers":[{"startDate":"2026-12-24T16:00:00.000Z","endDate":"2026-12-25T16:00:00.000Z","discountSetting":{"discountType":"PERCENTAGE","discountPercentage":0}}]}]}},
{"title":"Fortune Seller","id":"86cc1add6fcb4338a3507126ecb8c12b","description":"Fortune Seller","offerType":"OTHERS",
"keyImages":[{"type":"OfferImageTall","url":"https://cdn1.epicgames.com/spt-assets/3c/fortune-seller-jyflw.jpg"},{"type":"OfferImageWide","url":"https://cdn1.epicgames.com/spt-assets/3c/fortune-seller-dsox8.jpg"}],
"productSlug":"fortune-seller-218103","catalogNs":{"mappings":[]},"offerMappings":[],
"price":{"totalPrice":{"discountPrice":0,"originalPrice":0,"currencyCode":"KRW","currencyInfo":{"decimals":0}}},
"promotions":{"promotionalOffers":[{"promotionalOffers":[{"startDate":"2026-12-23T16:00:00.000Z","endDate":"2026-12-24T16:00:00.000Z","discountSetting":{"discountType":"PERCENTAGE","discountPercentage":0}}]}],"upcomingPromotionalOffers":[]}}]}}}}""")


def test_search():
    first, second = parse_search(SEARCH)
    assert (first.appid, first.title, first.price) == (1966720, "Lethal Company", Price(11000, 11000, 0))
    assert second.price == Price(20500, 10250, 50) and second.image.startswith("https://")
    assert parse_search({"total": 0, "items": []}) == []


def test_game():
    game = parse_game(DETAILS, 1966720)
    assert game.title == "Lethal Company" and game.price == Price(11000, 11000, 0)
    assert game.modes == ("온라인 협동", "혼자서도 가능") and game.korean == "none"
    assert game.url == "https://store.steampowered.com/app/1966720/" and game.release is None


@pytest.mark.parametrize(
    "languages, korean",
    [("영어, 한국어", "text"), ("한국어<strong>*</strong>, 영어", "voice"), ("영어", "none"), (None, None)],
)
def test_korean_support(languages, korean):
    data = copy.deepcopy(DETAILS)
    data["1966720"]["data"]["supported_languages"] = languages
    assert parse_game(data, 1966720).korean == korean


def test_prices_leave_unknown_games_out():
    assert parse_prices(PRICES) == {1966720: Price(11000, 11000, 0), 892970: Price(32000, 25600, 20)}


def test_extras_and_players():
    extras = parse_extras(BROWSE)
    assert (extras.review, extras.review_percent, extras.sale_ends) == ("매우 긍정적", 93, 1799085600)
    assert parse_players({"response": {"player_count": 3300, "result": 1}}) == 3300


def test_epic():
    now, later = parse_epic(EPIC)
    assert now.title == "Fortune Seller" and now.ends_at == kst(2026, 12, 25, 1)
    assert now.url == "https://store.epicgames.com/ko/p/fortune-seller-218103"
    assert now.image.endswith("dsox8.jpg")
    assert later.url == EPIC_FREE_PAGE and later.starts_at == now.ends_at


def epic_offer(data):
    return data["data"]["Catalog"]["searchStore"]["elements"][1]


def test_epic_ignores_ordinary_sales_and_permanently_free_games():
    data = copy.deepcopy(EPIC)
    promotion = epic_offer(data)["promotions"]["promotionalOffers"][0]["promotionalOffers"][0]
    promotion["discountSetting"]["discountPercentage"] = 50
    assert [g.title[:7] for g in parse_epic(data)] == ["Mystery"]
    epic_offer(data)["promotions"] = None
    assert [g.title[:7] for g in parse_epic(data)] == ["Mystery"]


def test_epic_original_price_respects_decimals():
    data = copy.deepcopy(EPIC)
    epic_offer(data)["price"]["totalPrice"] |= {"originalPrice": 1550000, "currencyInfo": {"decimals": 2}}
    assert parse_epic(data)[0].original == 15500


def test_unsafe_links_and_images_are_dropped():
    data = copy.deepcopy(EPIC)
    epic_offer(data)["productSlug"] = "../../@evil.example"
    epic_offer(data)["keyImages"] = [{"type": "OfferImageWide", "url": "http://evil.example/a.png"}]
    gift = parse_epic(data)[0]
    assert gift.url == EPIC_FREE_PAGE and gift.image is None


def mutations(value):
    """Every version of `value` with one node replaced by something of the wrong type."""
    yield from (None, [], {}, "x", -1, True, 10**30, [None], {"0": None})
    if isinstance(value, dict):
        for key in value:
            yield from ({**value, key: changed} for changed in mutations(value[key]))
    elif isinstance(value, list):
        for i in range(len(value)):
            yield from (value[:i] + [changed] + value[i + 1 :] for changed in mutations(value[i]))


@pytest.mark.parametrize(
    "parse, sample",
    [
        (parse_search, SEARCH),
        (lambda d: parse_game(d, 1966720), DETAILS),
        (parse_prices, PRICES),
        (parse_extras, BROWSE),
        (parse_epic, EPIC),
        (parse_players, {"response": {"player_count": 1}}),
    ],
)
def test_wrong_types_never_raise(parse, sample):
    for broken in mutations(sample):
        parse(broken)


# requests -----------------------------------------------------------------


class Api(SteamApi):
    def __init__(self, answer):
        self.now = Clock(1000.0)
        super().__init__(clock=self.now)
        self.answer, self.calls, self.gate = answer, [], None

    async def _get(self, url, params):
        self.calls.append((url, params))
        if self.gate:
            await self.gate.wait()
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


async def test_answers_are_kept_for_an_hour():
    api = Api(SEARCH)
    await api.search("Lethal ")
    await api.search("lethal")
    assert len(api.calls) == 1
    api.now.advance(3601)
    await api.search("lethal")
    assert len(api.calls) == 2


async def test_failures_are_quiet_and_not_kept():
    api = Api(OSError("down"))
    assert await api.search("lethal") is None and await api.overview(1) is None
    assert await api.prices([1]) is None and await api.giveaways() is None
    api.answer = SEARCH
    assert len(await api.search("lethal")) == 2


async def test_same_question_is_asked_once_and_survives_an_impatient_caller():
    api = Api(SEARCH)
    api.gate = asyncio.Event()
    impatient = asyncio.create_task(api.search("lethal"))
    patient = asyncio.create_task(api.search("lethal"))
    await asyncio.sleep(0)
    impatient.cancel()
    await asyncio.sleep(0)
    api.gate.set()
    assert len(await patient) == 2 and len(api.calls) == 1


async def test_prices_are_asked_in_groups():
    api = Api(PRICES)
    await api.prices(list(range(1, 121)))
    assert [len(params["appids"].split(",")) for _, params in api.calls] == [50, 50, 20]
    assert await api.prices([]) == {}


async def test_fresh_prices_replace_the_kept_ones():
    api = Api(PRICES)
    await api.prices([892970])
    api.answer = {"892970": {"success": True, "data": []}}
    assert await api.prices([892970]) == {892970: Price(32000, 25600, 20)} | {1966720: Price(11000, 11000, 0)}
    assert await api.prices([892970], fresh=True) == {} == await api.prices([892970])
    assert len(api.calls) == 2


async def test_the_cache_stays_small(monkeypatch):
    monkeypatch.setattr(steamapi, "MAX_CACHED", 3)
    api = Api(SEARCH)
    for term in "abcde":
        await api.search(term)
    assert len(api._cache) == 3


async def test_http_problems():
    """Against a server on this machine, with the real client."""
    seen = []

    async def handle(request):
        seen.append(request.path)
        if request.path == "/moved":
            raise web.HTTPFound("/ok")
        if request.path == "/busy":
            raise web.HTTPTooManyRequests()
        if request.path == "/huge":
            return web.Response(body=b" " * (steamapi.MAX_BYTES + 1))
        return web.json_response({"ok": 1})

    app = web.Application()
    app.router.add_get("/{name}", handle)
    clock = Clock(0.0)
    api = SteamApi(clock=clock)
    async with TestServer(app) as server:
        assert await api._get(str(server.make_url("/ok")), {}) == {"ok": 1}
        for name in ("/moved", "/huge", "/busy", "/busy"):
            with pytest.raises(RuntimeError):
                await api._get(str(server.make_url(name)), {})
        assert seen.count("/busy") == 1 and seen.count("/ok") == 1
        clock.advance(steamapi.BACKOFF_SECONDS + 1)
        with pytest.raises(RuntimeError):
            await api._get(str(server.make_url("/busy")), {})
        assert seen.count("/busy") == 2
        await api.close()
