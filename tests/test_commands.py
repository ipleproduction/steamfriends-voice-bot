"""The slash command payload is what Discord validates; build it without connecting."""

from __future__ import annotations

import types

from bot.config import Config
from bot.main import VoiceBot, build_group


def make_bot(store) -> VoiceBot:
    cfg = Config(discord_token="x", guild_id=42, api_key="k" * 40)
    return VoiceBot(cfg, store)


async def test_group_payload_is_valid(store):
    bot = make_bot(store)
    group = build_group(bot)
    payload = group.to_dict(bot.tree)
    assert payload["name"] == "음성통계"
    assert int(payload["default_member_permissions"]) == 1 << 5  # MANAGE_GUILD
    names = {opt["name"]: opt for opt in payload["options"]}
    assert set(names) == {"csv", "미리보기", "상태", "발표채널", "제외추가", "제외해제"}
    month = names["csv"]["options"][0]
    assert (month["name"], month["required"]) == ("월", False)
    channel = names["제외추가"]["options"][0]
    assert channel["name"] == "채널"
    assert sorted(channel["channel_types"]) == [2, 13]  # voice, stage
    assert names["발표채널"]["options"][0]["channel_types"] == [0, 5]  # text, announcement
    await bot.close()


async def test_guild_outage_clears_cached_voice_states_at_parse_time(store):
    bot = make_bot(store)
    ours = types.SimpleNamespace(_voice_states={1: "stale", 2: "stale"})
    bot.get_guild = lambda gid: ours if gid == 42 else None
    parser = bot._connection.parsers["GUILD_DELETE"]
    parser({"id": "999", "unavailable": True})  # another guild: untouched
    assert ours._voice_states
    parser({"id": "42"})  # bot removed, not an outage: untouched
    assert ours._voice_states
    parser({"id": "42", "unavailable": True})
    assert ours._voice_states == {}
    await bot.close()
