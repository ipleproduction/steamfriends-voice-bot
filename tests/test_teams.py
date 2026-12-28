from __future__ import annotations

import asyncio
import json
import types

import discord
import pytest

from bot import teams as module
from bot import ui
from bot.teams import Teams, split

from .conftest import Clock, kst
from .test_party import Bot, Channel, Message, buttons, check, http_error, text_of

ROOM = 900


class Room:
    id, mention = ROOM, f"<#{ROOM}>"
    guild, hidden_from = None, ()

    def permissions_for(self, reader):
        return discord.Permissions(view_channel=reader.id not in self.hidden_from)

    def __init__(self, *people, bots=()):
        self.set(people, bots)

    def set(self, people, bots=()):
        self.members = [types.SimpleNamespace(id=i, bot=i in bots) for i in (*people, *bots)]
        self.voice_states = {m.id: object() for m in self.members}


class TextChannel(Channel):
    hidden_from = ()
    permissions_for = Room.permissions_for


class Guild:
    unavailable, chunked = False, True
    default_role = types.SimpleNamespace(id=5)

    def __init__(self, room):
        self.channels, room.guild = {ROOM: room}, self
        self.members = [types.SimpleNamespace(id=i, bot=i > 90) for i in (1, 2, 3, 50, 99)]

    def get_channel(self, id):
        return self.channels.get(id)

    def get_member(self, id):
        return types.SimpleNamespace(display_name=f"회원{id}")


class Interaction:
    def __init__(self, user_id, guild, channel, room=None, message_id=None):
        voice = types.SimpleNamespace(channel=room) if room else None
        self.user = types.SimpleNamespace(id=user_id, voice=voice)
        self.guild, self.channel, self.channel_id = guild, channel, channel.id
        self.message = Message(channel, message_id)
        self.said, self.done = [], False
        self.response = types.SimpleNamespace(
            is_done=lambda: self.done, defer=self._defer
        )
        self.followup = types.SimpleNamespace(send=self._say)

    async def _defer(self, **kw):
        check(discord.InteractionResponse.defer, **kw)
        assert not self.done
        self.done = True

    async def _say(self, content=None, **kw):
        check(discord.Webhook.send, content, **kw)
        assert self.done
        if kw.get("ephemeral"):
            self.said.append(content)
            return None
        message = await self.channel.send(view=kw["view"], allowed_mentions=kw["allowed_mentions"])
        return message if kw["wait"] else None  # without wait there is no message to remember


@pytest.fixture
def env(store, monkeypatch):
    clock = Clock(kst(2026, 12, 24, 20))
    monkeypatch.setattr(module.time, "time", clock)
    channel, room = TextChannel(10), Room(1, 2, 3, 4, 5, bots=(99,))
    return Teams(Bot(store, channel)), channel, Guild(room), room, clock


async def start(env, count=2, user_id=1):
    teams, channel, guild, room, _ = env
    await teams.start(Interaction(user_id, guild, channel, room), count)
    return max(channel.cards)


async def again(env, message_id, user_id=1):
    teams, channel, guild, *_ = env
    view = teams.views()[0]
    interaction = Interaction(user_id, guild, channel, message_id=message_id)
    item = next(i for i in view.walk_children() if isinstance(i, discord.ui.Button))
    try:
        await item.callback(interaction)
    except Exception as error:
        await view.on_error(interaction, error, item)
    return interaction.said


def stored(store):
    return [json.loads(t) for (t,) in store.conn.execute("SELECT teams FROM teams_cards")]


def test_split_is_even_and_complete():
    for people in range(2, 20):
        for count in range(2, min(people, 8) + 1):
            teams = split(list(range(people)), count)
            sizes = [len(t) for t in teams]
            assert len(teams) == count and max(sizes) - min(sizes) <= 1
            assert sorted(sum(teams, [])) == list(range(people))


def test_reshuffle_changes_the_teams_when_it_can(monkeypatch):
    orders = iter([[2, 1, 4, 3], [1, 2, 3, 4], [1, 3, 2, 4]])
    monkeypatch.setattr(module.random, "sample", lambda people, n: next(orders))
    # The first two orders only repeat {1, 3} and {2, 4}.
    assert split([1, 2, 3, 4], 2, [[1, 3], [2, 4]]) == [[1, 2], [3, 4]]
    monkeypatch.undo()
    assert len(split([1, 2], 2, [[1], [2]])) == 2  # nothing else is possible


async def test_card_lists_people_but_not_bots(env, store):
    message_id = await start(env)
    card = env[1].cards[message_id]
    assert "5명을 2팀" in text_of(card) and "회원99" not in text_of(card)
    assert buttons(card) == ["다시 섞기"] and card.is_finished()
    assert sorted(sum(stored(store)[0], [])) == [1, 2, 3, 4, 5]


async def test_refusals(env):
    teams, channel, guild, room, _ = env
    with pytest.raises(ui.Refusal, match="먼저"):
        await teams.start(Interaction(1, guild, channel), 2)
    room.set((1,), bots=(98, 99))
    with pytest.raises(ui.Refusal, match="지금은 1명"):
        await teams.start(Interaction(1, guild, channel, room), 2)
    assert not channel.cards


async def test_a_hidden_room_is_not_shown_to_outsiders(env, store):
    teams, channel, guild, room, _ = env
    message_id = await start(env)
    before = stored(store)
    room.hidden_from = (50,)
    with pytest.raises(ui.Refusal, match="통화방 채팅에서"):
        await start(env)
    assert "통화방 채팅에서" in (await again(env, message_id))[0] and stored(store) == before
    channel.hidden_from = (50,)  # the same audience as the room
    await start(env)
    room.hidden_from = (99,)  # bots do not count
    await start(env)
    room.hidden_from, guild.chunked = (guild.default_role.id,), False
    with pytest.raises(ui.Refusal):
        await start(env)
    room.hidden_from, channel.id = (50,), ROOM  # the room's own chat
    await start(env)


async def test_reshuffle_uses_the_room_as_it_is_now(env, store):
    message_id = await start(env)
    env[3].set((1, 6, 7))
    env = (Teams(env[0].bot), *env[1:])  # restarted
    assert await again(env, message_id) == []
    assert sorted(sum(stored(store)[0], [])) == [1, 6, 7]
    assert "회원6" in text_of(env[1].cards[message_id])
    assert "있는 사람만" in (await again(env, message_id, user_id=2))[0]
    env[3].set((1,))
    assert "지금은 1명" in (await again(env, message_id))[0]


async def test_two_presses_at_once_leave_card_and_record_equal(env, store):
    message_id = await start(env)
    await asyncio.gather(again(env, message_id, 1), again(env, message_id, 2))
    shown = text_of(env[1].cards[message_id])
    assert all(" · ".join(f"**회원{i}**" for i in team) in shown for team in stored(store)[0])


def hold_first_redraw(monkeypatch):
    """The first edit waits for the returned event; later ones go straight through."""
    release, redraw, held = asyncio.Event(), ui.redraw, []

    async def slow(message, card):
        if not held:
            held.append(card)
            await release.wait()
        return await redraw(message, card)

    monkeypatch.setattr(module.ui, "redraw", slow)
    return release


async def test_command_is_acknowledged_while_a_redraw_is_slow(env, store, monkeypatch):
    teams, channel, guild, room, _ = env
    message_id = await start(env)
    release = hold_first_redraw(monkeypatch)
    slow = asyncio.create_task(again(env, message_id))
    await asyncio.sleep(0.01)
    interaction = Interaction(2, guild, channel, room)
    command = asyncio.create_task(teams.start(interaction, 2))
    await asyncio.sleep(0.01)
    assert interaction.done and not command.done()
    release.set()
    await asyncio.gather(slow, command)
    assert len(stored(store)) == 2


async def test_late_redraw_does_not_hide_a_newer_shuffle(env, store, monkeypatch):
    teams, channel, _, room, _ = env
    message_id = await start(env)
    release = hold_first_redraw(monkeypatch)
    monkeypatch.setattr(module, "NETWORK_TIMEOUT_SECONDS", 0.05)
    assert "느려요" in (await again(env, message_id))[0]
    room.set((1, 6, 7))
    assert await again(env, message_id) == []
    release.set()
    await asyncio.sleep(0.02)
    shown = text_of(channel.cards[message_id])
    assert "회원6" in shown and "회원5" not in shown
    assert channel.edits == 3  # and no endless redrawing


async def test_late_redraw_does_not_revive_a_retired_card(env, monkeypatch):
    teams, channel, guild, *_ = env
    message_id = await start(env)
    release = hold_first_redraw(monkeypatch)
    monkeypatch.setattr(module, "NETWORK_TIMEOUT_SECONDS", 0.05)
    await again(env, message_id)
    guild.channels.clear()
    await teams.tick(guild)
    release.set()
    await asyncio.sleep(0.02)
    assert buttons(channel.cards[message_id]) == []


async def test_failed_redraw_keeps_the_shown_teams(env, store):
    message_id = await start(env)
    before = stored(store)
    env[1].edit_error = http_error()
    assert await again(env, message_id)
    assert stored(store) == before


async def test_deleted_card_is_forgotten(env, store):
    message_id = await start(env)
    env[1].cards.clear()
    await again(env, message_id)
    assert stored(store) == []
    env[0].on_message_delete(await start(env))
    assert stored(store) == []


async def test_card_retires_with_its_room_or_after_a_day(env, store):
    teams, channel, guild, room, clock = env
    message_id = await start(env)
    await teams.tick(guild)
    assert channel.edits == 0
    guild.channels.clear()
    guild.unavailable = True
    await teams.tick(guild)
    assert channel.edits == 0
    guild.unavailable = False
    assert "끝난" in (await again(env, message_id))[0]
    await teams.tick(guild)
    await teams.tick(guild)
    assert channel.edits == 1 and buttons(channel.cards[message_id]) == [] and stored(store) == []
    assert "회원1" in text_of(channel.cards[message_id])
    guild.channels[ROOM] = room
    await start(env)
    clock.advance(module.KEEP_SECONDS + 1)
    await teams.tick(guild)
    assert stored(store) == []


async def test_previews_views_and_commands(env):
    for card in module.previews().values():
        assert card.to_components() and card.is_persistent() and card.content_length() <= ui.TEXT_LIMIT
    assert all(v.is_persistent() for v in env[0].views())
    (command,) = env[0].commands()
    option = command.parameters[0]
    assert command.guild_only and (option.min_value, option.max_value) == (2, 8)
