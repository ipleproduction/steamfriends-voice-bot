from __future__ import annotations

import asyncio
import types
from datetime import datetime, timezone

import discord
import pytest
from discord import app_commands

from bot import activity as mod
from bot import ui
from bot.activity import Activity, Carry, QuietRule, compute_streaks, day_of, day_start, previews, ranked
from bot.service import StatsService
from bot.store import VoiceState
from bot.tracker import Tracker

from .conftest import Clock, kst

START = kst(2026, 12, 1, 10, 0)  # a Tuesday
DAY = 86400
NEWS, STAFF = 500, 501


def forbidden():
    return discord.Forbidden(types.SimpleNamespace(status=403, reason="x"), "x")


class Channel:
    def __init__(self, id):
        self.id, self.mention, self.sent, self.error = id, f"<#{id}>", [], None

    async def send(self, content=None, *, view=None, allowed_mentions=None):
        await asyncio.sleep(0)
        assert content is None and isinstance(view, discord.ui.LayoutView)
        assert allowed_mentions.to_dict() == {"parse": []}
        assert view.content_length() <= 4000 and view.to_components()
        if self.error:
            raise self.error
        self.sent.append(text_of(view))


class Role:
    def __init__(self, id, position=1):
        self.id, self.position, self.managed, self.mention = id, position, False, f"<@&{id}>"

    def is_default(self):
        return False

    def __ge__(self, other):
        return self.position >= other.position


class Member:
    def __init__(self, guild, id, joined=START - 100 * DAY, bot=False):
        self.guild, self.id, self.bot, self.roles = guild, id, bot, []
        self.display_name = f"user{id}"
        self.joined_at = datetime.fromtimestamp(joined, timezone.utc)
        self.display_avatar = types.SimpleNamespace(url="https://cdn.discordapp.com/a.png")
        self.calls, self.error, self.hold = [], None, None
        self.on_discord = set()  # role ids; self.roles is the cache, updated by gateway events
        guild.people[id] = self

    async def add_roles(self, *roles, reason=None, atomic=True):
        self.calls.append("add")
        if self.hold:
            await self.hold.wait()
        if self.error:
            raise self.error
        self.on_discord |= {r.id for r in roles}
        if not self.guild.slow_gateway:
            self.roles += roles

    async def remove_roles(self, *roles, reason=None, atomic=True):
        self.calls.append("remove")
        if self.error:
            raise self.error
        self.on_discord -= {r.id for r in roles}
        self.roles = [r for r in self.roles if r not in roles]


class Guild:
    def __init__(self):
        self.people, self.channels, self.roles = {}, {NEWS: Channel(NEWS), STAFF: Channel(STAFF)}, {7: Role(7)}
        self.unavailable, self.chunked, self.owner_id = False, True, 1
        self.slow_gateway = False
        self.me = types.SimpleNamespace(guild_permissions=discord.Permissions.all(), top_role=Role(1, 10))

    @property
    def members(self):
        return list(self.people.values())

    def get_member(self, id):
        return self.people.get(id)

    def get_channel(self, id):
        return self.channels.get(id)

    def get_role(self, id):
        return self.roles.get(id)


def text_of(view):
    return "\n".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))


def button_ids(view):
    return {i.custom_id for i in view.walk_children() if isinstance(i, discord.ui.Button)}


class Env:
    def __init__(self, store):
        self.store, self.clock = store, Clock(START)
        self.tracker = Tracker(store, self.clock, monotonic=self.clock, max_silence_seconds=10 * DAY)
        self.tracker.begin_observation()
        self.guild, self.tickets = Guild(), {}
        self.a = self.restart()

    def restart(self):
        service = StatsService(self.store, self.tracker, 3600, self.clock)
        tickets = types.SimpleNamespace(all=lambda: self.tickets)
        self.a = Activity(
            types.SimpleNamespace(store=self.store, service=service, tracker=self.tracker, tickets=tickets)
        )
        return self.a

    def member(self, id, **kw):
        return Member(self.guild, id, **kw)

    def at(self, *when):
        self.clock.set(kst(2026, 12, *when))

    async def say(self, id, *when, author=None, **kw):
        at = kst(2026, 12, *when) if when else self.clock()
        fields = {"channel": types.SimpleNamespace(id=10), "webhook_id": None, "type": discord.MessageType.default, "is_system": lambda: False} | kw
        await self.a.on_message(
            types.SimpleNamespace(
                guild=self.guild,
                author=author or self.guild.people[id],
                created_at=datetime.fromtimestamp(at, timezone.utc),
                **fields,
            )
        )

    def voice(self, id, start, seconds, afk=False, excluded=False):
        state = VoiceState(id, 1, False, False, False, False, False, afk, excluded)
        seg = self.store.insert_segment(state, start)
        if seconds is not None:
            self.store.close_segment(seg, start + seconds, "change")

    def current(self, id):
        return self.a.streaks()[id].current

    def quiet(self, warn=3, role=5):
        import json

        self.store.set_setting(mod.QUIET_KEY, json.dumps(vars(QuietRule(warn, role, 7, STAFF))))

    @property
    def news(self):
        return self.guild.channels[NEWS].sent

    @property
    def staff(self):
        return self.guild.channels[STAFF].sent


@pytest.fixture
def env(store):
    return Env(store)


# what counts ------------------------------------------------------------


async def test_one_message_is_an_active_day_and_only_counts_are_stored(env, store):
    env.member(1)
    await env.say(1)
    await env.say(1)
    assert env.current(1) == 1
    row = store.conn.execute("SELECT * FROM activity_messages").fetchall()
    assert row == [(1, day_of(START), 2, START)]


async def test_bots_webhooks_and_system_messages_do_not_count(env):
    member = env.member(1)
    await env.say(2, author=env.member(2, bot=True))
    await env.say(1, webhook_id=5)
    await env.say(1, is_system=lambda: True)
    await env.say(1, type=discord.MessageType.poll_result)
    assert env.a.streaks() == {} and member


async def test_private_inquiries_leave_no_trace(env, store):
    member = env.member(1)
    env.tickets = {70: {"owner": 1, "open": True}}
    await env.say(1, channel=types.SimpleNamespace(id=70))
    await env.say(1, channel=types.SimpleNamespace(id=71, parent_id=70))
    profile = env.a.profile(member)
    assert (profile.streak, profile.messages, profile.last_seen) == (0, 0, None)
    await env.say(1, channel=types.SimpleNamespace(id=72, parent_id=10))
    assert env.a.profile(member).messages == 1


async def test_finished_days_are_read_from_segments_only_once(env, store):
    env.voice(1, kst(2026, 11, 20, 12), 600)  # before counting began: last seen, no streak
    env.voice(1, kst(2026, 12, 2, 12), 600)
    env.voice(2, kst(2026, 12, 3, 23, 50), None)
    env.member(1), env.member(2)
    env.at(4, 0, 10)
    before = env.a.active_days()
    store.conn.execute("DELETE FROM segments WHERE ended_at IS NOT NULL")
    assert env.restart().active_days() == before
    assert before == {1: {day_of(kst(2026, 12, 2))}, 2: {day_of(kst(2026, 12, 3)), day_of(env.clock())}}
    assert env.a.profile(env.guild.people[1]).last_seen == kst(2026, 12, 2, 12, 10)
    assert env.a.profile(env.guild.people[2]).voice_seconds == 1200


async def test_replayed_message_counts_for_the_day_it_was_written(env):
    env.member(1)
    env.at(3, 0, 5)
    await env.say(1, 2, 23, 59)
    assert env.a.active_days() == {1: {day_of(kst(2026, 12, 2))}}


async def test_five_minutes_of_voice_without_afk_and_excluded(env):
    env.at(2, 12)
    env.voice(1, kst(2026, 12, 2, 1), 150)
    env.voice(1, kst(2026, 12, 2, 2), 150)
    env.voice(2, kst(2026, 12, 2, 1), 299)
    env.voice(3, kst(2026, 12, 2, 1), 3600, afk=True)
    env.voice(4, kst(2026, 12, 2, 1), 3600, excluded=True)
    assert env.a.active_days() == {1: {day_of(env.clock())}}


async def test_voice_is_split_at_midnight_and_open_segments_count(env):
    env.voice(1, kst(2026, 12, 2, 23, 50), None)
    env.at(3, 0, 3)
    assert env.a.active_days() == {1: {day_of(kst(2026, 12, 2))}}
    env.at(3, 0, 6)
    assert env.current(1) == 2
    before = env.a.active_days()
    assert env.restart().active_days() == before


async def test_a_day_is_not_final_while_the_bot_cannot_vouch_for_it(env, store):
    env.voice(1, kst(2026, 12, 2, 23, 0), None)
    env.at(2, 23, 2)
    env.tracker.mark_disconnected()
    env.at(3, 1)
    assert env.a.active_days() == {}
    store.close_segment(1, kst(2026, 12, 2, 23, 2), "gap")
    env.tracker.begin_observation()
    env.voice(1, kst(2026, 12, 3, 0, 30), 600)
    assert env.a.active_days() == {1: {day_of(env.clock())}}


# streak rules -----------------------------------------------------------


async def test_today_does_not_break_but_a_missed_day_does(env):
    env.member(1)
    for day in (2, 3):
        env.at(day, 12)
        await env.say(1)
    env.at(4, 23, 59)
    assert env.current(1) == 2
    env.at(5, 0, 1)
    assert env.current(1) == 0 and env.a.streaks()[1].best == 2


@pytest.mark.parametrize("outage, current", [(600, 0), (601, 1)])
async def test_a_day_the_bot_missed_does_not_break_a_streak(env, outage, current):
    env.member(1)
    env.at(2, 12)
    await env.say(1)
    env.at(3, 12)
    env.tracker.mark_disconnected()
    env.clock.advance(outage)
    env.tracker.begin_observation()
    env.at(4, 12)
    assert env.current(1) == current


async def test_an_active_day_counts_even_when_the_bot_missed_most_of_it(env):
    env.member(1)
    env.at(2, 12)
    await env.say(1)
    env.tracker.mark_disconnected()
    env.at(5, 23)
    env.tracker.begin_observation()
    await env.say(1)
    env.at(6, 12)
    assert env.current(1) == 2


async def test_carried_streak_goes_on(env):
    env.member(1)
    env.a.carry_over(1, 45, 60)
    assert env.current(1) == 45
    await env.say(1)
    assert (env.current(1), env.a.streaks()[1].best) == (46, 60)
    assert env.restart().streaks()[1].current == 46
    env.at(3, 1)  # nothing on the 2nd
    assert env.current(1) == 0 and env.a.streaks()[1].best == 60


def test_record_is_news_once_per_run_even_when_somebody_is_close_behind():
    active = {1: set(range(1, 41)), 2: set(range(2, 41))}
    news = [
        day for day in range(1, 41) if any(s.record for s in compute_streaks(active, set(), {}, 1, day).values())
    ]
    assert news == [7]


def test_record_after_a_carried_best():
    carry = {1: Carry(0, 58, 60), 2: Carry(0, 60, 60)}
    active = {1: set(range(1, 9)), 2: set()}
    hits = [day for day in range(1, 9) if compute_streaks(active, set(), carry, 1, day)[1].record]
    assert hits == [3]


def test_equal_values_share_a_rank():
    assert ranked({1: 5, 2: 9, 3: 5, 4: 0, 5: 1}) == [(1, 2, 9), (2, 1, 5), (2, 3, 5), (4, 5, 1)]


# posts ------------------------------------------------------------------


async def test_weekly_ranking_is_posted_once(env, store):
    env.member(1)
    store.set_setting(mod.CHANNEL_KEY, str(NEWS))
    env.at(6, 20, 59)
    await env.say(1)
    await env.a.tick(env.guild)
    assert env.news == []
    env.at(6, 21)
    await asyncio.gather(env.a.tick(env.guild), env.a.tick(env.guild))
    await env.restart().tick(env.guild)
    env.at(7, 1)
    await env.a.tick(env.guild)
    assert len(env.news) == 1 and "user1" in env.news[0]


@pytest.mark.parametrize("when, posts", [((7, 9), 1), ((7, 12), 0), ((8, 9), 0)])
async def test_late_weekly_ranking(env, store, when, posts):
    env.member(1)
    store.set_setting(mod.CHANNEL_KEY, str(NEWS))
    env.at(6, 12)
    await env.say(1)
    env.at(*when)
    await env.say(1)
    await env.a.tick(env.guild)
    assert len(env.news) == posts
    assert all("· 1일" in text for text in env.news)  # Monday is not part of it


async def test_failed_post_is_retried_later_not_every_minute(env, store):
    env.member(1)
    store.set_setting(mod.CHANNEL_KEY, str(NEWS))
    env.at(6, 21)
    await env.say(1)
    env.guild.channels[NEWS].error = forbidden()
    await env.a.tick(env.guild)
    env.guild.channels[NEWS].error = None
    await env.a.tick(env.guild)
    assert env.news == []
    env.at(6, 21, 11)
    await env.a.tick(env.guild)
    assert len(env.news) == 1


async def test_digest_reports_milestones_once_the_next_day(env, store):
    store.set_setting(mod.CHANNEL_KEY, str(NEWS))
    for id, days, best in ((1, 13, 13), (2, 13, 40), (3, 12, 12)):
        env.member(id)
        env.a.carry_over(id, days, best)
        await env.say(id)
    await env.a.tick(env.guild)
    env.at(2, 11, 59)
    await env.a.tick(env.guild)
    assert env.news == []
    env.at(2, 12)
    await env.a.tick(env.guild)
    await env.restart().tick(env.guild)
    assert len(env.news) == 1
    assert "**user1** · 14일 연속" in env.news[0]
    assert "user2" not in env.news[0] and "user3" not in env.news[0]  # no personal best, no milestone
    env.at(3, 12)
    await env.a.tick(env.guild)
    assert len(env.news) == 1


async def test_deleted_channels_are_forgotten(env, store):
    store.set_setting(mod.CHANNEL_KEY, str(NEWS))
    env.quiet()
    env.a.on_channel_delete(NEWS)
    env.a.on_channel_delete(STAFF)
    assert store.get_setting(mod.CHANNEL_KEY) == "" and env.a.quiet_rule().channel_id == 0


# quiet members ----------------------------------------------------------


async def test_quiet_member_is_reported_once_then_gets_and_loses_the_role(env):
    member = env.member(1)
    env.member(2, bot=True)
    env.quiet(warn=3, role=5)
    for day in range(1, 5):
        env.at(day, 13)
        await env.a.tick(env.guild)
    assert env.staff == []  # the 2nd to the 4th are not over yet
    env.at(5, 13)
    await env.a.tick(env.guild)
    await env.restart().tick(env.guild)
    assert len(env.staff) == 1 and "3일째" in env.staff[0]
    env.at(6, 13)
    await env.a.tick(env.guild)
    assert len(env.staff) == 1 and member.roles == []
    env.at(7, 13)
    await env.a.tick(env.guild)
    assert len(env.staff) == 2 and member.roles == [env.guild.roles[7]]
    env.at(8, 13)
    await env.a.tick(env.guild)
    assert len(env.staff) == 2
    await env.say(1)
    assert member.roles == [] and env.a._quiet_rows() == []


async def test_voice_takes_the_role_away_too(env):
    member = env.member(1)
    env.quiet(1, 1)
    env.at(3, 13)
    await env.a.tick(env.guild)
    assert member.roles
    env.voice(1, env.clock(), None)
    env.clock.advance(200)
    await env.a.tick(env.guild)
    assert member.roles
    env.clock.advance(120)
    await env.a.tick(env.guild)
    assert member.roles == []


async def test_days_the_bot_missed_and_days_before_joining_are_not_inactivity(env):
    env.member(1)
    env.member(2, joined=kst(2026, 12, 20, 9))
    env.quiet(3, 5)
    env.at(2, 9)
    env.tracker.mark_disconnected()
    env.at(20, 9)
    env.tracker.begin_observation()
    env.at(23, 13)
    await env.a.tick(env.guild)
    assert env.staff == []
    env.at(24, 13)
    await env.a.tick(env.guild)
    assert "user1" in env.staff[0] and "user2" in env.staff[0]


async def test_role_that_cannot_be_given_is_reported_once_and_tried_daily(env):
    member = env.member(1)
    env.quiet(1, 1)
    env.guild.roles[7].position = 99
    for day in (3, 4):
        env.at(day, 13)
        await env.a.tick(env.guild)
        await env.a.tick(env.guild)
    assert len(env.staff) == 1 and "봇 역할을" in env.staff[0] and member.calls == []
    env.guild.roles[7].position = 1
    member.error = forbidden()
    env.at(5, 13)
    await env.a.tick(env.guild)
    await env.a.tick(env.guild)
    assert member.calls == ["add"] and len(env.staff) == 1
    member.error = None
    env.at(6, 13)
    await env.a.tick(env.guild)
    assert member.roles and len(env.staff) == 2


async def test_role_that_cannot_be_removed_is_tried_daily(env):
    member = env.member(1)
    env.quiet(1, 1)
    env.at(3, 13)
    await env.a.tick(env.guild)
    member.error = forbidden()
    for _ in range(3):
        await env.say(1)
        await env.a.tick(env.guild)
    assert member.calls == ["add", "remove"]
    env.at(4, 13)
    await env.a.tick(env.guild)
    assert member.calls.count("remove") == 2 and "빼지 못했어요" in env.staff[-1]
    member.error = None
    env.at(5, 13)
    await env.say(1)
    await env.a.tick(env.guild)
    assert member.roles == [] and env.a._quiet_rows() == []


async def test_message_while_the_role_is_being_given(env):
    member = env.member(1)
    env.quiet(1, 1)
    env.at(3, 13)
    member.hold = asyncio.Event()
    run = asyncio.create_task(env.a.tick(env.guild))
    for _ in range(20):
        await asyncio.sleep(0)
    assert member.calls == ["add"]
    said = asyncio.create_task(env.say(1))
    await asyncio.sleep(0)
    member.hold.set()
    await asyncio.gather(run, said)
    assert member.calls == ["add", "remove"] and member.roles == []


async def test_role_is_taken_back_before_the_gateway_reports_it(env):
    member = env.member(1)
    env.quiet(1, 1)
    env.guild.slow_gateway = True
    env.at(3, 13)
    await env.a.tick(env.guild)
    assert member.on_discord == {7} and member.roles == []
    await env.say(1)
    assert member.on_discord == set() and env.a._quiet_rows() == []


async def test_failed_removal_is_retried_after_the_rule_was_switched_off(env, store):
    member = env.member(1)
    env.quiet(1, 1)
    env.at(3, 13)
    await env.a.tick(env.guild)
    member.error = forbidden()
    await env.say(1)
    store.set_setting(mod.QUIET_KEY, "")
    member.error = None
    env.at(4, 11)
    await env.a.tick(env.guild)
    assert member.on_discord == {7}
    env.at(4, 12)
    await env.a.tick(env.guild)
    assert member.on_discord == set() and env.a._quiet_rows() == []


async def test_reported_members_cost_nothing_until_there_is_news(env, monkeypatch):
    env.member(1)
    env.quiet(1, 9)
    env.at(3, 13)
    await env.a.tick(env.guild)
    env.at(4, 13)
    monkeypatch.setattr(env.a, "last_seen", lambda *args: pytest.fail("looked up again"))
    await env.a.tick(env.guild)
    assert len(env.staff) == 1


async def test_message_before_the_authors_turn_in_the_daily_run(env):
    first, second = env.member(1), env.member(2)
    env.quiet(1, 1)
    env.at(3, 13)
    first.hold = asyncio.Event()
    run = asyncio.create_task(env.a.tick(env.guild))
    for _ in range(20):
        await asyncio.sleep(0)
    assert first.calls == ["add"]
    await asyncio.wait({said := asyncio.create_task(env.say(2))}, timeout=0.01)
    first.hold.set()
    await asyncio.gather(run, said)
    assert second.calls == [] and "user2" not in env.staff[0]


async def test_hand_over_from_the_old_bot(env, store):
    """Rows entered by hand on the first day: role holders, and streaks as of the day before."""
    store.set_setting(mod.CHANNEL_KEY, str(NEWS))
    env.quiet(1, 2)
    first = env.a.first_day
    held = [env.member(id) for id in (1, 2)]
    for member in held:
        member.roles, member.on_discord = [env.guild.roles[7]], {7}
        store.conn.execute(
            "INSERT INTO activity_quiet (user_id, since, warned_told, role_id, role_told)"
            " VALUES (?, ?, ?, 7, ?)",
            (member.id, first, first, first),
        )
    for id, days, best in ((3, 90, 90), (4, 90, 90), (5, 20, 20), (6, 13, 13), (7, 29, 60), (8, 40, 40)):
        env.member(id)
        store.conn.execute("INSERT INTO activity_carry VALUES (?, ?, ?, ?)", (id, first - 1, days, best))
        if id != 8:
            await env.say(id)
    for hour in (0, 12, 13):
        env.at(2, hour)
        await env.a.tick(env.guild)
    assert len(env.news) == 1 and env.news[0].count("일 연속") == 1  # only a real milestone
    assert "**user6** · 14일 연속" in env.news[0] and "최고 기록" not in env.news[0]
    assert env.current(8) == 40  # the first day breaks nothing
    assert [m.calls for m in held] == [[], []] and env.staff == []
    await env.say(1)
    assert held[0].on_discord == set() and held[1].on_discord == {7}


async def test_failed_staff_card_is_sent_again_with_everything(env):
    env.member(1)
    env.quiet(1, 1)
    env.at(3, 13)
    env.guild.channels[STAFF].error = forbidden()
    await env.a.tick(env.guild)
    env.guild.channels[STAFF].error = None
    env.at(3, 13, 11)
    await env.a.tick(env.guild)
    assert len(env.staff) == 1 and "역할을 줬어요" in env.staff[0]


async def test_nothing_happens_during_an_outage_and_leavers_are_forgotten(env):
    env.member(1)
    env.quiet(1, 9)
    env.at(3, 13)
    await env.a.tick(env.guild)
    left = env.guild.people.pop(1)
    env.guild.unavailable = True
    await env.a.tick(env.guild)
    env.guild.unavailable, env.guild.chunked = False, False
    await env.a.tick(env.guild)
    assert len(env.a._quiet_rows()) == 1 and left
    env.guild.chunked = True
    await env.a.tick(env.guild)
    assert env.a._quiet_rows() == []


# cards, buttons, commands -----------------------------------------------


class Interaction:
    """Answers as strictly as discord.py: one response, and components carry no content."""

    def __init__(self, guild, user):
        self.guild, self.user, self.sent, self.edits, self.private = guild, user, [], [], []
        self.done = self.hidden = False
        self.response = types.SimpleNamespace(
            send_message=self._answer, defer=self._defer, is_done=lambda: self.done
        )
        self.followup = types.SimpleNamespace(send=self._send)

    async def _defer(self, *, ephemeral=False, thinking=False):
        assert not self.done
        self.done, self.hidden = True, ephemeral

    async def _answer(self, content=None, **options):
        assert not self.done
        self.done = True
        self._keep(content, **options)

    async def _send(self, content=None, **options):
        assert self.done and options.get("ephemeral", False) == self.hidden
        self._keep(content, **options)

    def _keep(self, content, *, view=None, ephemeral=False, allowed_mentions=None):
        assert allowed_mentions is ui.NO_MENTIONS and not (content and view)
        (self.private if ephemeral else self.sent).append(content or view)

    async def edit_original_response(self, *, view, allowed_mentions):
        assert self.done
        self.edits.append(view)


async def press(view, custom_id, interaction):
    item = next(i for i in view.walk_children() if getattr(i, "custom_id", None) == custom_id)
    await item.callback(interaction)


async def test_profile_shows_streak_voice_messages_and_gauge(env):
    env.member(1)
    env.member(2)
    env.a.carry_over(1, 5, 9)
    for day in (1, 2, 4):
        env.at(day, 12)
        await env.say(1)
    env.voice(1, kst(2026, 12, 4, 10), 3600)
    env.voice(2, kst(2026, 12, 4, 10), 3630)
    p = env.a.profile(env.guild.people[1])
    assert (p.streak, p.best, p.messages) == (1, 9, 3)
    assert (p.voice_seconds, p.voice_rank) == (3600, 1)  # both show one hour
    assert p.marks == "➖" * 5 + "🟩" * 7 + "⬜🟩"
    assert p.last_seen == env.clock()


async def test_share_is_offered_only_for_the_own_card_and_not_repeated(env):
    me, other = env.member(1), env.member(2)
    seen = Interaction(env.guild, me)
    await env.a.show(seen, other)
    assert "activity:share" not in button_ids(seen.private[0])
    seen = Interaction(env.guild, me)
    await env.a.show(seen, me)
    assert "activity:share" in button_ids(seen.private[0])
    registered = env.restart().views()[0]
    first, second = Interaction(env.guild, me), Interaction(env.guild, me)
    await press(registered, "activity:share", first)
    assert "user1" in text_of(first.sent[0]) and button_ids(first.sent[0]) == set()
    with pytest.raises(ui.Refusal):
        await press(registered, "activity:share", second)
    with pytest.raises(ui.Refusal):
        await env.a.show(second, env.member(3, bot=True))


async def test_tabs_work_from_the_registered_card(env):
    member = env.member(1)
    await env.say(1)
    env.voice(1, START, 3600)
    env.clock.advance(3600)
    ranks = env.a.views()[1]
    for tab, value in (("streak", "1일"), ("voice", "1시간 0분"), ("chat", "1개")):
        pressed = Interaction(env.guild, member)
        await press(ranks, f"activity:tab:{tab}", pressed)
        assert f"🥇 **user1** · {value}" in text_of(pressed.edits[0])
    pressed = Interaction(env.guild, member)
    await press(env.a.views()[2], "activity:me", pressed)
    assert "user1" in text_of(pressed.private[0])


async def test_board_leaves_out_leavers_and_mentions_a_cut_tie(env):
    for id in range(1, 13):
        env.member(id)
        await env.say(id)
    del env.guild.people[1]
    board = env.a.board(env.guild, "streak")
    assert len(board.rows) == 10 and board.tied == 1 and {row[0] for row in board.rows} == {1}


def command(env, name):
    group = next(c for c in env.a.commands() if c.name == "활동설정")
    return group.get_command(name).callback


async def test_quiet_command_checks_and_switches_off(env):
    env.member(1)
    channel = types.SimpleNamespace(
        id=STAFF,
        mention="<#501>",
        guild=env.guild,
        permissions_for=lambda me: discord.Permissions.all(),
    )
    role = env.guild.roles[7]
    run = command(env, "미활동")
    for args in ((5, 3, role, channel), (3, None, role, channel)):
        with pytest.raises(ui.Refusal):
            await run(Interaction(env.guild, None), *args)
    boss = types.SimpleNamespace(id=1, guild_permissions=discord.Permissions.all())
    helper = types.SimpleNamespace(id=2, guild_permissions=discord.Permissions(manage_guild=True))
    with pytest.raises(ui.Refusal):  # may not hand out roles, so not through the bot either
        await run(Interaction(env.guild, helper), 3, 5, role, channel)
    role.position = 99
    with pytest.raises(ui.Refusal):
        await run(Interaction(env.guild, boss), 3, 5, role, channel)
    assert env.a.quiet_rule() is None
    role.position = 1
    await run(Interaction(env.guild, boss), 3, 5, role, channel)
    assert env.a.quiet_rule() == QuietRule(3, 5, 7, STAFF)
    channel.permissions_for = lambda me: discord.Permissions.none()
    with pytest.raises(ui.Refusal):
        await run(Interaction(env.guild, boss), 4, 5, role, channel)
    await run(Interaction(env.guild, None))
    assert env.a.quiet_rule() is None


async def test_carry_command(env):
    member = env.member(1)
    pressed = Interaction(env.guild, None)
    await command(env, "연속기록")(pressed, member, 45, 60)
    assert "지금 45일" in pressed.private[0]
    with pytest.raises(ui.Refusal):
        await command(env, "연속기록")(Interaction(env.guild, None), member, 45, 44)


async def test_commands_can_be_registered(env):
    client = discord.Client(intents=discord.Intents.none())
    tree = app_commands.CommandTree(client)
    for c in env.a.commands():
        tree.add_command(c)
        assert c.to_dict(tree)
        assert c.on_error is not None
    assert {c.name for c in tree.get_commands()} == {"내활동", "활동순위", "활동설정"}


async def test_registered_views_and_previews_are_valid(env):
    assert all(view.is_persistent() for view in env.a.views())
    client = discord.Client(intents=discord.Intents.none())
    for view in env.a.views():
        client.add_view(view)
    for name, card in previews().items():
        assert card.to_components(), name
        assert card.is_persistent(), name
        assert card.content_length() <= 4000, (name, card.content_length())
        assert card.total_children_count <= 40, name
    assert day_start(day_of(START)) == kst(2026, 12, 1)
