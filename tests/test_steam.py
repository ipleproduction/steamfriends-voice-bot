from __future__ import annotations

import asyncio
import inspect
import types
from dataclasses import replace

import discord
import pytest

from bot import steam as module
from bot import ui
from bot.steam import CHANNEL_KEY, MAX_WISHES, Steam, best_hit, previews
from bot.steamapi import Extras, Game, Giveaway, Hit, Overview, Price

from .conftest import Clock, kst

NOW = kst(2026, 12, 24, 12)
DAY = 86400
GAME, OTHER = 892970, 1966720


def error(kind=discord.HTTPException, status=500):
    return kind(types.SimpleNamespace(status=status, reason="x"), "x")


def bound(function, *args, **kwargs):
    """Arguments as discord.py would take them; unknown ones raise TypeError."""
    return inspect.signature(function).bind(None, *args, **kwargs).arguments


def text_of(view):
    items = view.walk_children()
    return "\n".join(i.content for i in items if isinstance(i, discord.ui.TextDisplay))


def button_ids(view):
    return [i.custom_id or i.url for i in view.walk_children() if isinstance(i, discord.ui.Button)]


class Message:
    def __init__(self, channel, id):
        self.channel, self.id = channel, id

    async def edit(self, **kw):
        bound(discord.PartialMessage.edit, **kw)
        if self.channel.edit_error:
            raise self.channel.edit_error
        self.channel.edited.append((self.id, kw["view"]))


class Channel:
    def __init__(self, id):
        self.id, self.mention = id, f"<#{id}>"
        self.sent, self.edited, self.error, self.edit_error = [], [], None, None

    async def send(self, **kw):
        bound(discord.abc.Messageable.send, **kw)
        await asyncio.sleep(0)
        if self.error:
            raise self.error
        kw["view"].to_components()
        users = kw["allowed_mentions"].users
        self.sent.append((kw["view"], [u.id for u in users] if users else []))
        return Message(self, 5000 + len(self.sent))

    def get_partial_message(self, id):
        return Message(self, id)


class Guild:
    unavailable, chunked = False, True

    def __init__(self):
        self.channels, self.members = {}, {1, 2, 3}

    def get_channel(self, id):
        return self.channels.get(id)

    def get_member(self, id):
        return object() if id in self.members else None


class Api:
    """What SteamApi answers, without requests."""

    def __init__(self):
        self.hits, self.gifts, self.down, self.asked = [], [], False, []
        self.now = {GAME: Price(32000, 32000, 0), OTHER: Price(11000, 11000, 0)}
        self.titles = {GAME: "Valheim", OTHER: "Lethal Company"}
        self.cached = {}  # outdated prices, given to whoever does not ask for fresh ones
        self.price_requests = 0

    async def search(self, term):
        self.asked.append(term)
        await asyncio.sleep(0)
        return None if self.down else self.hits

    async def game(self, appid):
        await asyncio.sleep(0)
        if self.down or appid not in self.titles:
            return None
        return Game(appid, self.titles[appid], "https://a.example/header.jpg", price=self.cached.get(appid, self.now.get(appid)))

    async def overview(self, appid):
        game = await self.game(appid)
        return Overview(game, Extras("매우 긍정적", 93, 10), 5) if game else None

    async def prices(self, appids, *, fresh=False):
        self.price_requests += 1
        await asyncio.sleep(0)
        known = self.now if fresh else self.now | self.cached
        return None if self.down else {a: known[a] for a in appids if a in known}

    async def giveaways(self):
        return None if self.down else self.gifts

    async def close(self):
        pass


class Interaction:
    """Follows Discord's rules: one first answer, and after a public defer the first
    followup is public whatever it asks for."""

    def __init__(self, user_id=1, message_id=None):
        self.user = types.SimpleNamespace(id=user_id)
        self.message = types.SimpleNamespace(id=message_id) if message_id else None
        self.private, self.public, self.edits = [], [], []
        self._deferred = None
        self.response = types.SimpleNamespace(
            defer=self._defer, is_done=lambda: self._done, send_message=self._send_message
        )
        self._done = False
        self.followup = types.SimpleNamespace(send=self._followup)

    async def _defer(self, *, ephemeral=False, thinking=False):
        assert not self._done
        self._done, self._deferred = True, ephemeral

    async def _send_message(self, content=None, **kw):
        assert not self._done
        bound(discord.InteractionResponse.send_message, content, **kw)
        self._done = True
        (self.private if kw.get("ephemeral") else self.public).append(content)

    async def _followup(self, content=None, **kw):
        assert self._done
        bound(discord.Webhook.send, content, **kw)
        private = kw.get("ephemeral", False) if self._deferred is None else self._deferred
        self._deferred = None
        (self.private if private else self.public).append(content or kw["view"])
        return types.SimpleNamespace(id=900) if kw.get("wait") else None

    async def delete_original_response(self):
        assert self._deferred is not None
        self._deferred = None

    async def edit_original_response(self, **kw):
        bound(discord.Interaction.edit_original_response, **kw)
        self.edits.append(kw["view"])


@pytest.fixture
def env(store):
    clock, api, guild = Clock(NOW), Api(), Guild()
    channel = guild.channels[50] = Channel(50)
    bot = types.SimpleNamespace(store=store)
    steam = Steam(bot, api, clock)
    store.set_setting(CHANNEL_KEY, "50")
    return types.SimpleNamespace(
        steam=steam, api=api, guild=guild, channel=channel, clock=clock, store=store, bot=bot
    )


def wish(env, user_id=1, appid=GAME, price=None):
    env.steam.toggle_wish(user_id, appid, env.api.titles[appid], price)


def sale(percent):
    return Price(32000, 32000 * (100 - percent) // 100, percent)


async def run_tick(env):
    await env.steam.tick(env.guild)
    if env.steam._job:
        await env.steam._job


# cards --------------------------------------------------------------------


@pytest.mark.parametrize("name", previews())
async def test_previews_fit_discord(name):
    card = previews()[name]
    card.to_components()
    assert card.is_persistent() and card.content_length() <= 4000
    assert card.total_children_count <= 40


async def test_ended_cards_have_no_buttons():
    card = previews()["무료 게임 끝남"]
    assert button_ids(card) == [] and "끝났어요" in text_of(card)


async def test_registered_view_answers_every_button(env):
    (view,) = env.steam.views()
    assert view.is_persistent() and not view.is_finished()
    ids = {i.custom_id for i in view.walk_children() if i.is_dispatchable() and i.custom_id}
    assert ids == {"steam:wish", "steam:party", "steam:unwish"}


async def test_commands(env):
    commands = {c.name: c for c in env.steam.commands()}
    assert set(commands) == {"스팀", "찜", "스팀설정"}
    assert commands["스팀설정"].default_permissions.manage_guild
    assert commands["스팀"].default_permissions is None
    tree = discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    for command in commands.values():
        command.to_dict(tree)


# finding games ------------------------------------------------------------


def test_only_the_game_really_meant_is_matched():
    hits = [Hit(1, "Twin Peaks: The Game", None, None), Hit(2, "PEAK", None, None)]
    assert best_hit(hits, "peak").appid == 2
    assert best_hit([Hit(3, "Lethal Company", None, None)], "lethal").appid == 3
    monster = [Hit(4, "Monster Hunter Rise - 추가 머리 모양 「프린세스 롤」", None, None)]
    assert best_hit(monster, "롤") is None and best_hit([], "x") is None
    assert best_hit(monster, "!!") is None


async def test_find_for_other_modules(env):
    env.api.hits = [Hit(GAME, "Valheim", "https://a.example/small.jpg", None)]
    found = await env.steam.find("valheim")
    assert found.image == "https://a.example/header.jpg"
    assert found.url == f"https://store.steampowered.com/app/{GAME}/"
    assert await env.steam.find("다른 게임") is None
    env.api.down = True
    assert await env.steam.find("valheim") is None


async def test_only_the_last_keystroke_is_looked_up(env, monkeypatch):
    monkeypatch.setattr(module, "SUGGEST_WAIT_SECONDS", 0.01)
    env.api.hits = [Hit(GAME, "Valheim" * 30, None, Price(32000, 25600, 20))]
    first, last = await asyncio.gather(env.steam.suggest(1, "val"), env.steam.suggest(1, "valh"))
    assert first == [] and env.api.asked == ["valh"]
    assert last[0].value == f"app:{GAME}" and len(last[0].name) <= 100 and "25,600원" in last[0].name


async def test_slow_search_gives_no_suggestions(env, monkeypatch):
    monkeypatch.setattr(module, "SUGGEST_WAIT_SECONDS", 0)
    monkeypatch.setattr(module, "SUGGEST_TIMEOUT_SECONDS", 0.01)
    env.api.search = lambda term: asyncio.sleep(5)
    assert await env.steam.suggest(1, "val") == []


async def test_game_card_is_public_and_its_buttons_survive_a_restart(env):
    press = Interaction()
    await env.steam.show_game(press, f"app:{GAME}")
    (view,) = press.public
    assert "Valheim" in text_of(view) and view.is_finished()
    again = Steam(env.bot, env.api, env.clock)
    press = Interaction(message_id=900)
    await again.press_wish(press)
    assert "찜했어요" in press.private[0] and again.wishes(1) == [(GAME, "Valheim")]


@pytest.mark.parametrize("down, words", [(False, "못 찾았어요"), (True, "대답하지 않아요")])
async def test_refusals_are_private(env, down, words):
    env.api.down = down
    command = env.steam.commands()[0]
    press = Interaction()
    await command.callback(press, "없는 게임")
    assert press.public == [] and words in press.private[0]


async def test_buttons_of_an_unknown_card(env):
    with pytest.raises(ui.Refusal):
        await env.steam.press_wish(Interaction(message_id=1))


async def test_party_button_opens_the_form_first(env):
    env.steam._remember(900, Game(GAME, "Valheim"))
    press = Interaction(message_id=900)
    with pytest.raises(ui.Refusal):
        await env.steam.press_party(press)
    opened = []

    async def open_form(interaction, game):
        assert not interaction.response.is_done()  # a form must be the first answer
        opened.append(game)

    env.bot.party = types.SimpleNamespace(open_form=open_form)
    await env.steam.press_party(press)
    assert opened == ["Valheim"]


# wishes -------------------------------------------------------------------


async def test_two_people_wish_at_once(env):
    env.steam._remember(900, Game(GAME, "Valheim"))
    presses = [Interaction(1, 900), Interaction(2, 900)]
    await asyncio.gather(*(env.steam.press_wish(p) for p in presses))
    assert env.steam.wishes(1) and env.steam.wishes(2)
    await env.steam.press_wish(again := Interaction(1, 900))
    assert "풀었어요" in again.private[0] and not env.steam.wishes(1) and env.steam.wishes(2)


async def test_wish_limit(env):
    for appid in range(1, MAX_WISHES + 1):
        env.steam.toggle_wish(1, appid, "x", None)
    assert "까지" in env.steam.toggle_wish(1, 999, "x", None)
    assert len(env.steam.wishes(1)) == MAX_WISHES


async def test_list_and_remove(env):
    wish(env)
    wish(env, appid=OTHER)
    wish(env, user_id=2)
    press = Interaction()
    await env.steam.show_wishes(press)
    assert not press.public and "11,000원" in text_of(press.private[0])
    press = Interaction()
    await env.steam.press_unwish(press, [str(GAME)])
    assert "Valheim" not in text_of(press.edits[0])
    assert env.steam.wishes(1) == [(OTHER, "Lethal Company")] and env.steam.wishes(2)


async def test_list_works_while_steam_is_down(env):
    wish(env)
    env.api.down = True
    await env.steam.show_wishes(press := Interaction())
    assert "Valheim" in text_of(press.private[0])


# sales --------------------------------------------------------------------


async def test_sale_pings_the_people_who_wished_once(env):
    wish(env, 1)
    wish(env, 2)
    wish(env, 3, OTHER)
    await env.steam.check_sales(env.guild)
    assert env.channel.sent == []
    env.api.now[GAME] = sale(20)
    assert await env.steam.check_sales(env.guild)
    ((view, pinged),) = env.channel.sent
    assert pinged == [1, 2] and "25,600원" in text_of(view) and "<@1>" in text_of(view)
    assert "steam:wish" in button_ids(view) and env.steam._game_of(Interaction(1, 5001))[0] == GAME
    await Steam(env.bot, env.api, env.clock).check_sales(env.guild)
    assert len(env.channel.sent) == 1


async def test_small_discounts_are_quiet_and_deeper_ones_are_not(env):
    wish(env)
    for percent, cards in ((10, 0), (30, 1), (25, 1), (30, 1), (50, 2)):
        env.api.now[GAME] = sale(percent)
        await env.steam.check_sales(env.guild)
        assert len(env.channel.sent) == cards


async def test_an_outage_or_a_gap_does_not_repeat_a_sale(env):
    wish(env)
    env.api.now[GAME] = sale(50)
    await env.steam.check_sales(env.guild)
    env.api.down = True
    assert not await env.steam.check_sales(env.guild)
    env.api.down = False
    env.api.now.pop(GAME)  # price missing from the answer
    await env.steam.check_sales(env.guild)
    env.api.now[GAME] = sale(0)
    env.clock.advance(DAY)
    await env.steam.check_sales(env.guild)
    env.api.now[GAME] = sale(50)
    await env.steam.check_sales(env.guild)
    assert len(env.channel.sent) == 1


async def test_a_long_sale_is_one_sale_and_a_later_one_is_new(env):
    wish(env)
    env.api.now[GAME] = sale(50)
    for _ in range(14):
        await env.steam.check_sales(env.guild)
        env.clock.advance(DAY)
    assert len(env.channel.sent) == 1
    env.api.now[GAME] = sale(0)
    await env.steam.check_sales(env.guild)
    env.clock.advance(30 * DAY)
    env.api.now[GAME] = sale(30)
    await env.steam.check_sales(env.guild)
    await env.steam.check_sales(env.guild)
    assert len(env.channel.sent) == 2


async def test_no_alert_for_the_discount_seen_when_wishing(env):
    env.api.now[GAME] = sale(50)
    wish(env, 1)
    wish(env, 2, price=sale(50))
    await env.steam.check_sales(env.guild)
    assert [pinged for _, pinged in env.channel.sent] == [[1]]


async def test_wishing_from_an_old_card_names_the_discount_it_counts_as_seen(env):
    env.steam._remember(900, Game(GAME, "Valheim", price=sale(0)))
    env.api.now[GAME] = sale(50)  # started after the card was posted
    await env.steam.press_wish(press := Interaction(1, 900))
    assert "50% 할인" in press.private[0] and "16,000원" in press.private[0]
    await env.steam.check_sales(env.guild)
    assert env.channel.sent == []
    env.api.now[GAME] = sale(60)
    await env.steam.check_sales(env.guild)
    assert len(env.channel.sent) == 1


async def test_wishing_ignores_an_outdated_cached_discount(env):
    env.steam._remember(900, Game(GAME, "Valheim"))
    env.api.cached[GAME] = sale(50)  # that sale is over
    await env.steam.press_wish(press := Interaction(1, 900))
    assert "할인 중" not in press.private[0]
    await env.steam.check_sales(env.guild)
    assert env.channel.sent == []
    env.api.now[GAME] = sale(30)
    await env.steam.check_sales(env.guild)
    assert len(env.channel.sent) == 1 and "30% 할인" in text_of(env.channel.sent[0][0])


async def test_taking_a_wish_back_asks_for_no_price(env):
    env.steam._remember(900, Game(GAME, "Valheim"))
    wish(env)
    await env.steam.press_wish(press := Interaction(1, 900))
    assert "풀었어요" in press.private[0] and env.api.price_requests == 0


async def test_wishing_while_steam_is_down_still_works(env):
    env.steam._remember(900, Game(GAME, "Valheim"))
    env.api.down = True
    await env.steam.press_wish(press := Interaction(1, 900))
    assert "찜했어요" in press.private[0] and env.steam.wishes(1)


async def test_failed_alert_is_tried_again(env):
    wish(env)
    env.api.now[GAME] = sale(50)
    env.channel.error = error()
    assert not await env.steam.check_sales(env.guild)
    env.channel.error = None
    assert await env.steam.check_sales(env.guild)
    assert len(env.channel.sent) == 1


async def test_one_failing_game_does_not_stop_the_others(env):
    wish(env)
    wish(env, appid=OTHER)
    env.api.now = {GAME: sale(50), OTHER: sale(30)}
    del env.api.titles[GAME]
    assert not await env.steam.check_sales(env.guild)
    assert len(env.channel.sent) == 1


async def test_seasonal_sale_comes_in_portions_deepest_first(env):
    for n in range(8):
        env.api.titles[n + 1], env.api.now[n + 1] = f"game{n}", sale(20 + n)
        wish(env, appid=n + 1)
    await env.steam.check_sales(env.guild)
    assert len(env.channel.sent) == 5 and "game7" in text_of(env.channel.sent[0][0])
    await env.steam.check_sales(env.guild)
    assert len(env.channel.sent) == 8


async def test_wishes_of_people_who_left(env):
    wish(env, 1)
    wish(env, 9)
    env.guild.chunked = False  # after an outage members may merely be missing
    await env.steam.check_sales(env.guild)
    assert env.steam.wishes(9)
    env.guild.chunked = True
    await env.steam.check_sales(env.guild)
    assert not env.steam.wishes(9) and env.steam.wishes(1)


# free games ---------------------------------------------------------------


def gift(**changes):
    base = Giveaway("a", "Fortune Seller", "https://store.epicgames.com/ko/p/x", None, "", 15500, NOW - 60, NOW + DAY)
    return replace(base, **changes)


async def test_free_game_is_posted_once(env):
    later = gift(offer_id="b", title="Mystery Game 9", starts_at=NOW + DAY, ends_at=NOW + 2 * DAY)
    env.api.gifts = [gift(), later]
    await env.steam.check_free(env.guild)
    ((view, pinged),) = env.channel.sent
    assert pinged == [] and "15,500원" in text_of(view) and "비밀 게임" in text_of(view)
    env.api.gifts = [gift(starts_at=NOW - 30)]  # corrected start
    await Steam(env.bot, env.api, env.clock).check_free(env.guild)
    assert len(env.channel.sent) == 1
    env.api.gifts = [gift(starts_at=NOW + 300 * DAY, ends_at=NOW + 301 * DAY)]
    env.clock.advance(300 * DAY)
    await env.steam.check_free(env.guild)
    assert len(env.channel.sent) == 2


async def test_failed_free_post_is_tried_again(env):
    env.api.gifts = [gift()]
    env.channel.error = error()
    assert not await env.steam.check_free(env.guild)
    env.channel.error = None
    assert await env.steam.check_free(env.guild) and len(env.channel.sent) == 1


async def test_ended_card_turns_grey_once(env):
    env.api.gifts = [gift()]
    await env.steam.check_free(env.guild)
    env.clock.advance(DAY + 1)
    env.channel.edit_error = error()
    await env.steam.close_ended(env.guild)
    env.channel.edit_error = None
    await env.steam.close_ended(env.guild)
    await env.steam.close_ended(env.guild)
    ((message_id, view),) = env.channel.edited
    assert message_id == 5001 and button_ids(view) == []


@pytest.mark.parametrize("problem", [error(discord.NotFound, 404), error(discord.Forbidden, 403)])
async def test_ended_card_that_cannot_be_reached_is_forgotten(env, problem):
    env.api.gifts = [gift()]
    await env.steam.check_free(env.guild)
    env.clock.advance(DAY + 1)
    env.channel.edit_error = problem
    await env.steam.close_ended(env.guild)
    env.channel.edit_error = None
    await env.steam.close_ended(env.guild)
    assert env.channel.edited == []


# tick ---------------------------------------------------------------------


async def test_tick_checks_only_when_due(env):
    env.api.gifts = [gift()]
    await run_tick(env)
    assert len(env.channel.sent) == 1
    env.api.gifts = [gift(offer_id="b")]
    await run_tick(env)
    assert len(env.channel.sent) == 1
    env.clock.advance(module.FREE_INTERVAL)
    await run_tick(env)
    assert len(env.channel.sent) == 2


async def test_no_pings_at_night(env):
    wish(env)
    env.api.now[GAME] = sale(50)
    env.clock.set(kst(2026, 12, 25, 3))
    await run_tick(env)
    assert env.channel.sent == []
    env.clock.set(kst(2026, 12, 25, 9))
    await run_tick(env)
    assert len(env.channel.sent) == 1


async def test_overlapping_ticks_post_once(env):
    env.api.gifts = [gift()]
    await asyncio.gather(env.steam.tick(env.guild), env.steam.tick(env.guild))
    await env.steam._job
    assert len(env.channel.sent) == 1


async def test_tick_without_a_channel_or_during_an_outage(env):
    env.api.gifts = [gift()]
    env.guild.unavailable = True
    await run_tick(env)
    env.guild.unavailable = False
    env.steam.on_channel_delete(50)
    assert env.store.get_setting(CHANNEL_KEY) == ""
    await run_tick(env)
    assert env.channel.sent == []


async def test_choosing_a_channel_checks_right_away(env):
    await run_tick(env)
    group = env.steam.commands()[2]
    channel = env.guild.channels[60] = Channel(60)
    channel.permissions_for = lambda me: discord.Permissions(view_channel=True)
    press = Interaction()
    press.guild = types.SimpleNamespace(me=None)
    await group.get_command("알림채널").callback(press, channel)
    assert "메시지 보내기" in press.private[0]
    channel.permissions_for = lambda me: discord.Permissions.all()
    press = Interaction()
    press.guild = types.SimpleNamespace(me=None)
    await group.get_command("알림채널").callback(press, channel)
    env.api.gifts = [gift()]
    await run_tick(env)
    assert len(channel.sent) == 1 and env.channel.sent == []


async def test_failed_alert_leaves_a_wish_made_anew_alone(env):
    wish(env)
    env.api.now[GAME] = sale(50)
    send = env.channel.send

    async def failing(*args, **kwargs):
        env.clock.advance(5)
        env.store.conn.execute("DELETE FROM steam_wishes")
        wish(env, price=sale(50))  # was told about the discount while wishing
        raise error()

    env.channel.send = failing
    assert not await env.steam.check_sales(env.guild)
    env.channel.send = send
    await env.steam.check_sales(env.guild)
    assert env.channel.sent == []
