from __future__ import annotations

import asyncio
import types

import discord
import pytest

from bot import callroom, ui
from bot.callroom import CallRooms, LimitForm, MemberCount, NameForm, RoomPanel, room_name

from .test_guestroom import Guild, Member, enter, state


class CallGuild(Guild):
    """Rooms can also be edited."""

    def add(self, id, **kw):
        channel = super().add(id, **kw)
        channel.edits, channel.name, channel.user_limit = [], "old", 0
        channel.permissions_for = lambda who: self.me.guild_permissions

        async def edit(reason, **changes):
            channel.edits.append(changes)
            channel.name = changes.get("name", channel.name)
            channel.user_limit = changes.get("user_limit", channel.user_limit)

        channel.edit = edit
        return channel


@pytest.fixture
def env(store):
    guild = CallGuild()
    lobby = guild.add(100)
    store.set_setting(CallRooms.lobby_key, "100")
    return CallRooms(types.SimpleNamespace(store=store, online=True)), guild, lobby


class Message:
    def __init__(self):
        self.views = []

    async def edit(self, view, allowed_mentions):
        self.views.append(view)


class Interaction:
    def __init__(self, user_id, channel):
        self.user, self.channel = types.SimpleNamespace(id=user_id), channel
        self.guild = getattr(channel, "guild", None)
        self.message, self.said, self.modals, self.menus, self.done = Message(), [], [], [], False
        self.response = types.SimpleNamespace(
            send_message=self._say, defer=self._defer, send_modal=self._modal, is_done=lambda: self.done
        )
        self.followup = types.SimpleNamespace(send=self._say)

    async def _say(self, text=None, view=None, **kw):
        assert kw.get("ephemeral")
        self.said.append(text)
        self.menus.append(view)

    async def _defer(self, **kw):
        assert not self.done
        self.done = True

    async def _modal(self, modal):
        assert not self.done
        self.modals.append(modal)

    async def edit_original_response(self, content, view):
        self.said.append(content)


def text_of(view):
    return "\n".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))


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
    assert owner.id in room.voice_states and "user1" in text_of(room.views[0])
    assert store.excluded_channels() == set()


async def test_empty_room_disappears(env):
    rooms, _, _ = env
    owner, room = await open_room(env)
    owner.place(None)
    await rooms.on_voice(owner, state(room), state(None))
    assert room.deleted and rooms.rooms() == {}


async def test_nothing_is_deleted_during_an_outage(env):
    rooms, guild, _ = env
    owner, room = await open_room(env)
    guild.unavailable = True
    owner.place(None)
    await rooms.on_voice(owner, state(room), state(None))
    assert not room.deleted


async def test_member_who_went_elsewhere_is_not_pulled_back(env):
    rooms, guild, lobby = env
    other, owner = guild.add(400), Member(guild, 1)
    create = guild.create_voice_channel

    async def slow(name, **kw):
        owner.place(other)
        return await create(name, **kw)

    guild.create_voice_channel = slow
    owner.place(lobby)
    await rooms.on_voice(owner, state(None), state(lobby))
    assert 1 in other.voice_states and guild.created[0][2].deleted


async def test_room_made_after_the_timeout_is_removed(env, monkeypatch):
    rooms, guild, lobby = env
    create = guild.create_voice_channel

    async def slow(name, **kw):
        await asyncio.sleep(0.05)
        return await create(name, **kw)

    guild.create_voice_channel = slow
    monkeypatch.setattr("bot.temprooms.CREATE_TIMEOUT_SECONDS", 0.01)
    owner = Member(guild, 1)
    owner.place(lobby)
    await rooms.on_voice(owner, state(None), state(lobby))
    await asyncio.sleep(0.1)
    assert guild.created[0][2].deleted and rooms.rooms() == {}


async def test_who_may_change_the_room(env):
    rooms, guild, _ = env
    owner, room = await open_room(env)
    friend = Member(guild, 2)
    assert rooms.require_host(Interaction(1, room)) is room
    with pytest.raises(ui.Refusal, match="들어와 있는"):
        rooms.require_inside(Interaction(2, room))
    friend.place(room)
    assert rooms.require_inside(Interaction(2, room)) is room
    with pytest.raises(ui.Refusal, match="방 주인"):
        rooms.require_host(Interaction(2, room))
    owner.place(None)
    assert rooms.require_host(Interaction(2, room)) is room
    with pytest.raises(ui.Refusal, match="사라진"):
        rooms.require_host(Interaction(2, guild.add(999)))


async def test_panel_survives_restarts(env):
    assert RoomPanel(env[0]).is_persistent()


async def test_lock_toggles_and_redraws(env):
    rooms, guild, _ = env
    _, room = await open_room(env)
    Member(guild, 2).place(room)
    press = Interaction(1, room)
    await RoomPanel(rooms).lock(press)
    assert room.edits == [{"user_limit": 2}] and rooms.locked(room.id)
    assert "지금 있는 사람만" in text_of(press.message.views[0])
    again = Interaction(1, room)
    await RoomPanel(rooms).lock(again)
    assert room.edits[1] == {"user_limit": 0} and not rooms.locked(room.id)
    assert "제한 없음" in text_of(again.message.views[0])


async def test_leaving_a_locked_room_does_not_free_a_seat(env):
    rooms, guild, _ = env
    _, room = await open_room(env)
    friend = Member(guild, 2)
    friend.place(room)
    await RoomPanel(rooms).lock(Interaction(1, room))
    friend.place(None)
    await rooms.on_voice(friend, state(room), state(None))
    assert room.user_limit == 1 and rooms.locked(room.id)
    await RoomPanel(rooms).lock(Interaction(1, room))
    friend.place(room)
    friend.place(None)
    await rooms.on_voice(friend, state(room), state(None))
    assert room.user_limit == 0


async def test_a_tightening_that_lands_after_an_unlock_is_undone(env):
    rooms, guild, _ = env
    _, room = await open_room(env)
    friend = Member(guild, 2)
    friend.place(room)
    await RoomPanel(rooms).lock(Interaction(1, room))
    friend.place(None)
    plain_edit, unlocked = room.edit, False

    async def edit(**changes):
        nonlocal unlocked
        if changes.get("user_limit") == 1 and not unlocked:
            unlocked = True
            await rooms.set_limit(room, 0)
        return await plain_edit(**changes)

    room.edit = edit
    await rooms.keep_locked(room)
    assert room.user_limit == 0 and not rooms.locked(room.id)


async def test_no_room_is_deleted_while_missed_events_are_replayed(env):
    rooms, guild, _ = env
    owner, room = await open_room(env)
    rooms.bot.online = False
    owner.place(None)
    await rooms.on_voice(owner, state(room), state(None))
    assert room.id in rooms.rooms()
    rooms.bot.online = True
    await rooms.on_voice(owner, state(room), state(None))
    assert room.id not in rooms.rooms()


async def test_a_late_tightening_does_not_undo_an_unlock(env, monkeypatch):
    rooms, guild, _ = env
    _, room = await open_room(env)
    friend = Member(guild, 2)
    friend.place(room)
    await RoomPanel(rooms).lock(Interaction(1, room))
    friend.place(None)
    plain_edit, go = room.edit, asyncio.Event()

    async def slow_edit(**changes):
        if changes.get("user_limit") == 1:
            await go.wait()
        return await plain_edit(**changes)

    room.edit = slow_edit
    monkeypatch.setattr("bot.callroom.RENAME_TIMEOUT_SECONDS", 0.01)
    await rooms.keep_locked(room)
    await RoomPanel(rooms).lock(Interaction(1, room))
    go.set()
    await asyncio.sleep(0.01)
    assert room.user_limit == 0


async def test_removing_needs_the_role_permission(env):
    rooms, guild, _ = env
    _, room = await open_room(env)
    guild.me.guild_permissions = discord.Permissions(manage_roles=False)
    with pytest.raises(ui.Refusal, match="역할 관리"):
        await rooms.remove(room, Member(guild, 2))


async def test_setting_a_limit_ends_the_lock(env):
    rooms, _, _ = env
    _, room = await open_room(env)
    await RoomPanel(rooms).lock(Interaction(1, room))
    form = LimitForm(rooms, room)
    form.field._value = "5"
    await form.on_submit(Interaction(1, room))
    assert not rooms.locked(room.id) and room.edits[-1] == {"user_limit": 5}


@pytest.mark.parametrize(
    "make, value, expected",
    [
        (NameForm, "  발헤임 ", {"name": "발헤임"}),
        (NameForm, "   ", None),
        (LimitForm, "0", {"user_limit": 0}),
        (LimitForm, "-1", None),
        (LimitForm, "²", None),
    ],
)
async def test_forms(env, make, value, expected):
    rooms, _, _ = env
    _, room = await open_room(env)
    form, press = make(rooms, room), Interaction(1, room)
    form.field._value = value
    if expected is None:
        with pytest.raises(ui.Refusal):
            await form.on_submit(press)
        assert room.edits == []
    else:
        await form.on_submit(press)
        assert room.edits == [expected] and len(press.message.views) == 1


async def test_form_is_refused_after_leaving(env):
    rooms, _, _ = env
    owner, room = await open_room(env)
    form = NameForm(rooms, room)
    form.field._value = "x"
    owner.place(None)
    with pytest.raises(ui.Refusal):
        await form.on_submit(Interaction(1, room))
    assert room.edits == []


async def test_edit_reports_the_rename_limit(env, monkeypatch):
    rooms, _, _ = env
    _, room = await open_room(env)

    async def hang(**kw):
        await asyncio.sleep(10)

    room.edit = hang
    monkeypatch.setattr(callroom, "RENAME_TIMEOUT_SECONDS", 0.01)
    with pytest.raises(ui.Refusal, match="10분에 두 번"):
        await rooms.edit(room, name="x")


async def pick(menu, user_id, room, target):
    menu.menu._values = [str(target)]
    choice = Interaction(user_id, room)
    await menu._picked(choice)
    return choice


async def test_handing_over_the_room(env):
    rooms, guild, _ = env
    _, room = await open_room(env)
    with pytest.raises(ui.Refusal, match="다른 사람이 없어요"):
        await RoomPanel(rooms).host(Interaction(1, room))
    Member(guild, 2).place(room)
    Member(guild, 3, bot=True).place(room)
    press = Interaction(1, room)
    await RoomPanel(rooms).host(press)
    assert [o.value for o in press.menus[0].menu.options] == ["2"]
    await pick(press.menus[0], 1, room, 2)
    assert rooms.rooms()[room.id] == 2 and "user2" in text_of(press.message.views[0])
    with pytest.raises(ui.Refusal, match="이제 방 주인이 아니"):
        await pick(press.menus[0], 1, room, 2)


async def test_removing_someone_keeps_them_out(env):
    rooms, guild, _ = env
    _, room = await open_room(env)
    guest = Member(guild, 2)
    guest.place(room)
    access = {}

    async def set_permissions(target, overwrite, reason):
        access[target.id] = overwrite

    async def move_to(channel, reason):
        guest.place(channel)

    room.set_permissions, guest.move_to = set_permissions, move_to
    room.overwrites_for = lambda target: discord.PermissionOverwrite(view_channel=True)
    press = Interaction(1, room)
    await RoomPanel(rooms).remove(press)
    await pick(press.menus[0], 1, room, 2)
    assert access[2].connect is False and access[2].view_channel is True
    assert 2 not in room.voice_states


def test_previews_fit():
    for panel in callroom.previews().values():
        assert panel.to_components() and panel.content_length() <= 4000 and panel.is_persistent()


def test_room_name_fits_discord_limit():
    assert len(room_name("가" * 200)) <= 100


# member count ---------------------------------------------------------------


@pytest.fixture
def counted(store):
    guild = CallGuild()
    guild.chunked, guild.me = True, "me"
    guild.members = [types.SimpleNamespace(bot=b) for b in (False, False, True)]

    async def fetch_members(limit):
        for member in guild.members:
            yield member

    guild.fetch_members = fetch_members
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


def test_ranking_card_is_found_again_by_its_marker():
    from discord.components import _component_factory

    from bot.main import ranking_card, texts
    from bot.report import Ranking

    card = ranking_card(Ranking("제목", ["🥇 가 · 1분"], "부분", "기준 · voice-ranking:2026-12"))
    received = [_component_factory(c) for c in card.to_components()]
    assert any("voice-ranking:2026-12" in t for t in texts(received))
