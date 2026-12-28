from __future__ import annotations

import asyncio
import inspect
import types
from datetime import datetime

import discord
import pytest

from bot import party as module
from bot import ui
from bot.config import KST
from bot.party import CHANNEL_KEY, Draft, PanelCard, Parties, PartyCard, PartyForm, RetryCard, parse_start

from .conftest import Clock, kst

NOW = kst(2026, 12, 24, 20, 0)  # a Thursday


def http_error(kind=discord.HTTPException, status=400):
    return kind(types.SimpleNamespace(status=status, reason="x"), "x")


def check(real, *args, **kw):
    """Fail like discord.py for arguments the real method does not take."""
    inspect.signature(real).bind(None, *args, **kw)


class Message:
    def __init__(self, channel, id):
        self.channel, self.id = channel, id

    async def edit(self, **kw):
        check(discord.PartialMessage.edit, **kw)
        await asyncio.sleep(0)
        if self.channel.edit_error:
            raise self.channel.edit_error
        if self.id not in self.channel.cards:
            raise http_error(discord.NotFound, 404)
        kw["view"].to_components()
        self.channel.cards[self.id] = kw["view"]
        self.channel.edits += 1

    async def delete(self):
        self.channel.cards.pop(self.id, None)


class Channel:
    def __init__(self, id):
        self.id, self.mention = id, f"<#{id}>"
        self.cards, self.pings, self.edits, self.arrived = {}, [], 0, 0
        self.edit_error = self.send_error = None
        self.delay = 0

    async def send(self, content=None, **kw):
        check(discord.abc.Messageable.send, content, **kw)
        await asyncio.sleep(self.delay)
        if self.send_error:
            raise self.send_error
        message = Message(self, self.id * 100 + len(self.cards) + len(self.pings) + 1)
        if kw.get("view"):
            kw["view"].to_components()
            self.cards[message.id] = kw["view"]
            self.arrived += 1
        else:
            assert "https://discord.com/channels/5/" in content
            self.pings.append((content, [u.id for u in kw["allowed_mentions"].users]))
        return message

    def get_partial_message(self, id):
        return Message(self, id)


class Guild:
    def __init__(self):
        self.unavailable, self.chunked = False, True
        self.members, self.rooms = set(range(1, 60)), {900, 901}

    def get_member(self, id):
        return types.SimpleNamespace(display_name=f"회원{id}") if id in self.members else None

    def get_channel(self, id):
        return object() if id in self.rooms else None


class Interaction:
    def __init__(self, user_id, channel, message_id=None, room=None, manager=False):
        voice = types.SimpleNamespace(channel=types.SimpleNamespace(id=room)) if room else None
        self.user = types.SimpleNamespace(id=user_id, voice=voice)
        self.channel, self.guild_id = channel, 5
        self.message = types.SimpleNamespace(id=message_id)
        self.permissions = discord.Permissions(manage_guild=manager)
        self.said, self.modals, self.done = [], [], False
        self.response = types.SimpleNamespace(
            is_done=lambda: self.done, defer=self._defer, send_modal=self._modal, send_message=self._first
        )
        self.followup = types.SimpleNamespace(send=self._say)

    def _respond(self):
        assert not self.done, "already responded"
        self.done = True

    async def _defer(self, **kw):
        check(discord.InteractionResponse.defer, **kw)
        self._respond()

    async def _modal(self, modal):
        modal.to_dict()
        self._respond()
        self.modals.append(modal)

    async def _first(self, content=None, **kw):
        check(discord.InteractionResponse.send_message, content, **kw)
        self._respond()
        await self._say(content, **kw)

    async def _say(self, content=None, **kw):
        assert self.done and kw["ephemeral"]
        self.said.append(content or kw["view"])


class Bot:
    def __init__(self, store, *channels):
        self.store, self.channels = store, {c.id: c for c in channels}
        self.cfg, self.guild = types.SimpleNamespace(guild_id=5), Guild()

    def get_guild(self, id):
        return self.guild if id == 5 else None

    def get_channel(self, id):
        return self.channels.get(id)

    async def fetch_channel(self, id):
        raise http_error(discord.NotFound, 404)


@pytest.fixture
def env(store, monkeypatch):
    clock = Clock(NOW)
    monkeypatch.setattr(module.time, "time", clock)
    channel = Channel(10)
    bot = Bot(store, channel)
    return Parties(bot), channel, bot.guild, clock


async def make(env, host=1, size=3, starts=NOW + 3600, room=None):
    parties, channel, *_ = env
    interaction = Interaction(host, channel)
    interaction.done = True
    return await parties.post(interaction, Draft("리썰", size, "", ""), starts, room)


async def press(env, party, name, user_id, **kw):
    """Press through the registered persistent view, as after a restart."""
    parties, channel, *_ = env
    view = next(v for v in parties.views() if isinstance(v, PartyCard))
    interaction = Interaction(user_id, channel, party.message_id, **kw)
    item = next(i for i in view.walk_children() if getattr(i, "custom_id", None) == f"party:{name}")
    try:
        await item.callback(interaction)
    except Exception as error:
        await view.on_error(interaction, error, item)
    return interaction.said


def text_of(view):
    return "\n".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))


def buttons(view):
    return [i.label for i in view.walk_children() if isinstance(i, discord.ui.Button)]


@pytest.mark.parametrize(
    "text, now, expected",
    [
        ("지금", (24, 20, 0), (24, 20, 0)),
        ("21:30", (24, 20, 0), (24, 21, 30)),
        ("9:30", (24, 20, 0), (24, 21, 30)),
        ("9시 반", (24, 20, 0), (24, 21, 30)),
        ("9시 반", (24, 22, 0), (25, 21, 30)),
        ("9시", (24, 14, 0), (24, 21, 0)),
        ("9시", (24, 8, 0), (24, 9, 0)),
        ("1시", (24, 23, 0), (25, 1, 0)),
        ("12시", (24, 17, 0), (25, 0, 0)),
        ("내일 8시", (24, 20, 0), (25, 20, 0)),
        ("내일 오전 8시", (24, 20, 0), (25, 8, 0)),
        ("모레 21:00", (24, 20, 0), (26, 21, 0)),
        ("오늘 밤 12시", (24, 20, 0), (25, 0, 0)),
        ("밤 1시", (24, 20, 0), (25, 1, 0)),
        ("밤 1시", (24, 0, 30), (24, 1, 0)),
        ("내일 밤 0시", (24, 15, 0), (26, 0, 0)),
        ("내일 밤 12시", (24, 15, 0), (26, 0, 0)),
        ("내일 0시", (24, 15, 0), (25, 0, 0)),
        ("오늘 새벽 1시", (24, 22, 0), (25, 1, 0)),
        ("저녁 8시 30분쯤", (24, 14, 0), (24, 20, 30)),
        ("토요일 8시", (24, 20, 0), (26, 20, 0)),
        ("목요일 9시", (24, 20, 0), (24, 21, 0)),
        ("목요일 7시", (24, 20, 0), (31, 19, 0)),
        ("24시", (24, 20, 0), (25, 0, 0)),
        ("30분 뒤", (24, 20, 0), (24, 20, 30)),
        ("1시간 반 후", (24, 20, 0), (24, 21, 30)),
        ("21:30", (24, 21, 35), (24, 21, 35)),  # just passed: now
    ],
)
def test_start_times(text, now, expected):
    result = parse_start(text, datetime(2026, 12, *now, tzinfo=KST))
    assert result == datetime(2026, 12, *expected, tzinfo=KST)


@pytest.mark.parametrize(
    "text", ["", "이따가", "저녁", "25시", "9:75", "24:30", "오전 15시", "오후 0시", "저녁 12시", "뒤", "반뒤", "99시간 뒤", "9시 10시"]
)
def test_unclear_start_times_are_refused_with_an_example(text):
    with pytest.raises(ui.Refusal, match="내일 8시"):
        parse_start(text, datetime(2026, 12, 24, 20, tzinfo=KST))


def test_a_time_that_passed_today_is_refused():
    with pytest.raises(ui.Refusal, match="지난"):
        parse_start("오늘 7시", datetime(2026, 12, 24, 20, tzinfo=KST))


async def submit(parties, interaction, start="9시 반", **kw):
    form = PartyForm(parties, kw.get("room"), Draft("리썰 컴퍼니", 4, start, ""))
    form.size._values = ["4"]
    await form.on_submit(interaction)


async def test_form_posts_the_card(env):
    parties, channel, *_ = env
    interaction = Interaction(1, channel)
    await parties.open_form(interaction)
    assert interaction.modals
    interaction = Interaction(1, channel)
    await submit(parties, interaction)
    (message_id, card), = channel.cards.items()
    assert str(message_id) in interaction.said[0]
    assert "리썰 컴퍼니" in text_of(card) and "1/4명" in text_of(card) and "**회원1** 👑" in text_of(card)
    assert card.is_finished()  # presses go to the registered copy


async def test_unclear_time_keeps_what_was_typed(env):
    parties, channel, *_ = env
    interaction = Interaction(1, channel)
    await submit(parties, interaction, start="이따가")
    retry = interaction.said[0]
    assert isinstance(retry, RetryCard) and not channel.cards
    again = Interaction(1, channel)
    await next(i for i in retry.walk_children() if isinstance(i, discord.ui.Button)).callback(again)
    assert again.modals[0].start.default == "이따가" and again.modals[0].game.default == "리썰 컴퍼니"


async def test_card_goes_to_the_configured_channel_while_it_exists(env, store):
    parties, channel, *_ = env
    other = Channel(20)
    parties.bot.channels[20] = other
    store.set_setting(CHANNEL_KEY, "20")
    await make(env, host=1)
    assert other.cards and not channel.cards
    del parties.bot.channels[20]
    await make(env, host=2)
    assert channel.cards


async def test_one_open_party_per_host(env):
    parties, channel, *_ = env
    results = await asyncio.gather(make(env), make(env), return_exceptions=True)
    assert len(channel.cards) == 1 and isinstance(results[1], ui.Refusal)
    await parties.close(results[0].message_id, 1, False)
    await make(env)
    assert len(channel.cards) == 2


async def test_a_card_deleted_during_downtime_does_not_block_its_host(env):
    parties, channel, *_ = env
    await make(env)
    channel.cards.clear()
    with pytest.raises(ui.Refusal, match="정리"):
        await parties.open_form(Interaction(1, channel))
    again = Interaction(1, channel)
    await parties.open_form(again)
    assert again.modals


async def test_failed_post_leaves_nothing_behind(env):
    parties, channel, *_ = env
    channel.send_error = http_error(discord.Forbidden, 403)
    with pytest.raises(ui.Refusal, match="권한"):
        await make(env)
    channel.send_error = None
    await make(env)


async def test_late_post_is_removed(env, monkeypatch):
    parties, channel, *_ = env
    monkeypatch.setattr(module, "NETWORK_TIMEOUT_SECONDS", 0.01)
    channel.delay = 0.1
    with pytest.raises(ui.Refusal):
        await make(env)
    await asyncio.sleep(0.2)
    assert channel.arrived == 1
    assert not channel.cards and not parties._select("1")


async def test_form_opens_with_a_known_game(env):
    parties, channel, *_ = env
    interaction = Interaction(1, channel)
    await parties.open_form(interaction, game="긴 이름" * 40)
    assert len(interaction.modals[0].game.default) == 80


async def test_late_edit_makes_the_tick_draw_again(env, monkeypatch):
    parties, channel, guild, _ = env
    party = await make(env)
    release = asyncio.Event()
    redraw = ui.redraw

    async def slow(message, card):
        await release.wait()
        return await redraw(message, card)

    monkeypatch.setattr(module.ui, "redraw", slow)
    monkeypatch.setattr(module, "NETWORK_TIMEOUT_SECONDS", 0.01)
    await press(env, party, "join", 2)
    monkeypatch.setattr(module.ui, "redraw", redraw)
    monkeypatch.setattr(module, "NETWORK_TIMEOUT_SECONDS", 5)
    await press(env, party, "join", 3)
    release.set()
    await asyncio.sleep(0.05)
    assert "2/3명" in text_of(channel.cards[party.message_id])  # the old card came last
    await parties.tick(guild)
    assert "3/3명" in text_of(channel.cards[party.message_id])


async def test_two_people_press_for_the_last_seat(env):
    parties, channel, *_ = env
    party = await make(env, size=2)
    said = await asyncio.gather(press(env, party, "join", 2), press(env, party, "join", 3))
    assert said[0] == [] and "대기 1번" in said[1][0]
    assert parties.people(party.id) == [1, 2, 3]
    assert [ids for _, ids in channel.pings] == [[1, 2]]
    card = channel.cards[party.message_id]
    assert "대기" in buttons(card) and "대기\n1. **회원3**" in text_of(card)
    assert "이미" in (await press(env, party, "join", 3))[0]


async def test_first_waiting_member_moves_up_and_is_pinged_once(env):
    parties, channel, *_ = env
    party = await make(env, size=2)
    for user in (2, 3, 4):
        await press(env, party, "join", user)
    channel.pings.clear()
    await press(env, party, "leave", 2)
    assert [ids for _, ids in channel.pings] == [[3]]
    await press(env, party, "leave", 4)  # leaving the waiting list moves nobody
    await press(env, party, "leave", 3)
    await press(env, party, "join", 5)  # full again, already announced
    assert len(channel.pings) == 1
    assert "마감" in (await press(env, party, "leave", 1))[0]
    assert "아직" in (await press(env, party, "leave", 9))[0]


async def test_only_host_or_manager_closes(env):
    parties, channel, *_ = env
    party = await make(env)
    assert "모집한 사람만" in (await press(env, party, "close", 2))[0]
    await press(env, party, "close", 2, manager=True)
    card = channel.cards[party.message_id]
    assert buttons(card) == [] and "마감했어요" in text_of(card)
    assert "끝난" in (await press(env, party, "join", 3))[0]


async def test_room_link(env):
    parties, channel, guild, _ = env
    party = await make(env)
    assert "아직" in (await press(env, party, "room", 2))[0]
    assert "먼저" in (await press(env, party, "room", 1))[0]
    await press(env, party, "room", 1, room=900)
    assert "<#900>" in text_of(channel.cards[party.message_id])
    assert "<#900>" in (await press(env, party, "room", 2, room=901))[0]
    guild.rooms.clear()
    await parties.tick(guild)
    assert "<#900>" not in text_of(channel.cards[party.message_id])


async def test_start_from_room(env):
    parties, channel, *_ = env
    with pytest.raises(ui.Refusal):
        await parties.start_from_room(Interaction(1, channel))
    interaction = Interaction(1, channel, room=900)
    await parties.start_from_room(interaction)
    assert interaction.modals[0].room_id == 900


async def test_start_ping_once_and_finish_across_restarts(env):
    parties, channel, guild, clock = env
    party = await make(env)
    await press(env, party, "join", 2)
    await parties.tick(guild)
    assert not channel.pings
    clock.set(party.starts_at + 30)
    await parties.tick(guild)
    await Parties(parties.bot).tick(guild)
    assert [ids for _, ids in channel.pings] == [[1, 2]]
    clock.set(party.starts_at + module.FINISH_AFTER_SECONDS)
    await parties.tick(guild)
    edits = channel.edits
    await parties.tick(guild)
    assert channel.edits == edits and buttons(channel.cards[party.message_id]) == []
    assert "끝났어요" in text_of(channel.cards[party.message_id])
    clock.advance(module.KEEP_ENDED_SECONDS + 1)
    await parties.tick(guild)
    assert not parties._select("1") and not parties.people(party.id)


async def test_old_start_is_not_announced_and_now_is_not_either(env):
    parties, channel, guild, clock = env
    await make(env, host=1, starts=NOW)
    await parties.tick(guild)
    late = await make(env, host=2)
    clock.set(late.starts_at + module.START_PING_LIMIT_SECONDS + 1)
    await parties.tick(guild)
    clock.set(late.starts_at)
    await parties.tick(guild)
    assert not channel.pings


async def test_no_start_ping_for_a_card_deleted_during_downtime(env):
    parties, channel, guild, clock = env
    party = await make(env)
    await press(env, party, "join", 2)
    channel.cards.clear()
    clock.set(party.starts_at + 30)
    await parties.tick(guild)
    assert not channel.pings and not parties._select("1")


@pytest.mark.parametrize("action, expected", [("close", []), ("leave", [[1, 4]])])
async def test_start_ping_follows_changes_made_during_the_promotion_ping(env, action, expected):
    parties, channel, guild, clock = env
    party = await make(env, size=2)
    for user in (2, 3, 4):
        await press(env, party, "join", user)
    channel.pings.clear()
    guild.members.discard(2)  # so 3 moves up
    clock.set(party.starts_at + 30)
    channel.delay = 0.05
    tick = asyncio.create_task(parties.tick(guild))
    await asyncio.sleep(0.02)
    await press(env, party, action, 1 if action == "close" else 3)
    await tick
    assert [ids for text, ids in channel.pings if "시작할 시간" in text] == expected


async def test_start_ping_waits_for_a_reachable_card(env):
    parties, channel, guild, clock = env
    party = await make(env)
    clock.set(party.starts_at + 30)
    channel.edit_error = http_error()
    await parties.tick(guild)
    assert not channel.pings
    channel.edit_error = None
    await parties.tick(guild)
    await parties.tick(guild)
    assert len(channel.pings) == 1


async def test_leavers_are_dropped_but_not_during_an_outage(env):
    parties, channel, guild, _ = env
    party = await make(env, size=2)
    other = await make(env, host=5)
    for user in (2, 3):
        await press(env, party, "join", user)
    channel.pings.clear()
    guild.members -= {2, 5}
    guild.unavailable = True
    await parties.tick(guild)
    guild.unavailable, guild.chunked = False, False
    await parties.tick(guild)
    assert parties.people(party.id) == [1, 2, 3]
    guild.chunked = True
    await parties.tick(guild)
    assert parties.people(party.id) == [1, 3] and [ids for _, ids in channel.pings] == [[3]]
    assert buttons(channel.cards[other.message_id]) == []


async def test_failed_edit_is_repeated_by_the_tick(env):
    parties, channel, guild, _ = env
    party = await make(env)
    channel.edit_error = http_error()
    await press(env, party, "join", 2)
    assert "2/3명" not in text_of(channel.cards[party.message_id])
    channel.edit_error = None
    await parties.tick(guild)
    assert "2/3명" in text_of(channel.cards[party.message_id])


async def test_deleted_card_or_channel_drops_the_record(env):
    parties, channel, guild, _ = env
    one = await make(env, host=1)
    two = await make(env, host=2)
    parties.on_message_delete(one.message_id)
    assert [p.id for p in parties._select("1")] == [two.id]
    parties.bot.channels.clear()
    await parties.join(two.message_id, 3)
    assert not parties._select("1")


async def test_one_bad_record_does_not_stop_the_others(env, monkeypatch):
    parties, channel, guild, clock = env
    bad, good = await make(env, host=1), await make(env, host=2)
    draw = parties._draw

    async def broken(party_id):
        if party_id == bad.id:
            raise RuntimeError
        return await draw(party_id)

    monkeypatch.setattr(parties, "_draw", broken)
    clock.set(good.starts_at + module.FINISH_AFTER_SECONDS)
    await parties.tick(guild)
    assert parties._select("id = ?", good.id)[0].status == "finished"


async def test_row_cut_off_while_posting_is_removed(env, store):
    parties, channel, guild, _ = env
    party = await make(env)
    parties._update(party.id, message_id=None)
    await parties.tick(guild)
    assert not parties._select("1")


async def test_steam_picture_is_optional(env):
    parties, channel, *_ = env

    class Steam:
        result = types.SimpleNamespace(title="x", image="https://example.com/a.jpg", url="x")

        async def find(self, name):
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

    parties.bot.steam = Steam()
    party = await make(env)
    channel.edit_error = http_error()  # Discord rejects the picture
    await parties.add_thumbnail(party)
    assert parties._select("id = ?", party.id)[0].thumbnail is None
    channel.edit_error = None
    await parties.add_thumbnail(party)
    assert any(isinstance(i, discord.ui.Thumbnail) for i in channel.cards[party.message_id].walk_children())
    for Steam.result in (None, RuntimeError("down")):
        await parties.add_thumbnail(party)


def test_member_text_is_disarmed():
    party = module.Party(1, 1, 1, 1, "**@everyone**", 2, "<@123456789012345678> _hi_", NOW)
    text = text_of(PartyCard(None, party, ["a"]))
    assert "@everyone" not in text and "<@1234" not in text and "\\_hi" in text


async def test_previews_views_and_commands(env):
    for name, card in module.previews().items():
        assert card.to_components() and card.content_length() <= ui.TEXT_LIMIT
        assert card.is_persistent() or name == "다시 쓰기"
    views = env[0].views()
    assert all(v.is_persistent() for v in views) and isinstance(views[0], PanelCard)
    recruit, settings = env[0].commands()
    assert recruit.guild_only and recruit.default_permissions is None
    assert settings.default_permissions.manage_guild and {c.name for c in settings.commands} == {"채널", "버튼"}
    tree = discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    for command in (recruit, settings):
        command.to_dict(tree)


async def test_nobody_is_called_to_a_deleted_card(env):
    parties, channel, guild, _ = env
    party = await make(env, size=2)
    for user in (2, 3):
        await press(env, party, "join", user)
    channel.pings.clear()
    channel.cards.clear()
    await press(env, party, "leave", 2)  # 3 would move up
    assert not channel.pings and not parties._select("1")
