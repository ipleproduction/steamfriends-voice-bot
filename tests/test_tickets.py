from __future__ import annotations

import asyncio
import types

import discord
import pytest

from bot import tickets as module
from bot import ui
from bot.tickets import NUMBER_KEY, ClosedTicket, OpenTicket, Panel, Tickets

from .test_guestroom import Channel, Guild, Member, http_error


class User:
    def __init__(self, id):
        self.id = id


class TicketChannel(Channel):
    def __init__(self, guild, id, overwrites):
        super().__init__(guild, id)
        self.access, self.fail = {t.id: o for t, o in overwrites.items() if isinstance(t, Member)}, False
        self.mute = False
        self.views = []

    async def set_permissions(self, target, overwrite, reason):
        if not isinstance(target, (Member, User)):  # as strict as discord.py
            raise ValueError("target parameter must be either Member or Role")
        if self.fail:
            raise http_error()
        if overwrite is None:
            self.access.pop(target.id, None)
        else:
            self.access[target.id] = overwrite

    async def send(self, view=None, **kw):
        if self.mute:
            raise http_error()
        self.views.append(type(view))


class TicketGuild(Guild):
    def __init__(self):
        super().__init__()
        self.me = Member(self, 999, bot=True)
        self.error = None

    async def create_text_channel(self, name, category, overwrites, reason):
        await asyncio.sleep(0)
        if self.error:
            raise self.error
        channel = TicketChannel(self, 700 + len(self.created), overwrites)
        channel.name = name
        self.channels[channel.id] = channel
        self.created.append((name, overwrites, channel))
        return channel


class Log(list):
    def add(self, text, color):
        self.append(text)


@pytest.fixture
def env(store):
    guild = TicketGuild()

    async def fetch_user(id):
        return User(id)

    return Tickets(types.SimpleNamespace(store=store, fetch_user=fetch_user, server_log=Log())), guild, types.SimpleNamespace(category="etc")


async def test_opening_makes_a_private_numbered_channel(env, store):
    tickets, guild, panel = env
    store.set_setting(NUMBER_KEY, "30")
    member = Member(guild, 1)
    await tickets.open(member, panel)
    name, overwrites, channel = guild.created[0]
    assert name == "문의-0031"
    assert overwrites["everyone"].view_channel is False
    assert overwrites[member].view_channel and overwrites[guild.me].view_channel
    assert channel.views == [OpenTicket]


async def test_double_press_opens_one_channel(env):
    tickets, guild, panel = env
    member = Member(guild, 1)
    texts = await asyncio.gather(tickets.open(member, panel), tickets.open(member, panel))
    assert len(guild.created) == 1 and "이미" in texts[1]
    await tickets.open(Member(guild, 2), panel)
    assert len(guild.created) == 2


def admin(guild):
    member = Member(guild, 9)
    member.guild_permissions = discord.Permissions(administrator=True)
    return member


async def opened(env):
    tickets, guild, panel = env
    member = Member(guild, 1)
    await tickets.open(member, panel)
    return tickets, guild, member, guild.created[0][2]


async def test_failed_creation_does_not_use_up_a_number(env, store):
    tickets, guild, panel = env
    guild.error = http_error()
    with pytest.raises(ui.Refusal):
        await tickets.open(Member(guild, 1), panel)
    assert store.get_setting(NUMBER_KEY) is None and tickets.all() == {}


async def test_close_reopen_delete(env):
    tickets, guild, member, channel = await opened(env)
    boss = admin(guild)
    with pytest.raises(ui.Refusal, match="먼저 닫아"):
        await tickets.delete(channel, boss)
    await tickets.close(channel, member)
    assert 1 not in channel.access and channel.views[-1] is ClosedTicket
    with pytest.raises(ui.Refusal, match="이미"):
        await tickets.close(channel, member)
    await tickets.reopen(channel, boss)
    assert 1 in channel.access
    await tickets.close(channel, boss)
    await tickets.delete(channel, boss)
    assert channel.deleted and tickets.all() == {}


async def test_only_administrators_reopen_and_delete(env):
    tickets, guild, member, channel = await opened(env)
    with pytest.raises(ui.Refusal, match="문의한 사람과"):
        await tickets.close(channel, Member(guild, 2))
    await tickets.close(channel, member)
    for action in (tickets.reopen, tickets.delete):
        with pytest.raises(ui.Refusal, match="관리자만"):
            await action(channel, member)
    assert not channel.deleted


async def test_reopen_and_delete_at_once_do_not_lose_an_open_ticket(env):
    tickets, guild, member, channel = await opened(env)
    await tickets.close(channel, member)
    boss = admin(guild)
    results = await asyncio.gather(
        tickets.reopen(channel, boss), tickets.delete(channel, boss), return_exceptions=True
    )
    assert isinstance(results[1], ui.Refusal)
    assert not channel.deleted and tickets.all()[channel.id]["open"]


async def test_missing_controls_come_back_on_the_next_press(env):
    tickets, guild, member, channel = await opened(env)
    channel.mute = True
    await tickets.close(channel, member)
    assert channel.views == [OpenTicket]
    channel.mute = False
    with pytest.raises(ui.Refusal):
        await tickets.close(channel, member)
    assert channel.views == [OpenTicket, ClosedTicket]


async def test_closing_works_after_the_member_left(env):
    tickets, guild, member, channel = await opened(env)
    del guild.members[1]
    boss = admin(guild)
    await tickets.close(channel, boss)
    assert 1 not in channel.access
    with pytest.raises(ui.Refusal, match="나갔어요"):
        await tickets.reopen(channel, boss)


async def test_member_keeps_access_when_closing_fails(env):
    tickets, _, member, channel = await opened(env)
    channel.fail = True
    with pytest.raises(ui.Refusal, match="못했어요"):
        await tickets.close(channel, member)
    assert tickets.all()[channel.id]["open"] is True


async def test_new_ticket_is_possible_after_closing(env):
    tickets, guild, member, channel = await opened(env)
    await tickets.close(channel, member)
    await tickets.open(member, env[2])
    assert len(guild.created) == 2


async def test_buttons_survive_restarts(env):
    assert all(v(env[0]).is_persistent() for v in (Panel, OpenTicket, ClosedTicket))


def test_previews_fit():
    for card in module.previews().values():
        assert card.to_components() and card.content_length() <= 4000


async def test_the_server_log_tells_what_happened_to_a_ticket(env):
    tickets, guild, member, channel = await opened(env)
    boss, log = admin(guild), tickets.bot.server_log
    await tickets.close(channel, member)
    await tickets.reopen(channel, boss)
    await tickets.close(channel, boss)
    await tickets.delete(channel, boss)
    assert [text.split("**")[1] for text in log] == [
        "문의 열림", "문의 닫힘", "문의 다시 열림", "문의 닫힘", "문의 지움",
    ]  # fmt: skip
    assert all("<@1>" in text and channel.name in text for text in log)
    assert "\n" not in log[1] and boss.mention in log[4]
