from __future__ import annotations

import asyncio
import types

import pytest

from bot.tickets import NUMBER_KEY, ClosedTicketView, OpenTicketView, PanelView, Tickets

from .test_callroom import Interaction
from .test_guestroom import Channel, Guild, Member, http_error


class User:
    def __init__(self, id):
        self.id = id


class TicketChannel(Channel):
    def __init__(self, guild, id, overwrites):
        super().__init__(guild, id)
        self.access, self.fail = {t.id: o for t, o in overwrites.items() if isinstance(t, Member)}, False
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

    async def send(self, text, view=None, **kw):
        self.sent.append(text)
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


@pytest.fixture
def env(store):
    guild = TicketGuild()

    async def fetch_user(id):
        return User(id)

    return Tickets(types.SimpleNamespace(store=store, fetch_user=fetch_user)), guild, types.SimpleNamespace(category="etc")


async def test_opening_makes_a_private_numbered_channel(env, store):
    tickets, guild, panel = env
    store.set_setting(NUMBER_KEY, "30")
    member = Member(guild, 1)
    await tickets.open(member, panel)
    name, overwrites, channel = guild.created[0]
    assert name == "문의-0031"
    assert overwrites["everyone"].view_channel is False
    assert overwrites[member].view_channel and overwrites[guild.me].view_channel
    assert channel.views == [OpenTicketView]


async def test_double_press_opens_one_channel(env):
    tickets, guild, panel = env
    member = Member(guild, 1)
    texts = await asyncio.gather(tickets.open(member, panel), tickets.open(member, panel))
    assert len(guild.created) == 1 and "이미" in texts[1]
    await tickets.open(Member(guild, 2), panel)
    assert len(guild.created) == 2


async def test_failed_creation_does_not_use_up_a_number(env, store):
    tickets, guild, panel = env
    guild.error = http_error()
    assert "못했어요" in await tickets.open(Member(guild, 1), panel)
    assert store.get_setting(NUMBER_KEY) is None and tickets.all() == {}


async def test_close_reopen_delete(env):
    tickets, guild, panel = env
    member = Member(guild, 1)
    await tickets.open(member, panel)
    channel = guild.created[0][2]
    view, press = ClosedTicketView(tickets), Interaction(9, channel)
    press.user = "admin"
    await view.delete.callback(press)
    assert not channel.deleted  # still open
    assert await tickets.close(channel) is None
    assert 1 not in channel.access and channel.views[-1] is ClosedTicketView
    assert "이미" in await tickets.close(channel)
    assert await tickets.reopen(channel) is None and 1 in channel.access
    await tickets.close(channel)
    await view.delete.callback(press)
    assert channel.deleted
    tickets.on_channel_delete(channel.id)
    assert tickets.all() == {}


async def test_closing_works_after_the_member_left(env):
    tickets, guild, panel = env
    await tickets.open(Member(guild, 1), panel)
    channel = guild.created[0][2]
    del guild.members[1]
    assert await tickets.close(channel) is None and 1 not in channel.access
    assert "나갔어요" in await tickets.reopen(channel)


async def test_member_keeps_access_when_closing_fails(env):
    tickets, guild, panel = env
    await tickets.open(Member(guild, 1), panel)
    channel = guild.created[0][2]
    channel.fail = True
    assert "못했어요" in await tickets.close(channel)
    assert tickets.all()[channel.id]["open"] is True


async def test_new_ticket_is_possible_after_closing(env):
    tickets, guild, panel = env
    member = Member(guild, 1)
    await tickets.open(member, panel)
    await tickets.close(guild.created[0][2])
    await tickets.open(member, panel)
    assert len(guild.created) == 2


async def test_buttons_survive_restarts(env):
    assert all(v(env[0]).is_persistent() for v in (PanelView, OpenTicketView, ClosedTicketView))
