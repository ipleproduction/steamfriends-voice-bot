from __future__ import annotations

import asyncio
import time
import types
from datetime import datetime, timezone

import discord
import pytest

from bot.guestroom import LOBBY_KEY, GuestRooms, room_name

LOBBY = 100


def http_error():
    return discord.HTTPException(types.SimpleNamespace(status=400, reason="x"), "x")


class Channel:
    def __init__(self, guild, id, age=3600):
        self.guild, self.id, self.category = guild, id, "game"
        self.voice_states, self.sent, self.invites, self.deleted = {}, [], [], False
        self.views = []
        self.created_at = datetime.fromtimestamp(time.time() - age, timezone.utc)
        self.mention = f"<#{id}>"
        self.delete_error = self.invite_error = None

    async def create_invite(self, **kw):
        if self.invite_error:
            raise self.invite_error
        self.invites.append(kw)
        return types.SimpleNamespace(url="https://discord.gg/abc")

    async def send(self, text=None, view=None, **kw):
        self.sent.append(text)
        self.views.append(view)

    async def delete(self, reason):
        if self.delete_error:
            raise self.delete_error
        self.deleted = True
        self.guild.channels.pop(self.id, None)


class Guild:
    def __init__(self, permissions=None):
        self.channels, self.members, self.created, self.unavailable = {}, {}, [], False
        self.default_role = "everyone"
        self.me = types.SimpleNamespace(guild_permissions=permissions or discord.Permissions.all())

    def get_channel(self, id):
        return self.channels.get(id)

    def get_member(self, id):
        return self.members.get(id)

    def add(self, id, **kw):
        self.channels[id] = Channel(self, id, **kw)
        return self.channels[id]

    async def create_voice_channel(self, name, **kw):
        channel = self.add(200 + len(self.created), age=0)
        self.created.append((name, kw, channel))
        return channel


class Member:
    def __init__(self, guild, id, bot=False, move_error=None):
        self.guild, self.id, self.bot, self.move_error = guild, id, bot, move_error
        self.display_name, self.mention = f"user{id}", f"<@{id}>"
        self.guild_permissions = discord.Permissions.none()
        guild.members[id] = self

    def place(self, channel):
        for c in self.guild.channels.values():
            c.voice_states.pop(self.id, None)
        if channel is not None:
            channel.voice_states[self.id] = object()

    async def move_to(self, channel, reason):
        if self.move_error:
            raise self.move_error
        self.place(channel)


def state(channel):
    return types.SimpleNamespace(channel=channel)


@pytest.fixture
def env(store):
    guild = Guild()
    lobby = guild.add(LOBBY)
    store.set_setting(LOBBY_KEY, str(LOBBY))
    return GuestRooms(types.SimpleNamespace(store=store, online=True)), guild, lobby


async def enter(rooms, member, lobby, before=None):
    member.place(lobby)
    await rooms.on_voice(member, state(before), state(lobby))


async def test_entering_the_lobby_opens_a_room_with_an_invite_link(env, store):
    rooms, guild, lobby = env
    member = Member(guild, 1)
    await enter(rooms, member, lobby)
    _, kw, room = guild.created[0]
    assert member.id in room.voice_states and not lobby.voice_states
    assert kw["category"] == "game" and kw["overwrites"]["everyone"].connect is True
    assert room.invites[0]["temporary"] is True and "guest" not in room.invites[0]
    assert "https://discord.gg/abc" in room.sent[0]
    assert room.id in store.excluded_channels()


async def test_room_is_deleted_only_when_the_last_person_leaves(env, store):
    rooms, guild, lobby = env
    owner, guest = Member(guild, 1), Member(guild, 2)
    await enter(rooms, owner, lobby)
    room = guild.created[0][2]
    guest.place(room)
    Member(guild, 3, bot=True).place(room)
    owner.place(None)
    await rooms.on_voice(owner, state(room), state(None))
    assert not room.deleted
    guest.place(None)
    await rooms.on_voice(guest, state(room), state(None))
    assert room.deleted and rooms.rooms() == {} and room.id not in store.excluded_channels()


async def test_owner_returning_to_the_lobby_goes_back_to_the_same_room(env):
    rooms, guild, lobby = env
    owner = Member(guild, 1)
    await enter(rooms, owner, lobby)
    room = guild.created[0][2]
    Member(guild, 2).place(room)
    await enter(rooms, owner, lobby, before=room)
    assert len(guild.created) == 1 and owner.id in room.voice_states and not room.deleted


async def test_failed_move_removes_the_room(env):
    rooms, guild, lobby = env
    await enter(rooms, Member(guild, 1, move_error=http_error()), lobby)
    assert guild.created[0][2].deleted and rooms.rooms() == {}


async def test_member_who_already_left_the_lobby_gets_no_room(env):
    rooms, guild, lobby = env
    await rooms.on_voice(Member(guild, 1), state(None), state(lobby))
    assert guild.created == []


async def test_member_who_moves_on_while_waiting_is_left_alone(env):
    rooms, guild, lobby = env
    member, other = Member(guild, 1), guild.add(500)
    member.place(lobby)
    live = state(lobby)
    async with rooms._lock:
        task = asyncio.create_task(rooms.on_voice(member, state(None), live))
        await asyncio.sleep(0)
        member.place(other)
        live.channel = other
    await task
    assert guild.created == [] and member.id in other.voice_states


async def test_room_survives_until_the_move_event_arrives(env):
    rooms, guild, lobby = env
    member = Member(guild, 1)

    async def slow_move(channel, reason):
        asyncio.get_running_loop().call_later(0.15, member.place, channel)

    member.move_to = slow_move
    await enter(rooms, member, lobby)
    room = guild.created[0][2]
    await rooms.on_voice(member, state(room), state(None))
    assert member.id in room.voice_states and not room.deleted


async def test_other_channels_are_never_touched(env):
    rooms, guild, _ = env
    other, member = guild.add(500), Member(guild, 1)
    await rooms.on_voice(member, state(other), state(None))
    assert not other.deleted


async def test_sweep_deletes_old_empty_rooms_only(env):
    rooms, guild, _ = env
    old, new, busy = guild.add(300), guild.add(301, age=5), guild.add(302)
    Member(guild, 9).place(busy)
    for id in (300, 301, 302, 303):  # 303 no longer exists
        rooms._remember(id, 1)
    await rooms.sweep(guild)
    assert old.deleted and not new.deleted and not busy.deleted
    assert set(rooms.rooms()) == {301, 302}


async def test_failed_delete_is_retried_by_sweep(env):
    rooms, guild, _ = env
    room = guild.add(300)
    rooms._remember(300, 1)
    room.delete_error = http_error()
    await rooms.sweep(guild)
    assert 300 in rooms.rooms()
    room.delete_error = None
    await rooms.sweep(guild)
    assert room.deleted and rooms.rooms() == {}


async def test_install_once_and_reports_missing_permissions(store):
    guild = Guild()
    rooms = GuestRooms(types.SimpleNamespace(store=store, online=True))
    category = types.SimpleNamespace(guild=guild)
    guild.me.guild_permissions = discord.Permissions(view_channel=True)
    assert "채널 관리" in await rooms.install(category) and guild.created == []
    guild.me.guild_permissions = discord.Permissions.all()
    await rooms.install(category)
    lobby = guild.created[0][2]
    assert rooms.lobby_id() == lobby.id and lobby.id in store.excluded_channels()
    assert "이미" in await rooms.install(category) and len(guild.created) == 1
    rooms.on_channel_delete(lobby.id)
    assert rooms.lobby_id() is None


def test_room_name_fits_discord_limit():
    assert len(room_name("가" * 200)) <= 100


async def test_a_long_rate_limit_window_does_not_block_room_creation(store):
    from bot.config import Config
    from bot.main import VoiceBot

    bot = VoiceBot(Config(discord_token="x", guild_id=42, api_key="k" * 32), store)
    limit = discord.http.Ratelimit(bot.http.max_ratelimit_timeout)
    limit.limit, limit.remaining = 500, 499
    limit.expires = asyncio.get_running_loop().time() + 86400
    await limit.acquire()
    assert limit.remaining == 498
