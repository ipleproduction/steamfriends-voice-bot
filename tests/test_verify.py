from __future__ import annotations

import types

import discord
import pytest
from aiohttp import web

from bot.config import Config, ConfigError
from bot.main import VoiceBot
from bot.verify import (
    ATTEMPT_WINDOW_SECONDS, MAX_ATTEMPTS, ROLE_IDS_KEY, UNAVAILABLE,
    AttemptLimit, SiteClient, SiteRejected, SiteUnavailable, Verifier, build_verify_group,
)

DISCORD_ID = 123456789012345678


class Role:
    def __init__(self, id, position, managed=False):
        self.id, self.position, self.managed, self.name = id, position, managed, f"role{id}"

    def is_default(self):
        return self.position == 0

    def __ge__(self, other):
        return self.position >= other.position


class Site:
    def __init__(self, result="감자"):
        self.result, self.calls = result, []

    async def redeem(self, code, discord_id, nickname):
        self.calls.append((code, discord_id, nickname))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result if isinstance(self.result, tuple) else (self.result, None)


def http_error(kind=discord.Forbidden, status=403):
    return kind(types.SimpleNamespace(status=status, reason="x"), "x")


class Member:
    def __init__(self, guild, role_error=None, nick_error=None):
        self.id, self.guild, self.granted, self.nick = DISCORD_ID, guild, [], None
        self.role_error, self.nick_error = role_error, nick_error

    async def add_roles(self, *roles, reason):
        if self.role_error:
            raise self.role_error
        self.granted += [role.id for role in roles]

    async def edit(self, *, nick, reason):
        if self.nick_error:
            raise self.nick_error
        self.nick = nick


def make(store, site=None, bot_position=10, manage=True):
    roles = {1: Role(1, 3), 2: Role(2, 4)}
    guild = types.SimpleNamespace(
        id=42, get_role=roles.get,
        me=types.SimpleNamespace(guild_permissions=types.SimpleNamespace(manage_roles=manage), top_role=Role(9, bot_position)),
    )
    store.set_setting(ROLE_IDS_KEY, "1,2")
    return Verifier(types.SimpleNamespace(store=store), site or Site()), guild


async def test_success_grants_both_roles_and_renames(store):
    verifier, guild = make(store)
    member = Member(guild)
    message = await verifier.complete(member, "ABCD-2345", "감자")
    assert member.granted == [1, 2] and member.nick == "감자"
    assert "인증했어요" in message
    assert verifier.site.calls == [("ABCD-2345", DISCORD_ID, "감자")]


@pytest.mark.parametrize("options", [{"bot_position": 4}, {"manage": False}])
async def test_misconfigured_roles_do_not_spend_the_code(store, options):
    verifier, guild = make(store, **options)
    member = Member(guild)
    assert await verifier.complete(member, "ABCD-2345", "감자") == UNAVAILABLE
    assert verifier.site.calls == [] and member.granted == []


async def test_deleted_role_stops_verification(store):
    verifier, guild = make(store)
    store.set_setting(ROLE_IDS_KEY, "1,777")
    assert await verifier.complete(Member(guild), "ABCD-2345", "감자") == UNAVAILABLE
    assert verifier.site.calls == []


async def test_rejected_code_grants_nothing(store):
    verifier, guild = make(store, Site(SiteRejected("코드가 맞지 않아요.")))
    member = Member(guild)
    assert await verifier.complete(member, "ABCD-2345", "감자") == "코드가 맞지 않아요."
    assert member.granted == [] and member.nick is None


async def test_role_failure_asks_for_a_retry_and_nick_failure_still_succeeds(store):
    verifier, guild = make(store)
    assert "같은 코드로" in await verifier.complete(Member(guild, role_error=http_error()), "ABCD-2345", "감자")
    renamed = Member(guild, nick_error=http_error())
    message = await verifier.complete(renamed, "ABCD-2345", "감자")
    assert renamed.granted == [1, 2] and "직접 바꿔" in message


class Previous:
    def __init__(self, error=None):
        self.error, self.removed = error, []

    async def remove_roles(self, *roles, reason):
        if self.error:
            raise self.error
        self.removed += [role.id for role in roles]


async def test_changing_accounts_takes_the_roles_from_the_previous_one(store):
    verifier, guild = make(store, Site(("감자", 777)))
    previous = Previous()
    guild.get_member = {777: previous}.get
    member = Member(guild)
    assert "인증했어요" in await verifier.complete(member, "ABCD-2345", "감자")
    assert previous.removed == [1, 2] and member.granted == [1, 2]

    previous.error = http_error()
    second = Member(guild)
    assert "같은 코드로" in await verifier.complete(second, "ABCD-2345", "감자")
    assert second.granted == []

    async def gone(user_id):
        raise http_error(discord.NotFound, 404)

    guild.get_member, guild.fetch_member = {}.get, gone
    third = Member(guild)
    assert "인증했어요" in await verifier.complete(third, "ABCD-2345", "감자")
    assert third.granted == [1, 2]


def test_attempt_limit_recovers_after_the_window():
    now = [0.0]
    limit = AttemptLimit(lambda: now[0])
    assert all(limit.allow(1) for _ in range(MAX_ATTEMPTS))
    assert not limit.allow(1)
    assert limit.allow(2)
    now[0] = ATTEMPT_WINDOW_SECONDS
    assert limit.allow(1)


async def test_site_client_contract():
    seen = []
    replies = {
        "GOODCODE": (200, {"ok": True, "data": {"nickname": "감자"}}),
        "NEWPHONE": (200, {"ok": True, "data": {"nickname": "감자", "replacedDiscordId": "777"}}),
        "BADCODE2": (404, {"ok": False, "error": {"code": "INVALID_LINK_CODE", "message": "새 코드를 받아 주세요."}}),
        "KEYWRONG": (401, {"ok": False, "error": {"code": "BOT_KEY_REJECTED", "message": "키"}}),
    }

    async def redeem(request):
        body = await request.json()
        seen.append((request.headers["Authorization"], body))
        if body["code"] == "HTMLPAGE":
            return web.Response(text="<html>", status=200)
        status, reply = replies[body["code"]]
        return web.json_response(reply, status=status)

    app = web.Application()
    app.router.add_post("/api/discord/redeem", redeem)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    client = SiteClient(f"http://127.0.0.1:{port}/", "k" * 64)
    try:
        assert await client.redeem("GOODCODE", DISCORD_ID, "감자") == ("감자", None)
        assert await client.redeem("NEWPHONE", DISCORD_ID, "감자") == ("감자", 777)
        assert seen[0] == ("Bearer " + "k" * 64, {"code": "GOODCODE", "discordId": str(DISCORD_ID), "nickname": "감자"})
        with pytest.raises(SiteRejected, match="새 코드"):
            await client.redeem("BADCODE2", 1, "x")
        for code in ("KEYWRONG", "HTMLPAGE"):
            with pytest.raises(SiteUnavailable):
                await client.redeem(code, 1, "x")
    finally:
        await runner.cleanup()
    with pytest.raises(SiteUnavailable):
        await client.redeem("GOODCODE", 1, "x")


ENV = {"DISCORD_TOKEN": "x", "GUILD_ID": "42", "VOICE_STATS_API_KEY": "k" * 40}


def test_config_is_optional_but_not_partial():
    assert Config.from_env(ENV).verification_enabled is False
    full = {**ENV, "SITE_URL": "https://example.com/", "SITE_BOT_KEY": "a" * 64}
    assert Config.from_env(full).verification_enabled is True
    for bad in ({"SITE_URL": "https://example.com"}, {"SITE_BOT_KEY": "a" * 64},
                {"SITE_URL": "http://example.com", "SITE_BOT_KEY": "a" * 64}):
        with pytest.raises(ConfigError):
            Config.from_env({**ENV, **bad})


async def test_commands_are_valid_and_absent_when_disabled(store):
    off = VoiceBot(Config(discord_token="x", guild_id=42, api_key="k" * 40), store)
    assert off.verifier is None
    on = VoiceBot(Config(discord_token="x", guild_id=42, api_key="k" * 40, site_url="https://e.com", site_bot_key="a" * 64), store)
    payload = build_verify_group(on.verifier).to_dict(on.tree)
    assert payload["name"] == "인증" and int(payload["default_member_permissions"]) == 1 << 5
    assert {o["name"] for o in payload["options"]} == {"역할", "버튼"}
    await off.close()
    await on.close()
