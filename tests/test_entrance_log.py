from __future__ import annotations

import asyncio
import types

import discord
import pytest

from bot import entrance as e
from bot.entrance import Entrance, role_problem
from bot.guestroom import GuestRooms
from bot.serverlog import LOG_CHANNEL_KEY, ServerLog, audit_text

from .test_guestroom import Guild, Member, http_error

NS = types.SimpleNamespace
UNVERIFIED, USER = discord.Object(10), discord.Object(11)


class Person(Member):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.roles, self.role_error = [], None

    async def add_roles(self, role, reason):
        if self.role_error:
            raise self.role_error
        self.roles.append(role)

    async def remove_roles(self, role, reason):
        self.roles.remove(role)


@pytest.fixture
def env(store):
    guild = Guild()
    guild.get_role = {10: UNVERIFIED, 11: USER}.get
    bot = NS(store=store)
    bot.guest_rooms = GuestRooms(bot)
    store.set_setting(e.JOIN_ROLE_KEY, "10")
    store.set_setting(e.RULES_MESSAGE_KEY, "77")
    store.set_setting(e.RULES_EMOJI_KEY, "👌")
    store.set_setting(e.RULES_ROLE_KEY, "11")
    return Entrance(bot), guild


def react(user_id, message_id=77, emoji="👌"):
    return NS(user_id=user_id, message_id=message_id, emoji=discord.PartialEmoji.from_str(emoji))


async def test_newcomer_gets_the_join_role_but_bots_do_not(env):
    entrance, guild = env
    member, bot = Person(guild, 1), Person(guild, 2, bot=True)
    await entrance.on_join(member)
    await entrance.on_join(bot)
    assert member.roles == [UNVERIFIED] and bot.roles == []


async def test_guest_room_visitor_gets_no_role(env):
    entrance, guild = env
    room = guild.add(300)
    room.uses = 0

    async def invites():
        return [NS(uses=room.uses)]

    room.invites = invites
    entrance.bot.guest_rooms._remember(300, 1)
    regular, visitor, later = Person(guild, 1), Person(guild, 2), Person(guild, 3)
    await entrance.on_join(regular)
    room.uses = 1
    await entrance.on_join(visitor)
    await entrance.on_join(later)
    assert regular.roles and later.roles and visitor.roles == []


async def test_unreadable_invites_still_give_the_role(env):
    entrance, guild = env
    room, member = guild.add(300), Person(guild, 1)

    async def invites():
        raise http_error()

    room.invites = invites
    entrance.bot.guest_rooms._remember(300, 9)
    await entrance.on_join(member)
    assert member.roles == [UNVERIFIED]


async def test_rules_reaction_adds_and_removes_the_role(env):
    entrance, guild = env
    member = Person(guild, 1)
    member.roles = ["everyone", "other"]
    await entrance.on_reaction(guild, react(1, message_id=78), add=True)
    await entrance.on_reaction(guild, react(1, emoji="👍"), add=True)
    assert member.roles == ["everyone", "other"]
    await entrance.on_reaction(guild, react(1), add=True)
    assert member.roles == ["everyone", "other", USER]
    await entrance.on_reaction(guild, react(1), add=False)
    assert member.roles == ["everyone", "other"]


async def test_visitor_who_accepts_the_rules_becomes_a_newcomer(env):
    entrance, guild = env
    visitor = Person(guild, 1)
    visitor.roles = ["everyone"]
    await entrance.on_reaction(guild, react(1), add=True)
    assert visitor.roles == ["everyone", UNVERIFIED, USER]


async def test_custom_emoji_matches_by_id(env, store):
    entrance, guild = env
    store.set_setting(e.RULES_EMOJI_KEY, "rules:123456789012345678")
    member = Person(guild, 1)
    await entrance.on_reaction(guild, react(1, emoji="<:renamed:123456789012345678>"), add=True)
    assert USER in member.roles


async def test_quick_undo_wins_over_a_slow_grant(env):
    entrance, guild = env
    member = Person(guild, 1)
    member.roles = ["everyone", "other"]
    grant = member.add_roles

    async def slow(role, reason):
        await asyncio.sleep(0.02)
        await grant(role, reason)

    member.add_roles = slow
    await asyncio.gather(
        entrance.on_reaction(guild, react(1), add=True), entrance.on_reaction(guild, react(1), add=False)
    )
    assert USER not in member.roles


async def test_leaving_takes_back_the_rules_reaction(env, store):
    entrance, guild = env
    removed = []

    async def remove_reaction(emoji, user):
        removed.append((emoji, user.id))
        if user.id == 2:
            raise discord.NotFound(NS(status=404, reason="x"), "x")

    guild.add(50).get_partial_message = {77: NS(remove_reaction=remove_reaction)}.get
    await entrance.on_leave(guild, Person(guild, 1))
    assert removed == []  # rules not set up
    store.set_setting(e.RULES_CHANNEL_KEY, "50")
    for person in (Person(guild, 1), Person(guild, 2), Person(guild, 3, bot=True)):
        await entrance.on_leave(guild, person)
    assert removed == [("👌", 1), ("👌", 2)]


async def test_role_failure_is_not_fatal(env):
    entrance, guild = env
    member = Person(guild, 1)
    member.role_error = http_error()
    await entrance.on_join(member)


def test_roles_the_bot_cannot_give():
    class Role:
        def __init__(self, position, managed=False):
            self.position, self.managed = position, managed

        def is_default(self):
            return False

        def __ge__(self, other):
            return self.position >= other.position

    guild = NS(owner_id=1, me=NS(guild_permissions=discord.Permissions(manage_roles=True), top_role=Role(5)))
    owner = NS(id=1)
    assert role_problem(guild, Role(4), owner) is None
    assert "위로" in role_problem(guild, Role(5), owner)
    assert role_problem(guild, Role(1, managed=True), owner)
    helper = NS(id=2, guild_permissions=discord.Permissions(manage_roles=True), top_role=Role(3))
    assert role_problem(guild, Role(2), helper) is None
    assert "본인이" in role_problem(guild, Role(3), helper)
    helper.guild_permissions = discord.Permissions(manage_guild=True)
    assert "본인이" in role_problem(guild, Role(2), helper)


# server log -----------------------------------------------------------------


class Sink:
    def __init__(self):
        self.batches, self.error = [], None

    async def send(self, embeds, silent):
        if self.error:
            raise self.error
        assert sum(map(len, embeds)) <= 6000 and len(embeds) <= 10
        self.batches.append([x.description for x in embeds])


@pytest.fixture
def logger(store):
    sink = Sink()
    server_log = ServerLog(
        NS(store=store, get_channel={9: sink}.get, tickets=NS(all=lambda: {5: {}}), unnamed=lambda channel: channel.id == 77)
    )
    store.set_setting(LOG_CHANNEL_KEY, "9")
    return server_log, sink


def message(text, bot=False, channel_id=2):
    return NS(
        author=NS(bot=bot, mention="<@1>"), channel=NS(mention="<#2>", id=channel_id), content=text,
        attachments=[], jump_url="https://x",
    )


async def test_entries_are_sent_in_batches_of_ten(logger):
    server_log, sink = logger
    for i in range(12):
        server_log.add(str(i), 0)
    await server_log.flush()
    await server_log.flush()
    await server_log.flush()
    assert [len(b) for b in sink.batches] == [10, 2]


async def test_nothing_is_kept_while_the_log_is_off(logger, store):
    server_log, _ = logger
    store.set_setting(LOG_CHANNEL_KEY, "")
    server_log.add("x", 0)
    assert not server_log._queue


async def test_messages(logger):
    server_log, sink = logger
    server_log.on_delete(message("지울 글"))
    server_log.on_delete(message("bot", bot=True))
    server_log.on_delete(message("문의", channel_id=5))
    server_log.on_edit(message("문의", channel_id=5), message("수정", channel_id=5))
    server_log.on_edit(message("가"), message("나"))
    server_log.on_edit(message("같음"), message("같음"))
    await server_log.flush()
    assert len(sink.batches[0]) == 2
    assert "지울 글" in sink.batches[0][0] and "가" in sink.batches[0][1]


async def test_ten_longest_entries_fit_one_discord_message(logger):
    server_log, sink = logger
    for _ in range(10):
        server_log.on_edit(message("가\n" * 2000), message("나\n" * 2000))
    while server_log._queue:
        await server_log.flush()
    assert sum(map(len, sink.batches)) == 10


async def test_lines_wait_out_an_outage_but_not_a_refusal(logger):
    server_log, sink = logger
    server_log.add("x", 0)
    sink.error = discord.HTTPException(NS(status=503, reason="x"), "x")
    await server_log.flush()
    assert len(server_log._queue) == 1
    sink.error = None
    await server_log.flush()
    assert sink.batches == [["x"]] and not server_log._queue
    server_log.add("y", 0)
    sink.error = discord.Forbidden(NS(status=403, reason="x"), "x")
    await server_log.flush()
    assert not server_log._queue


async def test_threads_in_an_inquiry_stay_private(logger):
    server_log, _ = logger
    note = message("신분증", channel_id=77)
    note.channel.parent_id = 5
    server_log.on_delete(note)
    assert not server_log._queue


async def test_voice_moves(logger):
    server_log, sink = logger
    a, b = NS(name="A"), NS(name="B")
    who = NS(mention="<@1>")
    for before, after in ((None, a), (a, a), (a, b), (b, None)):
        server_log.on_voice(who, NS(channel=before), NS(channel=after))
    await server_log.flush()
    assert [t.split("**")[1] for t in sink.batches[0]] == ["통화 입장", "통화 이동", "통화 퇴장"]


def entry(action, bot=False, before=None, after=None, target=None, reason=None):
    return NS(
        action=action, user=NS(bot=bot, mention="<@9>"), reason=reason,
        target=target or NS(mention="<@1>", name="x"),
        changes=NS(before=NS(**(before or {})), after=NS(**(after or {}))),
    )


def test_audit_lines():
    A = discord.AuditLogAction
    kick = audit_text(entry(A.kick, reason="광고"))
    assert "추방" in kick and "<@9>" in kick and "광고" in kick
    roles = audit_text(entry(A.member_role_update, after={"roles": [discord.Object(5)]}, before={"roles": []}))
    assert "+ <@&5>" in roles
    assert "<@77>" in audit_text(entry(A.kick, target=discord.Object(77)))
    until = discord.utils.utcnow()
    muted = audit_text(entry(A.member_update, before={"timed_out_until": None}, after={"timed_out_until": until}))
    assert muted.startswith("**타임아웃**") and str(int(until.timestamp())) in muted
    freed = audit_text(entry(A.member_update, before={"timed_out_until": until}, after={"timed_out_until": None}))
    assert freed.startswith("**타임아웃 해제**")
    assert "가 → 나" in audit_text(entry(A.channel_update, before={"name": "가"}, after={"name": "나"}))
    assert audit_text(entry(A.channel_create, bot=True)) is None
    assert audit_text(entry(A.message_pin)) is None
    gone = audit_text(entry(A.channel_delete, before={"name": "옛방"}, target=discord.Object(1)))
    assert "옛방" in gone
