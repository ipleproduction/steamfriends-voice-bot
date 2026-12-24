from __future__ import annotations

import asyncio
import types

import discord
import pytest

from bot import callroom
from bot.callroom import CallRooms, LimitModal, MemberCount, NameModal, RoomPanel, room_name

from .test_guestroom import Guild, Member, enter, http_error, state


class CallGuild(Guild):
    """Rooms can also be edited."""

    def add(self, id, **kw):
        channel = super().add(id, **kw)
        channel.edits, channel.edit_error, channel.name = [], None, "old"

        async def edit(reason, **changes):
            if channel.edit_error:
                raise channel.edit_error
            channel.edits.append(changes)
            channel.name = changes.get("name", channel.name)

        channel.edit = edit
        return channel


@pytest.fixture
def env(store):
    guild = CallGuild()
    lobby = guild.add(100)
    store.set_setting(CallRooms.lobby_key, "100")
    return CallRooms(types.SimpleNamespace(store=store)), guild, lobby


class Interaction:
    def __init__(self, user_id, channel):
        self.user, self.channel = types.SimpleNamespace(id=user_id), channel
        self.said, self.modals = [], []
        self.response = types.SimpleNamespace(
            send_message=self._say, defer=self._defer, send_modal=self._modal
        )
        self.followup = types.SimpleNamespace(send=self._say)

    async def _say(self, text, **kw):
        assert kw.get("ephemeral")
        self.said.append(text)

    async def _defer(self, **kw):
        pass

    async def _modal(self, modal):
        self.modals.append(modal)


async def open_room(env, owner_id=1):
    rooms, guild, lobby = env
    owner = Member(guild, owner_id)
    await enter(rooms, owner, lobby)
    return owner, guild.created[-1][2]


async def test_room_copies_category_permissions_and_is_counted(env, store):
    rooms, guild, _ = env
    owner, room = await open_room(env)
    _, kw, _ = guild.created[0]
    assert kw["category"] == "game" and "overwrites" not in kw
    assert owner.id in room.voice_states and "통화방을 만들었어요" in room.sent[0]
    assert store.excluded_channels() == set()


async def test_empty_room_disappears(env):
    rooms, _, _ = env
    owner, room = await open_room(env)
    owner.place(None)
    await rooms.on_voice(owner, state(room), state(None))
    assert room.deleted and rooms.rooms() == {}


async def test_who_may_change_the_room(env):
    rooms, guild, _ = env
    owner, room = await open_room(env)
    friend = Member(guild, 2)
    assert rooms.refusal(owner.id, room) is None
    assert "들어와 있는" in rooms.refusal(friend.id, room)
    friend.place(room)
    assert "방 주인" in rooms.refusal(friend.id, room)
    owner.place(None)
    assert rooms.refusal(friend.id, room) is None
    assert "사라진" in rooms.refusal(friend.id, guild.add(999))


async def test_panel_turns_strangers_away(env):
    rooms, guild, _ = env
    _, room = await open_room(env)
    panel = RoomPanel(rooms)
    stranger, owner = Interaction(2, room), Interaction(1, room)
    assert not await panel.interaction_check(stranger) and stranger.said
    assert await panel.interaction_check(owner) and not owner.said


async def test_panel_survives_restarts(env):
    assert RoomPanel(env[0]).is_persistent()


async def test_lock_and_unlock(env):
    rooms, guild, _ = env
    _, room = await open_room(env)
    Member(guild, 2).place(room)
    panel = RoomPanel(rooms)
    await panel.lock.callback(Interaction(1, room))
    await panel.unlock.callback(Interaction(1, room))
    assert room.edits == [{"user_limit": 2}, {"user_limit": 0}]


@pytest.mark.parametrize(
    "modal, value, expected",
    [
        (NameModal, "  발헤임 ", [{"name": "발헤임"}]),
        (NameModal, "   ", []),
        (LimitModal, "5", [{"user_limit": 5}]),
        (LimitModal, "0", [{"user_limit": 0}]),
        (LimitModal, "-1", []),
        (LimitModal, "²", []),
    ],
)
async def test_forms(env, modal, value, expected):
    rooms, _, _ = env
    _, room = await open_room(env)
    form, press = modal(rooms), Interaction(1, room)
    form.field._value = value
    await form.on_submit(press)
    assert room.edits == expected and len(press.said) == 1


async def test_form_is_refused_after_leaving(env):
    rooms, _, _ = env
    owner, room = await open_room(env)
    form = NameModal(rooms)
    form.field._value = "x"
    owner.place(None)
    await form.on_submit(Interaction(1, room))
    assert room.edits == []


async def test_edit_reports_rate_limit_and_errors(env, monkeypatch):
    rooms, _, _ = env
    _, room = await open_room(env)
    room.edit_error = http_error()
    assert "못했어요" in await rooms.edit(room, name="x")

    async def hang(**kw):
        await asyncio.sleep(10)

    room.edit = hang
    monkeypatch.setattr(callroom, "RENAME_TIMEOUT_SECONDS", 0.01)
    assert "10분에 두 번" in await rooms.edit(room, name="x")


def test_room_name_fits_discord_limit():
    assert len(room_name("가" * 200)) <= 100


# member count ---------------------------------------------------------------


@pytest.fixture
def counted(store):
    guild = CallGuild()
    guild.chunked, guild.me = True, "me"
    guild.members = [types.SimpleNamespace(bot=b) for b in (False, False, True)]
    return MemberCount(types.SimpleNamespace(store=store)), guild


async def test_count_channel_cannot_be_joined_except_by_the_bot(counted):
    count, guild = counted
    allowed = discord.PermissionOverwrite(connect=True, view_channel=False)
    category = types.SimpleNamespace(guild=guild, overwrites={"user": allowed})
    await count.install(category)
    name, kw, channel = guild.created[0]
    assert name == "👥 2 명 | 🤖 1 개"
    assert kw["overwrites"]["user"].connect is False and kw["overwrites"]["user"].view_channel is False
    assert kw["overwrites"]["everyone"].connect is False
    assert kw["overwrites"][guild.me].connect is True
    assert "이미" in await count.install(category)
    count.on_channel_delete(channel.id)
    assert count.channel_id() is None


async def test_count_is_renamed_only_on_change_and_not_too_often(counted, store, monkeypatch):
    count, guild = counted
    channel = guild.add(700)
    store.set_setting(callroom.COUNT_KEY, "700")
    clock = types.SimpleNamespace(time=lambda: clock.now, now=10_000.0)
    monkeypatch.setattr(callroom, "time", clock)
    await count.refresh(guild)
    await count.refresh(guild)
    assert [e["name"] for e in channel.edits] == ["👥 2 명 | 🤖 1 개"]
    guild.members.pop(0)
    await count.refresh(guild)
    assert len(channel.edits) == 1
    clock.now += 601
    await count.refresh(guild)
    assert channel.name == "👥 1 명 | 🤖 1 개"


async def test_count_waits_for_the_full_member_list(counted, store):
    count, guild = counted
    channel = guild.add(700)
    store.set_setting(callroom.COUNT_KEY, "700")
    guild.chunked = False
    await count.refresh(guild)
    assert channel.edits == []
