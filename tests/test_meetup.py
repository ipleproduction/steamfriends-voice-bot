from __future__ import annotations

import asyncio
import inspect
import types
from datetime import datetime

import discord
import pytest

from bot import meetup, ui
from bot.meetup import CHANNEL_KEY, ConfirmForm, EventForm, Meetups, PollForm, when_text
from bot.when import parse_when

from .conftest import Clock, kst

NOW = kst(2026, 12, 24, 15, 0)
START = kst(2026, 12, 28, 19, 0)
HOUR, DAY = 3600, 86400


def error(kind=discord.HTTPException, status=400):
    return kind(types.SimpleNamespace(status=status, reason="x"), "x")


def checked(real, *args, **kw):
    """Fail on arguments the real discord.py method would not take."""
    inspect.signature(real).bind(None, *args, **kw)


class World:
    """The server as Discord sees it."""

    def __init__(self):
        self.messages, self.sent, self.edits, self.next_id = {}, [], 0, 1000
        self.dead, self.send_error, self.edit_error, self.thread_error = set(), {}, None, None
        self.members = {n: types.SimpleNamespace(id=n, display_name=f"친구{n}") for n in range(1, 30)}

    def pings(self):
        return [m for m in self.sent if m.content]


class Message:
    def __init__(self, world, channel_id, content, view, allowed_mentions):
        world.next_id += 1
        self.world, self.id, self.channel_id = world, world.next_id, channel_id
        self.content, self.view, self.allowed = content, view, allowed_mentions
        self.thread = None

    async def create_thread(self, **kw):
        checked(discord.Message.create_thread, **kw)
        assert 1 <= len(kw["name"]) <= 100 and kw["auto_archive_duration"] in (60, 1440, 4320, 10080)
        await asyncio.sleep(0)
        if self.world.thread_error:
            raise self.world.thread_error
        self.thread = kw["name"]
        return types.SimpleNamespace(id=self.id)


class Partial:
    """PartialMessageable: knows ids only."""

    def __init__(self, world, id):
        self.world, self.id = world, id

    async def send(self, content=None, **kw):
        checked(discord.abc.Messageable.send, content, **kw)
        view = kw.get("view")
        assert not (content and isinstance(view, discord.ui.LayoutView))
        assert content is None or len(content) <= 2000
        await asyncio.sleep(0)
        if self.id in self.world.send_error:
            raise self.world.send_error[self.id]
        if view:
            view.to_components()
        message = Message(self.world, self.id, content, view, kw["allowed_mentions"].to_dict())
        self.world.messages[message.id] = message
        self.world.sent.append(message)
        return message

    def get_partial_message(self, id):
        async def edit(**kw):
            checked(discord.PartialMessage.edit, **kw)
            await asyncio.sleep(0)
            if self.world.edit_error:
                raise self.world.edit_error
            if id in self.world.dead:
                raise error(discord.NotFound, 404)
            kw["view"].to_components()
            self.world.messages[id].view = kw["view"]
            self.world.edits += 1

        return types.SimpleNamespace(id=id, edit=edit)


class Channel(Partial):
    def __init__(self, world, id, permissions=None):
        super().__init__(world, id)
        self.guild, self.mention = types.SimpleNamespace(me="me"), f"<#{id}>"
        self.permissions = permissions or discord.Permissions.all()

    def permissions_for(self, _):
        return self.permissions


class Response:
    def __init__(self, owner):
        self.owner, self.done = owner, False

    def is_done(self):
        return self.done

    def _respond(self):
        if self.done:
            raise discord.InteractionResponded(self.owner)
        self.done = True

    async def defer(self, *, ephemeral=False, thinking=False):
        self._respond()
        await asyncio.sleep(0)

    async def send_message(self, content=None, **kw):
        checked(discord.InteractionResponse.send_message, content, **kw)
        self._respond()
        assert kw["ephemeral"]
        self.owner.said.append(content or kw["view"])

    async def send_modal(self, modal):
        self._respond()
        modal.to_dict()
        self.owner.modals.append(modal)

    async def edit_message(self, **kw):
        checked(discord.InteractionResponse.edit_message, **kw)
        self._respond()


class Interaction:
    type = discord.InteractionType.component

    def __init__(self, user_id, channel, message_id=None, manager=False):
        self.user = types.SimpleNamespace(id=user_id)
        self.channel = channel
        self.message = types.SimpleNamespace(id=message_id)
        self.permissions = discord.Permissions(manage_events=manager)
        self.said, self.modals = [], []
        self.response = Response(self)

        async def send(content=None, **kw):
            assert self.response.done and kw["ephemeral"]
            self.said.append(content or kw["view"])

        self.followup = types.SimpleNamespace(send=send)


class Guild:
    unavailable = False
    chunked = True

    def __init__(self, world):
        self.world, self.id = world, 1

    def get_member(self, id):
        return self.world.members.get(id)

    async def fetch_member(self, id):
        if id not in self.world.members:
            raise error(discord.NotFound, 404)


class Env:
    def __init__(self, store):
        self.store, self.world, self.clock = store, World(), Clock(NOW)
        self.guild = Guild(self.world)
        self.channels = {50: Channel(self.world, 50)}
        self.channel = self.channels[50]
        self.restart()

    def restart(self):
        self.meetups = Meetups(
            types.SimpleNamespace(
                store=self.store,
                cfg=types.SimpleNamespace(guild_id=1),
                get_channel=self.channels.get,
                get_guild=lambda _: self.guild,
                get_partial_messageable=lambda id: Partial(self.world, id),
            ),
            self.clock,
        )

    async def press(self, user_id, record_id, custom_id, values=None, **kw):
        """Through the views registered at start-up, as after a restart."""
        interaction = Interaction(user_id, self.channel, record_id, **kw)
        for view in self.meetups.views():
            for item in view.walk_children():
                if getattr(item, "custom_id", None) == custom_id:
                    if values is not None:
                        item._values = [str(v) for v in values]
                    try:
                        await item.callback(interaction)
                    except Exception as exc:
                        await view.on_error(interaction, exc, item)
                    return interaction
        raise AssertionError(custom_id)

    async def submit(self, form, user_id=1, slot=None, **kw):
        interaction = Interaction(user_id, self.channel, **kw)
        if slot is not None:
            form.slot._values = [str(slot)]
        try:
            await form.on_submit(interaction)
        except Exception as exc:
            await form.on_error(interaction, exc)
        return interaction

    async def event(self, creator=1, capacity=None, starts_at=START):
        channel = self.channel
        plan = meetup.Plan("저녁 모임", starts_at, "강남역", capacity)
        await self.meetups.create(Interaction(creator, channel), plan)
        return self.meetups.event(self.world.sent[-1].id)

    async def poll(self, slots=(START, START + DAY)):
        await self.meetups.create_poll(Interaction(1, self.channel), "스키장", [int(s) for s in slots])
        return self.world.sent[-1].id

    async def tick(self, at=None):
        if at is not None:
            self.clock.set(at)
        await self.meetups.tick(self.guild)


@pytest.fixture
def env(store):
    return Env(store)


def text(view):
    return "\n".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))


def buttons(view):
    return [i for i in view.walk_children() if isinstance(i, (discord.ui.Button, discord.ui.Select))]


def fill(form, **values):
    for name, value in values.items():
        getattr(form, name)._value = value
    return form


# events ---------------------------------------------------------------------


async def test_form_creates_a_card_with_a_thread(env):
    form = fill(EventForm(env.meetups), name="연말 모임", when="12/28 19:00", place="강남역", capacity="6명")
    said = (await env.submit(form)).said[0]
    message = env.world.sent[0]
    event = env.meetups.event(message.id)
    assert (event.starts_at, event.capacity, event.who("yes")) == (START, 6, [1])
    assert message.thread == "연말 모임" and event.thread_id == message.id
    assert message.allowed["parse"] == [] and str(message.id) in said
    assert "친구1" in text(message.view) and "<@" not in text(message.view)


async def test_card_is_posted_without_a_thread_when_not_permitted(env):
    env.world.thread_error = error(discord.Forbidden, 403)
    event = await env.event()
    assert event.thread_id is None


async def test_card_goes_to_the_set_channel(env, store):
    env.channels[60] = Channel(env.world, 60)
    store.set_setting(CHANNEL_KEY, "60")
    assert (await env.event()).channel_id == 60
    env.meetups.on_channel_delete(60)
    assert store.get_setting(CHANNEL_KEY) == "" and env.meetups.upcoming() == []
    assert (await env.event()).channel_id == 50


async def test_unreadable_form_can_be_reopened_with_its_text(env):
    form = fill(EventForm(env.meetups), name="모임", when="언젠가", place="강남역", about="회비 있음")
    retry = (await env.submit(form)).said[0]
    assert "알아보지 못했어요" in text(retry) and env.world.sent == []
    press = Interaction(1, env.channel)
    await buttons(retry)[0].callback(press)
    again = press.modals[0]
    assert (again.when.value, again.about.value) == ("언젠가", "회비 있음")


@pytest.mark.parametrize("capacity", ["0", "많이", "-3", "100"])
async def test_bad_capacity(env, capacity):
    form = fill(EventForm(env.meetups), name="모임", when="내일 7시", place="집", capacity=capacity)
    assert "정원" in text((await env.submit(form)).said[0])


async def test_answers_toggle_and_replace_each_other(env):
    event = await env.event()
    await env.press(2, event.id, "meetup:yes")
    assert env.meetups.event(event.id).who("yes") == [1, 2]
    await env.press(2, event.id, "meetup:maybe")
    assert env.meetups.event(event.id).answers == ((1, "yes"), (2, "maybe"))
    await env.press(2, event.id, "meetup:maybe")
    assert env.meetups.event(event.id).answers == ((1, "yes"),)


async def test_pressing_together_after_a_restart(env):
    event = await env.event()
    env.restart()
    await asyncio.gather(*(env.press(n, event.id, "meetup:yes") for n in range(2, 12)))
    assert len(env.meetups.event(event.id).who("yes")) == 11
    assert "참석 11" in text(env.world.messages[event.id].view)


async def test_waiting_list_moves_up_with_one_ping(env):
    event = await env.event(capacity=2)
    await asyncio.gather(*(env.press(n, event.id, "meetup:yes") for n in (2, 3, 4)))
    current = env.meetups.event(event.id)
    assert (current.who("yes"), current.who("wait")) == ([1, 2], [3, 4])
    assert "대기 3번째" in (await env.press(5, event.id, "meetup:yes")).said[0]
    # both leave at once
    await asyncio.gather(env.press(1, event.id, "meetup:no"), env.press(2, event.id, "meetup:yes"))
    current = env.meetups.event(event.id)
    assert (current.who("yes"), current.who("wait")) == ([3, 4], [5])
    pinged = [m.allowed["users"] for m in env.world.pings()]
    assert pinged == [[3], [4]] and all(m.allowed["parse"] == [] for m in env.world.pings())
    assert {m.channel_id for m in env.world.pings()} == {event.thread_id}


async def test_leaving_the_waiting_list(env):
    event = await env.event(capacity=1)
    await env.press(2, event.id, "meetup:yes")
    await env.press(2, event.id, "meetup:yes")
    assert env.meetups.event(event.id).answers == ((1, "yes"),)


async def test_edit(env):
    event = await env.event(capacity=2)
    for n in (2, 3):
        await env.press(n, event.id, "meetup:yes")
    assert "만든 사람이나 관리자만" in (await env.press(2, event.id, "meetup:edit")).said[0]
    form = (await env.press(1, event.id, "meetup:edit")).modals[0]
    assert form.when.value == when_text(START)
    # fewer seats than people
    retry = (await env.submit(fill(form, capacity="1"))).said[0]
    assert "2명 이상" in text(retry)
    # more seats: the waiting one moves up; the time was left alone, so nobody hears of it
    await env.submit(fill(form, capacity=""))
    assert env.meetups.event(event.id).who("yes") == [1, 2, 3]
    assert [m.allowed["users"] for m in env.world.pings()] == [[3]]


async def test_authority_is_checked_again_on_submit(env):
    event = await env.event()
    form = EventForm(env.meetups, meetup.Draft("a", "내일 7시", "b"), event)
    assert "만든 사람이나" in (await env.submit(form, user_id=2)).said[0]
    assert env.meetups.event(event.id).title == "저녁 모임"


async def test_new_time_pings_once_and_resets_reminders(env):
    event = await env.event()
    await env.press(2, event.id, "meetup:maybe")
    await env.tick(START - DAY)
    assert len(env.world.pings()) == 1
    form = (await env.press(9, event.id, "meetup:edit", manager=True)).modals[0]
    await env.submit(fill(form, when="12/30 19:00"), user_id=9, manager=True)
    assert "시간이 바뀌었어요" in env.world.pings()[1].content
    assert env.world.pings()[1].allowed["users"] == [1]
    await env.tick()
    assert len(env.world.pings()) == 2
    await env.tick(START + DAY)
    assert len(env.world.pings()) == 3


async def test_details_can_be_corrected_after_the_start(env):
    event = await env.event()
    env.clock.set(START + HOUR)
    form = (await env.press(1, event.id, "meetup:edit")).modals[0]
    await env.submit(fill(form, place="2차 장소"))
    assert env.meetups.event(event.id).place == "2차 장소" and env.world.pings() == []


async def test_cancel(env):
    event = await env.event()
    await env.press(2, event.id, "meetup:yes")
    assert "내 참석을 빼려면" in (await env.press(2, event.id, "meetup:cancel")).said[0]
    ask = (await env.press(1, event.id, "meetup:cancel")).said[0]
    first, second = Interaction(1, env.channel), Interaction(1, env.channel)
    await buttons(ask)[0].callback(first)
    with pytest.raises(ui.Refusal):
        await buttons(ask)[0].callback(second)
    assert [m.allowed["users"] for m in env.world.pings()] == [[2]]
    view = env.world.messages[event.id].view
    assert "취소된 일정" in text(view) and buttons(view) == []
    await env.tick(START - HOUR)
    assert len(env.world.pings()) == 1


# reminders ------------------------------------------------------------------


async def test_reminders_go_out_once_each(env):
    event = await env.event()
    await env.press(2, event.id, "meetup:yes")
    await env.press(3, event.id, "meetup:no")
    await env.tick(START - DAY - 1)
    assert env.world.pings() == []
    for at in (START - DAY, START - DAY + 60, START - HOUR, START - HOUR + 60):
        env.restart()
        await env.tick(at)
    day, hour = env.world.pings()
    assert "하루 앞" in day.content and "곧 시작" in hour.content
    assert day.allowed["users"] == [1, 2] and meetup.when_text(START) == "2026-12-28 19:00"


async def test_no_reminder_for_a_moment_before_creation(env):
    await env.event(starts_at=NOW + 2 * HOUR)
    await env.tick()
    assert env.world.pings() == []
    await env.tick(NOW + HOUR)
    assert len(env.world.pings()) == 1


async def test_no_late_reminders_after_downtime(env):
    await env.event()
    await env.tick(START - DAY + 4 * HOUR)
    await env.tick(START - HOUR + 1900)
    assert env.world.pings() == []


async def test_reminder_waits_for_discord_to_come_back(env):
    await env.event()
    env.world.edit_error = error(discord.DiscordServerError, 503)
    await env.tick(START - HOUR)
    assert env.world.pings() == []
    env.world.edit_error = None
    await env.tick(START - HOUR + 60)
    assert len(env.world.pings()) == 1


async def test_deleted_card_ends_the_event_quietly(env):
    event = await env.event()
    env.world.dead.add(event.id)
    await env.tick(START - HOUR)
    assert env.meetups.event(event.id) is None and env.world.pings() == []
    assert env.store.conn.execute("SELECT COUNT(*) FROM meetup_answers").fetchone() == (0,)


async def test_ping_falls_back_to_the_channel_when_the_thread_is_gone(env):
    event = await env.event()
    env.world.send_error[event.thread_id] = error(discord.NotFound, 404)
    await env.tick(START - HOUR)
    assert [m.channel_id for m in env.world.pings()] == [50]


async def test_one_bad_record_does_not_stop_the_others(env, monkeypatch):
    first, second = await env.event(), await env.event()
    original = env.meetups.event

    def event(event_id):
        if event_id == first.id:
            raise RuntimeError
        return original(event_id)

    monkeypatch.setattr(env.meetups, "event", event)
    await env.tick(START - HOUR)
    assert len(env.world.pings()) == 1


async def test_card_closes_itself_and_old_buttons_are_refused(env):
    event = await env.event()
    await env.tick(START + 3 * HOUR - 1)
    assert buttons(env.world.messages[event.id].view)
    env.world.edit_error = error(discord.DiscordServerError, 503)
    await env.tick(START + 3 * HOUR)
    env.world.edit_error = None
    env.restart()
    assert "끝난" in (await env.press(2, event.id, "meetup:yes")).said[0]
    assert buttons(env.world.messages[event.id].view) == []
    await env.tick(START + 31 * DAY)
    assert env.meetups.event(event.id) is None


async def test_lost_edit_is_repeated(env):
    event = await env.event()
    env.world.edit_error = error(discord.DiscordServerError, 503)
    assert (await env.press(2, event.id, "meetup:yes")).said == []
    env.world.edit_error = None
    await env.tick()
    assert "참석 2" in text(env.world.messages[event.id].view)
    edits = env.world.edits
    await env.tick()
    assert env.world.edits == edits  # idle ticks touch nothing


# leaving --------------------------------------------------------------------


async def test_member_who_left_frees_a_seat(env):
    event = await env.event(capacity=1)
    await env.press(2, event.id, "meetup:yes")
    del env.world.members[1]
    env.guild.unavailable = True
    await env.tick()
    assert env.meetups.event(event.id).who("yes") == [1]
    env.guild.unavailable = False
    await env.tick()
    await env.meetups.on_member_remove(1)
    assert env.meetups.event(event.id).answers == ((2, "yes"),)
    assert len(env.world.pings()) == 1


async def test_a_gap_in_the_member_cache_removes_nobody(env):
    event = await env.event()
    env.guild.get_member = lambda _: None
    await env.tick()
    assert env.meetups.event(event.id).who("yes") == [1]


# polls ----------------------------------------------------------------------


async def test_poll_form(env):
    form = fill(PollForm(env.meetups), name="스키장", slots="- 토요일 7시\n\n12/28 19:00\n12월 28일 저녁 7시")
    await env.submit(form)
    poll = env.meetups.poll(env.world.sent[0].id)
    assert poll.slots == (int(kst(2026, 12, 26, 19)), int(START))
    bad = await env.submit(fill(PollForm(env.meetups), name="스키장", slots="토요일 7시\n아무때나"))
    assert "아무때나" in text(bad.said[0])
    many = "\n".join(f"1/{n} 7시" for n in range(1, 10))
    for slots in ("토요일 7시", many):
        said = (await env.submit(fill(PollForm(env.meetups), name="스키장", slots=slots))).said[0]
        assert "2개에서 8개" in text(said)


async def test_votes_are_replaced(env):
    poll_id = await env.poll()
    first, second = env.meetups.poll(poll_id).slots
    await asyncio.gather(
        env.press(2, poll_id, "meetup:vote", [first, second]), env.press(3, poll_id, "meetup:vote", [second])
    )
    poll = env.meetups.poll(poll_id)
    assert poll.voters(second) == [2, 3] and poll.best(NOW) == second
    await env.press(2, poll_id, "meetup:vote", [first, 12345])
    assert env.meetups.poll(poll_id).votes == ((3, second), (2, first))
    await env.press(2, poll_id, "meetup:vote", [])
    assert env.meetups.poll(poll_id).voters(first) == []


async def test_confirming_twice_makes_one_event(env):
    poll_id = await env.poll()
    first, second = env.meetups.poll(poll_id).slots
    assert "고른 사람이 없어요" in (await env.press(1, poll_id, "meetup:confirm")).said[0]
    for n in (2, 3):
        await env.press(n, poll_id, "meetup:vote", [second])
    assert "만든 사람이나" in (await env.press(2, poll_id, "meetup:confirm")).said[0]
    form = (await env.press(1, poll_id, "meetup:confirm")).modals[0]
    assert [o.value for o in form.slot.options if o.default] == [str(second)]
    fill(form, place="지산")
    other = fill(ConfirmForm(env.meetups, env.meetups.poll(poll_id)), place="지산")
    results = await asyncio.gather(
        env.submit(form, slot=second),
        env.submit(other, slot=second),
        env.press(4, poll_id, "meetup:vote", [second]),
    )
    assert "확정하고 있어요" in results[1].said[0] and "확정하고 있어요" in results[2].said[0]
    (event,) = env.meetups.upcoming()
    assert (event.starts_at, event.place, event.who("yes")) == (second, "지산", [2, 3])
    assert [m.allowed["users"] for m in env.world.pings()] == [[2, 3]]
    view = env.world.messages[poll_id].view
    assert str(event.id) in text(view) and buttons(view) == []


async def test_failed_confirmation_leaves_the_poll_open(env):
    poll_id = await env.poll()
    slot = env.meetups.poll(poll_id).slots[0]
    await env.press(2, poll_id, "meetup:vote", [slot])
    form = fill(ConfirmForm(env.meetups, env.meetups.poll(poll_id)), place="지산")
    env.world.send_error[50] = error()
    await env.submit(form, slot=slot)
    assert env.meetups.poll(poll_id).state == "open"
    env.world.send_error.clear()
    await env.submit(form, slot=slot)
    assert env.meetups.poll(poll_id).state == "done"


async def test_poll_ends_when_every_date_has_passed(env):
    poll_id = await env.poll()
    slots = env.meetups.poll(poll_id).slots
    await env.tick(START + 1)
    await env.press(2, poll_id, "meetup:vote", slots)
    assert env.meetups.poll(poll_id).votes == ((2, slots[1]),)
    await env.tick(START + DAY)
    assert env.meetups.poll(poll_id).state == "expired"
    assert buttons(env.world.messages[poll_id].view) == []


# found in review -------------------------------------------------------------


async def test_private_thread_is_listed_for_its_members_only(env):
    base = discord.Permissions(view_channel=True)
    parent = types.SimpleNamespace(permissions_for=lambda _: base)
    thread = discord.Thread.__new__(discord.Thread)
    thread._type, thread.id, thread.parent_id = discord.ChannelType.private_thread, 70, 50
    invited = {2}

    async def get_thread_member(thread_id, user_id):
        if user_id not in invited:
            raise error(discord.NotFound, 404)
        return {"id": thread_id, "user_id": user_id, "join_timestamp": "2026-12-24T00:00:00+00:00", "flags": 0}

    thread._state = types.SimpleNamespace(http=types.SimpleNamespace(get_thread_member=get_thread_member))
    thread.guild = types.SimpleNamespace(get_channel=lambda _: parent)
    # GuildChannel.permissions_for needs a full guild; only its result matters here.
    original = discord.abc.GuildChannel.permissions_for
    discord.abc.GuildChannel.permissions_for = lambda channel, member: discord.Permissions(base.value)
    try:
        assert await meetup._may_see(thread, types.SimpleNamespace(id=2))
        assert not await meetup._may_see(thread, types.SimpleNamespace(id=3))
        base.manage_threads = True
        assert await meetup._may_see(thread, types.SimpleNamespace(id=3))
        thread.guild = types.SimpleNamespace(get_channel=lambda _: None)
        assert not await meetup._may_see(thread, types.SimpleNamespace(id=2))
    finally:
        discord.abc.GuildChannel.permissions_for = original


async def test_restart_while_the_thread_is_made_leaves_one_event(env):
    poll_id = await env.poll()
    slot = env.meetups.poll(poll_id).slots[0]
    await env.press(2, poll_id, "meetup:vote", [slot])
    env.world.thread_error = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await env.meetups.confirm(Interaction(1, env.channel), poll_id, slot, "지산")
    env.world.thread_error = None
    env.restart()
    with pytest.raises(ui.Refusal, match="끝난 투표"):
        await env.meetups.confirm(Interaction(1, env.channel), poll_id, slot, "지산")
    assert len(env.meetups.upcoming()) == 1
    await env.tick()
    assert buttons(env.world.messages[poll_id].view) == []


async def test_unshown_changes_survive_a_restart(env):
    event = await env.event()
    env.world.edit_error = error(discord.DiscordServerError, 503)
    await env.press(2, event.id, "meetup:yes")
    env.restart()
    env.world.edit_error = None
    await env.tick()
    assert "참석 2" in text(env.world.messages[event.id].view)


async def test_refused_edit_of_a_cancelled_card_is_repeated(env):
    event = await env.event()
    env.world.edit_error = error(discord.Forbidden, 403)
    await env.meetups.cancel(Interaction(1, env.channel), event.id)
    env.world.edit_error = None
    await env.tick()
    assert buttons(env.world.messages[event.id].view)  # not every minute
    await env.tick(NOW + meetup.REDRAW_RETRY_SECONDS)
    assert buttons(env.world.messages[event.id].view) == []


async def test_change_during_an_edit_is_drawn_too(env):
    event = await env.event()
    drawing = asyncio.create_task(env.meetups._draw(event.id))
    await asyncio.sleep(0)
    with env.store.transaction():
        env.store.conn.execute("UPDATE meetup_events SET title = '새 제목' WHERE id = ?", (event.id,))
        env.meetups._touch(event.id)
    await drawing
    await env.tick()
    assert "새 제목" in text(env.world.messages[event.id].view)


async def test_nobody_is_told_of_a_seat_they_gave_up(env, monkeypatch):
    event = await env.event(capacity=1)
    await env.press(2, event.id, "meetup:yes")
    show, withdrawn = env.meetups._show, []

    async def slow_show(record_id):
        if not withdrawn:
            withdrawn.append(True)
            await env.press(2, event.id, "meetup:no")
        await show(record_id)

    monkeypatch.setattr(env.meetups, "_show", slow_show)
    await env.press(1, event.id, "meetup:no")
    assert env.meetups.event(event.id).who("yes") == [] and env.world.pings() == []


async def test_no_news_about_an_event_cancelled_meanwhile(env):
    event = await env.event()
    await env.meetups.cancel(Interaction(1, env.channel), event.id)
    assert await env.meetups._ping(event.id, "시간이 바뀌었어요", [1])
    assert env.world.pings() == []


async def test_passed_candidate_leaves_the_menu_and_costs_no_votes(env):
    poll_id = await env.poll()
    first, second = env.meetups.poll(poll_id).slots
    await env.press(2, poll_id, "meetup:vote", [second])
    env.clock.set(START + 1)
    assert "지난 날짜" in (await env.press(2, poll_id, "meetup:vote", [first])).said[0]
    assert env.meetups.poll(poll_id).voters(second) == [2]
    other = await env.poll((START + 2, START + DAY))
    await env.tick(START + 3)
    menu = buttons(env.world.messages[other].view)[0]
    assert [o.value for o in menu.options] == [str(int(START + DAY))]
    edits = env.world.edits
    await env.tick(START + 60)
    assert env.world.edits == edits


async def test_refused_reminder_is_sent_once_permitted(env):
    event = await env.event()
    refused = error(discord.Forbidden, 403)
    env.world.send_error = {event.thread_id: refused, 50: refused}
    await env.tick(START - HOUR)
    env.world.send_error = {}
    await env.tick(START - HOUR + 60)
    await env.tick(START - HOUR + 120)
    assert len(env.world.pings()) == 1


async def test_reminder_that_may_have_been_posted_is_not_repeated(env):
    event = await env.event()
    env.world.send_error = {event.thread_id: error(discord.DiscordServerError, 503)}
    await env.tick(START - HOUR)
    env.world.send_error = {}
    await env.tick(START - HOUR + 60)
    assert env.world.pings() == []


async def test_list_finds_archived_threads_without_waiting_long(env, monkeypatch):
    first, second, third = [await env.event() for _ in range(3)]
    for event, channel_id in ((first, 71), (second, 72), (third, 73)):
        env.store.conn.execute(
            "UPDATE meetup_events SET channel_id = ?, title = ? WHERE id = ?",
            (channel_id, f"모임{channel_id}", event.id),
        )
    release = asyncio.Event()

    async def fetch_channel(channel_id):
        if channel_id == 72:
            raise error(discord.Forbidden, 403)
        if channel_id == 73:
            await release.wait()
        return Channel(env.world, channel_id)

    env.meetups.bot.fetch_channel = fetch_channel
    monkeypatch.setattr(meetup, "LIST_WAIT_SECONDS", 0.05)
    interaction = Interaction(2, env.channel)
    await command(env, "일정", "목록").callback(interaction)
    release.set()
    listed = text(interaction.said[0])
    assert "모임71" in listed and "모임72" not in listed and "모임73" not in listed


@pytest.mark.parametrize(
    "meanwhile, told",
    [
        ("DELETE FROM meetup_answers WHERE user_id = 2", [[1]]),
        ("DELETE FROM meetup_answers", []),
        ("UPDATE meetup_events SET state = 'cancelled'", []),
        ("UPDATE meetup_events SET starts_at = starts_at + 86400, hour_done = 0", []),
    ],
)
async def test_fallback_ping_uses_the_newest_state(env, monkeypatch, meanwhile, told):
    event = await env.event()
    await env.press(2, event.id, "meetup:yes")
    send = Partial.send

    async def refused_by_the_thread(channel, content=None, **kw):
        if channel.id == event.thread_id:
            env.store.conn.execute(meanwhile)
            raise error(discord.Forbidden, 403)
        return await send(channel, content, **kw)

    monkeypatch.setattr(Partial, "send", refused_by_the_thread)
    await env.tick(START - HOUR)
    assert [m.allowed["users"] for m in env.world.pings()] == told
    assert all("<@2>" not in m.content for m in env.world.pings())


# commands and looks ---------------------------------------------------------


def command(env, group, name):
    return next(g for g in env.meetups.commands() if g.name == group).get_command(name)


async def test_commands(env):
    member, admin = env.meetups.commands()
    assert member.default_permissions is None and admin.default_permissions.manage_guild
    for name in ("만들기", "투표"):
        interaction = Interaction(1, env.channel)
        await command(env, "일정", name).callback(interaction)
        assert interaction.modals
        env.channel.permissions = discord.Permissions.none()
        with pytest.raises(ui.Refusal, match="채널 보기"):
            await command(env, "일정", name).callback(Interaction(1, env.channel))
        env.channel.permissions = discord.Permissions.all()


async def test_list_hides_channels_the_member_cannot_see(env):
    await env.event()
    listing = command(env, "일정", "목록").callback
    interaction = Interaction(2, env.channel)
    await listing(interaction)
    assert "저녁 모임" in text(interaction.said[0])
    env.channel.permissions = discord.Permissions.none()
    interaction = Interaction(2, env.channel)
    await listing(interaction)
    assert "저녁 모임" not in text(interaction.said[0])


async def test_channel_setting(env, store):
    setting = command(env, "일정설정", "채널").callback
    env.channel.permissions = discord.Permissions(view_channel=True, send_messages=True)
    interaction = Interaction(1, env.channel)
    await setting(interaction, env.channel)
    assert store.get_setting(CHANNEL_KEY) == "50" and "스레드" in interaction.said[0]
    await setting(Interaction(1, env.channel), None)
    assert store.get_setting(CHANNEL_KEY) == ""


async def test_previews_and_registered_views(env):
    cards = meetup.previews()
    for name, card in cards.items():
        card.to_components()
        assert card.content_length() <= 4000 and card.total_children_count <= 40, name
        assert "<@" not in text(card)
    for name in ("event", "event_full", "event_longest", "poll", "poll_longest"):
        assert cards[name].is_persistent()
    assert all(view.is_persistent() for view in env.meetups.views())
    assert "나간 회원" not in text(cards["event_longest"])


async def test_longest_names_still_fit(env):
    guild = types.SimpleNamespace(get_member=lambda _: types.SimpleNamespace(display_name="*" * 32))
    answers = tuple((n, "yes") for n in range(99))
    event = meetup.Event(3, 2, None, 0, "*" * 60, START, "*" * 100, 99, "*" * 500, answers=answers)
    slots = tuple(int(START) + n * DAY for n in range(8))
    poll = meetup.Poll(3, 2, 0, "*" * 60, slots, votes=tuple((n, s) for s in slots for n in range(99)))
    assert meetup.EventCard(None, event, guild).content_length() <= 4000
    assert meetup.PollCard(None, poll, NOW, guild).content_length() <= 4000
    assert meetup.list_card([event] * 12, lambda _: "x" * 90).content_length() <= 4000


def test_editable_time_reads_back_unchanged():
    now = datetime.fromtimestamp(NOW, meetup.KST)
    for at in (START, kst(2026, 12, 28, 7, 5), kst(2027, 1, 1, 0, 0), kst(2026, 12, 28, 12, 0)):
        assert parse_when(when_text(at), now).timestamp() == at
