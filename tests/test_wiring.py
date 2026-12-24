"""The whole bot put together, without connecting."""

from __future__ import annotations

import pytest

from bot.config import Config
from bot.main import VoiceBot

pytestmark = pytest.mark.asyncio


async def test_commands_and_buttons_do_not_collide(store, monkeypatch):
    for key, value in {"DISCORD_TOKEN": "x", "GUILD_ID": "1", "VOICE_STATS_API_KEY": "k" * 40}.items():
        monkeypatch.setenv(key, value)
    bot = VoiceBot(Config.from_env(), store)
    names = [c.name for f in bot.features for c in f.commands()]
    assert len(names) == len(set(names))
    seen: dict[str, object] = {}
    for feature in bot.features:
        for view in feature.views():
            assert view.is_persistent(), view
            for item in view.walk_children():
                custom_id = getattr(item, "custom_id", None)
                if custom_id:
                    assert seen.setdefault(custom_id, feature) is feature, custom_id
            bot.add_view(view)
    await bot.steam.close()
