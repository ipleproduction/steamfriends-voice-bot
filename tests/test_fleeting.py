from __future__ import annotations

import datetime
import types

import discord

from bot import fleeting as module
from bot.fleeting import CHANNEL_KEY, Fleeting


class Channel:
    id = 5

    def __init__(self):
        self.messages, self.erased = [], []

    async def delete_messages(self, messages, *, reason):
        assert len(messages) >= 2
        self.erased += [m.id for m in messages[:-1]]

    async def history(self, *, limit):
        for message in self.messages:
            yield message


def message(channel, id=1, age=0, **kw):
    at = discord.utils.utcnow() - datetime.timedelta(seconds=age)
    base = dict(id=id, channel=channel, created_at=at, pinned=False, is_system=lambda: False)
    return types.SimpleNamespace(**base | kw)


async def test_messages_pass_but_older_ones_and_pins_stay(store, monkeypatch):
    monkeypatch.setattr(module, "SECONDS", 0.01)
    channel = Channel()
    passing = Fleeting(types.SimpleNamespace(store=store))
    await passing.on_message(message(channel))
    assert not channel.erased
    store.set_setting(CHANNEL_KEY, f"5:{discord.utils.utcnow().timestamp() - 60}")
    await passing.on_message(message(channel))
    await passing.on_message(message(types.SimpleNamespace(id=6), 2))
    assert channel.erased == [1]
    channel.messages = [message(channel, 3, 30), message(channel, 4, 90), message(channel, 5, 30, pinned=True)]
    await passing.tick(types.SimpleNamespace(get_channel=lambda id: channel))
    assert channel.erased == [1, 3]
