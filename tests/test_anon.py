from __future__ import annotations

import asyncio
import logging
import types

import discord
import pytest

from bot import anon as module
from bot import ui
from bot.anon import ADJECTIVES, ANIMALS, CHANNELS_KEY, Anon, PanelCard, PostCard, PostForm, previews, quote_of, safe_text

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
    store.set_setting(CHANNELS_KEY, '{"5": null}')
    return anon, channels[5], channels[6]


def posted(card) -> types.SimpleNamespace:
    """The card as Discord sends it back with a button press."""
    from discord.components import _component_factory

    return types.SimpleNamespace(webhook_id=None, components=[_component_factory(c) for c in card.to_components()])


async def test_posting(env):
    anon, channel, _ = env
    press = AnonPress(channel)
    await anon.submit(press, "안녕 @everyone\n\n\n\n**굵게**", "")
    texts = str(channel.sent[0].to_components())
    assert "@everyone" not in texts and "**굵게**" not in texts
    assert anon.nickname(USER, 5) in texts and anon.nickname(USER, 5) in press.said[0]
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
    for secret in (str(USER), "987654321098765432", "비밀 이야기", anon.nickname(USER, 5)):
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
    assert quote_of(types.SimpleNamespace(webhook_id=None, components=[])) == ""


async def test_old_cards_in_other_channels(env, store):
    anon, _, old = env
    for action in (anon.open_form, anon.open_reply):
        with pytest.raises(ui.Refusal, match="받지 않아요"):
            await action(AnonPress(old))
    with pytest.raises(ui.Refusal):
        await anon.submit(AnonPress(old), "글", "")
    store.set_setting(CHANNELS_KEY, "{}")
    with pytest.raises(ui.Refusal, match="받지 않아요"):
        await anon.open_form(AnonPress(old))


def test_nicknames(env, store, monkeypatch):
    anon, _, _ = env
    now = [kst(2026, 12, 24, 0, 5)]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    first = [anon.nickname(i, 5) for i in range(200)]
    now[0] = kst(2026, 12, 24, 23, 59)
    assert [anon.nickname(i, 5) for i in range(200)] == first and len(set(first)) > 150
    now[0] = kst(2026, 12, 25, 0, 1)
    assert [anon.nickname(i, 5) for i in range(200)] != first
    assert len(set(ADJECTIVES)) == len(ADJECTIVES) == len(ANIMALS) == 40
    assert len(Anon(types.SimpleNamespace(store=store))._key) == 0


async def test_key_is_dropped_after_midnight_without_a_new_post(env, monkeypatch):
    anon, _, _ = env
    now = [kst(2026, 12, 24, 23, 59)]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    anon.nickname(USER, 5)
    key, anon.caught_up = anon._key, True
    await anon.tick(None)
    assert anon._key == key
    now[0] = kst(2026, 12, 25, 0, 1)
    await anon.tick(None)
    assert anon._key != key


async def test_install(env, store):
    anon, _, other = env
    await anon.install(AnonPress(other), other)
    assert anon.channels() == {5: None, 6: None} and isinstance(other.sent[0], PanelCard)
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


# typed messages ---------------------------------------------------------


class Hook:
    token, user, name = "t", "me", "익명 이야기"

    def __init__(self, channel):
        self.channel, self.said, self.error = channel, [], None

    async def send(self, content, *, username, avatar_url, allowed_mentions, files, wait):
        if self.error:
            raise self.error
        assert wait and allowed_mentions.to_dict() == {"parse": []} and len(content) <= 2000
        self.said.append((username, content, [f.filename for f in files]))


class Typed:
    """A typed message and the channel functions it needs."""

    def __init__(self, channel, text, id=1000, user_id=USER, **kw):
        self.channel, self.content, self.id = channel, text, id
        self.author = types.SimpleNamespace(id=user_id, bot=False, notes=[])
        self.author.send = self._note
        self.webhook_id, self.type = None, discord.MessageType.default
        self.created_at = discord.utils.utcnow()
        self.attachments, self.stickers, self.message_snapshots, self.reference = [], [], [], None
        self.__dict__.update(kw)

    async def _note(self, text):
        self.author.notes.append(text)


@pytest.fixture
def typed(env, monkeypatch):
    anon, channel, _ = env
    hook = Hook(channel)
    channel.erased, channel.erase_error = [], None

    async def webhooks():
        return [hook]

    async def delete_messages(messages, *, reason):
        assert len(messages) >= 2  # a single deletion names the writer in the audit log
        if channel.erase_error:
            raise channel.erase_error
        channel.erased.append(messages[0].id)

    channel.webhooks, channel.delete_messages = webhooks, delete_messages
    anon._save({5: 0.0, 6: None})
    return anon, channel, hook


async def test_typed_message_is_replaced(typed):
    anon, channel, hook = typed
    message = Typed(channel, "정모 후기예요 <@1> https://a.b/c_d")
    await anon.on_message(message)
    await anon.on_message(message)  # also found by the catch-up
    ((name, text, files),) = hook.said
    assert channel.erased == [1000] and text == message.content and not files
    assert anon.nickname(USER, 5).endswith(name) and anon.nickname(USER, 6) != anon.nickname(USER, 5)


async def test_only_members_in_converted_channels(typed):
    anon, channel, hook = typed
    other = types.SimpleNamespace(id=6)
    await anon.on_message(Typed(other, "글"))
    await anon.on_message(Typed(channel, "글", webhook_id=3))
    await anon.on_message(Typed(channel, "글", type=discord.MessageType.pins_add))
    anon._save({5: 9e12})
    await anon.on_message(Typed(channel, "켜기 전에 쓴 글"))
    assert not hook.said and not channel.erased


async def test_nothing_is_posted_when_the_original_stays(typed):
    anon, channel, hook = typed
    channel.erase_error = http_error()
    await anon.on_message(Typed(channel, "글"))
    assert not hook.said


async def test_text_comes_back_when_posting_fails(typed):
    anon, channel, hook = typed
    hook.error = http_error()
    message = Typed(channel, "긴 후기")
    await anon.on_message(message)
    assert "긴 후기" in message.author.notes[0]


async def test_photos_get_neutral_names_and_long_text_is_split(typed):
    anon, channel, hook = typed

    async def read():
        return b"x"

    photo = types.SimpleNamespace(filename="홍길동.JPG", read=read, is_spoiler=lambda: False)
    await anon.on_message(Typed(channel, "가" * 2500, attachments=[photo]))
    assert [(len(text), files) for _, text, files in hook.said] == [(2000, []), (500, ["file1.JPG"])]


async def test_the_single_channel_of_before_is_taken_over(store):
    store.set_setting("anon_channel_id", "7")
    anon = Anon(types.SimpleNamespace(store=store, get_channel=None))
    assert anon.channels() == {7: None}
    anon.on_channel_delete(7)
    assert Anon(types.SimpleNamespace(store=store, get_channel=None)).channels() == {}
