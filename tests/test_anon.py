from __future__ import annotations

import asyncio
import logging
import types

import discord
import pytest

from bot import anon as module
from bot import ui
from bot.anon import ADJECTIVES, ANIMALS, CHANNEL_KEY, Anon, PanelCard, PostCard, PostForm, previews, quote_of, safe_text

from .conftest import kst
from .test_tts import Press, Response, http_error

USER = 123456789012345678


class Channel:
    def __init__(self, id):
        self.id, self.mention, self.sent, self.error, self.delay = id, f"<#{id}>", [], None, 0
        self.permissions = discord.Permissions.all()
        self.guild = types.SimpleNamespace(me="me")

    def permissions_for(self, member):
        return self.permissions

    async def send(self, *, view, allowed_mentions):
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        assert allowed_mentions.to_dict() == {"parse": []}
        self.sent.append(view)


class FormResponse(Response):
    async def send_modal(self, modal, /):
        self._answer()
        assert modal.to_dict()
        self.press.forms.append(modal)


class AnonPress(Press):
    def __init__(self, channel, user_id=USER, message=None):
        super().__init__(types.SimpleNamespace(id=user_id))
        self.channel, self.channel_id, self.message, self.forms = channel, channel.id, message, []
        self.response = FormResponse(self)


@pytest.fixture
def env(store):
    channels = {5: Channel(5), 6: Channel(6)}
    anon = Anon(types.SimpleNamespace(store=store, get_channel=channels.get))
    store.set_setting(CHANNEL_KEY, "5")
    return anon, channels[5], channels[6]


def posted(card) -> types.SimpleNamespace:
    """The card as Discord sends it back with a button press."""
    from discord.components import _component_factory

    return types.SimpleNamespace(components=[_component_factory(c) for c in card.to_components()])


async def test_posting(env):
    anon, channel, _ = env
    press = AnonPress(channel)
    await anon.submit(press, "안녕 @everyone\n\n\n\n**굵게**", "")
    texts = str(channel.sent[0].to_components())
    assert "@everyone" not in texts and "**굵게**" not in texts
    assert anon.nickname(USER) in texts and anon.nickname(USER) in press.said[0]
    assert "anon:reply" in texts and "anon:write" in texts


async def test_the_writer_is_stored_and_logged_nowhere(env, store, caplog):
    anon, channel, _ = env
    caplog.set_level(logging.DEBUG)
    await anon.submit(AnonPress(channel), "비밀 이야기", "")
    channel.error = http_error()
    with pytest.raises(ui.Refusal) as refusal:
        await anon.submit(AnonPress(channel, 987654321098765432), "실패", "")
    assert refusal.value.__suppress_context__
    dump = "\n".join(store.conn.iterdump())
    for secret in (str(USER), "987654321098765432", "비밀 이야기", anon.nickname(USER)):
        assert secret not in dump and secret not in caplog.text
    assert str(USER) not in str(channel.sent[0].to_components())


async def test_waiting_time(env, monkeypatch):
    anon, channel, _ = env
    monkeypatch.setattr(module, "WAIT_SECONDS", 0.05)
    results = await asyncio.gather(
        *(anon.submit(AnonPress(channel), "글", "") for _ in range(2)), return_exceptions=True
    )
    assert len(channel.sent) == 1 and isinstance(results[1], ui.Refusal)
    with pytest.raises(ui.Refusal):
        await anon.open_form(AnonPress(channel))
    await anon.submit(AnonPress(channel, USER + 1), "다른 사람", "")
    await asyncio.sleep(0.08)
    assert anon._waiting == {}
    await anon.submit(AnonPress(channel), "다시", "")
    assert len(channel.sent) == 3


async def test_failed_post_may_be_repeated_at_once(env):
    anon, channel, _ = env
    channel.error = http_error()
    with pytest.raises(ui.Refusal):
        await anon.submit(AnonPress(channel), "글", "")
    channel.error = None
    await anon.submit(AnonPress(channel), "글", "")
    assert len(channel.sent) == 1


async def test_slow_post_still_arrives_once(env, monkeypatch):
    anon, channel, _ = env
    monkeypatch.setattr(module, "REQUEST_SECONDS", 0.01)
    channel.delay = 0.04
    press = AnonPress(channel)
    await anon.submit(press, "글", "")
    assert "조금 뒤" in press.said[0]
    await asyncio.sleep(0.06)
    assert len(channel.sent) == 1


async def test_blank_text_is_refused(env):
    anon, channel, _ = env
    for text in ("", " \n ", "\u200b\u200b"):
        with pytest.raises(ui.Refusal):
            await anon.submit(AnonPress(channel), text, "")
    assert not channel.sent and not anon._waiting


async def test_reply_quotes_the_first_line(env):
    anon, channel, _ = env
    message = posted(PostCard(anon, "🦊 졸린 여우", "*첫* 줄_이야\n둘째 줄", "🐻 배고픈 곰: 앞 글"))
    press = AnonPress(channel, message=message)
    await anon.open_reply(press)
    form = press.forms[0]
    assert form.quote == "🦊 졸린 여우: " + ui.plain("*첫* 줄_이야")
    await anon.submit(AnonPress(channel), "답이에요", form.quote)
    assert f"> {form.quote}" in str(channel.sent[0].to_components()).replace("\\\\", "\\")
    long = quote_of(posted(PostCard(anon, "🦊 졸린 여우", "_" * 1000)))
    assert long == "🦊 졸린 여우: " + ui.plain("_" * 1000, module.QUOTE_LENGTH)
    assert quote_of(types.SimpleNamespace(components=[])) == ""


async def test_old_cards_in_other_channels(env, store):
    anon, _, old = env
    for action in (anon.open_form, anon.open_reply):
        with pytest.raises(ui.Refusal, match="<#5>"):
            await action(AnonPress(old))
    with pytest.raises(ui.Refusal):
        await anon.submit(AnonPress(old), "글", "")
    store.set_setting(CHANNEL_KEY, "404")
    with pytest.raises(ui.Refusal, match="받지 않아요"):
        await anon.open_form(AnonPress(old))


def test_nicknames(env, store, monkeypatch):
    anon, _, _ = env
    now = [kst(2026, 12, 24, 0, 5)]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    first = [anon.nickname(i) for i in range(200)]
    now[0] = kst(2026, 12, 24, 23, 59)
    assert [anon.nickname(i) for i in range(200)] == first and len(set(first)) > 150
    now[0] = kst(2026, 12, 25, 0, 1)
    assert [anon.nickname(i) for i in range(200)] != first
    assert len(set(ADJECTIVES)) == len(ADJECTIVES) == len(ANIMALS) == 40
    assert len(Anon(types.SimpleNamespace(store=store))._key) == 0


async def test_key_is_dropped_after_midnight_without_a_new_post(env, monkeypatch):
    anon, _, _ = env
    now = [kst(2026, 12, 24, 23, 59)]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    anon.nickname(USER)
    key = anon._key
    await anon.tick(None)
    assert anon._key == key
    now[0] = kst(2026, 12, 25, 0, 1)
    await anon.tick(None)
    assert anon._key != key


async def test_install(env, store):
    anon, _, other = env
    await anon.install(AnonPress(other), other)
    assert store.get_setting(CHANNEL_KEY) == "6" and isinstance(other.sent[0], PanelCard)
    other.permissions = discord.Permissions(view_channel=True)
    with pytest.raises(ui.Refusal):
        await anon.install(AnonPress(other), other)


async def test_form_says_the_truth(env):
    form = PostForm(env[0])
    text = str(form.to_dict())
    assert "관리자를 포함해 누구도" in text and "지울 수는 있어요" in text
    assert form.text.max_length == 1000 and len(form.title) <= 45


async def test_cards_and_commands(env):
    anon, *_ = env
    for card in previews().values():
        assert card.to_components() and card.content_length() <= 4000
    assert all(v.is_persistent() for v in anon.views())
    # Escaping can double the length.
    worst = PostCard(anon, "🦔 반짝이는 고슴도치", "@here*" * 166, "🦊 졸린 여우: " + ui.plain("_" * 99, 60))
    assert worst.content_length() <= 4000 and "\n" in safe_text("가\n나")
    tree = discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    for command in anon.commands():
        tree.add_command(command)
        assert command.to_dict(tree)
