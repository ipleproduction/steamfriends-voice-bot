from __future__ import annotations

import asyncio
import json
import time
import types

import discord
import pytest

from bot import tts as module
from bot import ui
from bot.tickets import TICKETS_KEY, Tickets
from bot.tts import (
    CHANNEL_KEY,
    MAX_QUEUE,
    READING_KEY,
    TTS,
    VOICES,
    Line,
    ReadingCard,
    VoiceCard,
    previews,
    spoken_name,
    spoken_text,
)


def http_error(cls=discord.HTTPException, status=400):
    return cls(types.SimpleNamespace(status=status, reason="x"), "x")


class Source(discord.AudioSource):
    made: list = []

    def __init__(self, source, *, bitrate=None, pipe=False):
        assert pipe and hasattr(source, "read")
        self.data, self.cleaned = source.read(), False
        self.made.append(self)

    def cleanup(self):
        self.cleaned = True


class VoiceClient:
    def __init__(self, room):
        self.channel, self.connected, self.playing, self.played = room, True, None, []
        self.hold = False  # keep playing until released
        self.stuck = False  # stop() does not end a read that hangs

    @property
    def guild(self):
        return self.channel.guild

    def is_connected(self):
        return self.connected

    def play(self, source, *, after=None):
        if not self.connected or self.playing:
            raise discord.ClientException("not connected or already playing")
        if not isinstance(source, discord.AudioSource):
            raise TypeError
        self.played.append(source.data.decode())
        self.playing = after
        if not self.hold:
            self.release()

    def release(self):
        after, self.playing = self.playing, None
        if after:
            after(None)

    def stop(self):
        if self.stuck:
            self.playing = None
        self.release()

    async def disconnect(self, *, force=False):
        self.stop()
        await asyncio.sleep(0)
        self.connected = False
        if self.guild.voice_client is self:
            self.guild.voice_client = None
        self.channel.voice_states.pop(BOT, None)


BOT = 999


class Message:
    def __init__(self, channel, id):
        self.channel, self.id = channel, id

    async def edit(self, *, view, allowed_mentions):
        await asyncio.sleep(0)
        if self.id in self.channel.gone:
            raise http_error(discord.NotFound, 404)
        view.to_components()
        self.channel.edits.append((self.id, view))


class Room:
    def __init__(self, guild, id):
        self.guild, self.id, self.mention, self.name = guild, id, f"<#{id}>", f"방{id}"
        self.type, self.user_limit = discord.ChannelType.voice, 0
        self.voice_states, self.sent, self.edits, self.gone = {}, [], [], set()
        self.permissions, self.connect_error, self.send_error = discord.Permissions.all(), None, None
        self.hidden_from, self.parent_id = set(), None
        guild.channels[id] = self

    def permissions_for(self, member):
        assert isinstance(member, Member)
        if member is self.guild.me:
            return self.permissions
        return discord.Permissions(view_channel=member.id not in self.hidden_from)

    async def connect(self, *, timeout=30.0, reconnect=True, self_deaf=False, self_mute=False):
        if self.guild.voice_client:
            raise discord.ClientException("Already connected to a voice channel.")
        await asyncio.sleep(0.01)
        if self.connect_error:
            raise self.connect_error
        self.guild.voice_client = VoiceClient(self)
        self.voice_states[BOT] = object()
        return self.guild.voice_client

    async def send(self, *, view, allowed_mentions):
        await asyncio.sleep(0)
        if self.send_error:
            raise self.send_error
        view.to_components()
        self.sent.append(view)
        return Message(self, self.id * 100 + len(self.sent))

    def get_partial_message(self, message_id, /):
        assert isinstance(message_id, int)
        return Message(self, message_id)


class Member:
    def __init__(self, guild, id, bot=False, name=None):
        self.guild, self.id, self.bot, self.display_name = guild, id, bot, name or f"친구{id}"
        guild.members[id] = self

    @property
    def voice(self):
        for room in self.guild.channels.values():
            if self.id in room.voice_states:
                return types.SimpleNamespace(channel=room)
        return None

    def place(self, room):
        before = self.voice
        for other in self.guild.channels.values():
            other.voice_states.pop(self.id, None)
        if room is not None:
            room.voice_states[self.id] = object()
        return self, before or state(None), state(room)


def state(room):
    return types.SimpleNamespace(channel=room)


class Guild:
    def __init__(self):
        self.channels, self.members, self.voice_client, self.unavailable = {}, {}, None, False
        self.me = Member(self, BOT, bot=True)

    def get_channel(self, id, /):
        return self.channels.get(id)

    def get_member(self, id, /):
        return self.members.get(id)

    def get_role(self, id, /):
        return types.SimpleNamespace(name="운영진") if id == 77 else None


class Response:
    def __init__(self, press):
        self.press, self.done = press, False

    def is_done(self):
        return self.done

    def _answer(self):
        if self.done:
            raise discord.InteractionResponded(self.press)
        self.done = True

    async def defer(self, *, ephemeral=False, thinking=False):
        self._answer()

    async def send_message(self, content=None, *, view=None, ephemeral=False, allowed_mentions=None):
        self._answer()
        assert ephemeral
        self.press.said.append(content)
        self.press.views.append(view)

    async def edit_message(self, *, view):
        self._answer()
        view.to_components()
        self.press.views.append(view)


class Press:
    def __init__(self, user):
        self.user, self.said, self.views = user, [], []
        self.type = discord.InteractionType.component
        self.response = Response(self)
        self.followup = types.SimpleNamespace(send=self._say)

    async def _say(self, content, *, ephemeral=False, allowed_mentions=None):
        assert ephemeral
        self.said.append(content)


class Engine:
    def __init__(self):
        self.asked, self.fail, self.available = [], set(), True

    async def ready(self):
        return self.available

    async def speak(self, text, voice):
        self.asked.append(text)
        await asyncio.sleep(0)
        if any(word in text for word in self.fail):
            raise OSError("down")
        return text.encode()


class Bot:
    def __init__(self, store, guild):
        self.store, self.guild, self.closed = store, guild, False
        self.tickets = Tickets(self)

    def get_channel(self, id, /):
        return self.guild.channels.get(id)

    def is_closed(self):
        return self.closed


@pytest.fixture
async def env(store, monkeypatch):
    monkeypatch.setattr(module.discord, "FFmpegOpusAudio", Source)
    monkeypatch.setattr(module, "CHECK_SECONDS", 0.01)
    guild = Guild()
    room, other = Room(guild, 1), Room(guild, 2)
    tts = TTS(Bot(store, guild), Engine())
    member = Member(guild, 10, name="지민")
    member.place(room)
    yield types.SimpleNamespace(tts=tts, guild=guild, room=room, other=other, member=member, store=store)
    if tts._reading is not None:
        tts._reading.task.cancel()


def message(author, channel, content, **extra):
    fields = dict(
        author=author, channel=channel, content=content, guild=author.guild, mentions=[], attachments=[],
        webhook_id=None, type=discord.MessageType.default,
    )  # fmt: skip
    return types.SimpleNamespace(**{**fields, **extra})


async def until(condition, seconds=2.0):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.002)


async def start(env, user=None):
    press = Press(user or env.member)
    await env.tts.toggle(press)
    return press


# text -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "said"),
    [
        ("이거 봐 https://example.com/a?b=1 대박", "이거 봐 링크 대박"),
        ("[여기](https://example.com) 눌러", "여기 눌러"),
        ("<:pepe_laugh:123456789012345678>", ""),
        ("좋아 <a:신남:123456789012345678>", "좋아 신남"),
        ("||범인은 철수|| 재밌다", "재밌다"),
        ("||비밀 ``` 코드|| 끝", "끝"),
        ("```py\nprint(1)\n```", ""),
        ("ㅋㅋㅋㅋㅋㅋㅋ", "크크크"),
        ("ㅇㅇ 갈게ㅠㅠ", "응응 갈게흑흑"),
        ("아 진짜아아아아아아", "아 진짜아아아"),
        ("1000000원", "1000000원"),
        ("👍👍👍👍👍", "👍"),
        ("**굵게** ~~취소~~ `코드`", "굵게 취소"),
        ("인증번호는 `123456`", "인증번호는"),
        ("``a ` b`` 끝", "끝"),
        ("||비밀 `|| 코드` 끝", "끝"),
        ("```a||b``` 가운데 ```c||d``` 끝", "끝"),
        ("`||` ||123456||", ""),
        ("\\\\|| 가 ||123456|| 끝", "끝"),
        ("||` || `123456` 끝", "끝"),
        ("\\` `123456` 끝", "끝"),
        ("> 인용\n# 제목\n- 목록", "인용 제목 목록"),
        ("@everyone 모여요", "모두 모여요"),
        ("<t:1700000000:R> 시작", "시작"),
        ("?!", ""),
        ("ㄱㄴㄷ", ""),
        ("", ""),
    ],
)
def test_spoken_text(raw, said):
    assert spoken_text(raw) == said


def test_long_text_is_cut():
    assert spoken_text("가나다라마 " * 100).endswith("이하 생략")
    assert len(spoken_text("가나다라마 " * 100)) < 115


def test_names_are_pronounceable():
    assert spoken_name("★지민_01★") == "지민 01"
    assert spoken_name("!!!") == "친구"


async def test_mentions_and_attachments(env):
    said = []
    env.tts._reading = types.SimpleNamespace(room=env.room, open=True, add=said.append)
    photo = types.SimpleNamespace(content_type="image/png")
    clip = types.SimpleNamespace(content_type="video/mp4")
    text = "<@10> <@!404> <@&77> <#2>"
    env.tts.on_message(message(env.member, env.room, text, attachments=[photo, photo, clip]))
    env.tts.on_message(message(env.member, env.room, "", attachments=[types.SimpleNamespace(content_type=None)]))
    env.tts._reading = None
    assert [line.text for line in said] == ["지민 친구 운영진 채널, 사진, 영상", "사진"]


# starting and stopping --------------------------------------------------


async def test_toggle_joins_and_leaves(env):
    press = await start(env)
    assert "켰어요" in press.said[0] and env.tts.is_on(1) and not env.tts.is_on(2)
    assert isinstance(env.room.sent[0], ReadingCard)
    press = await start(env)
    assert "멈췄어요" in press.said[0] and not env.tts.is_on(1)
    assert env.guild.voice_client is None and env.store.get_setting(READING_KEY) == ""
    assert env.room.edits[0][0] == 101


async def test_two_people_starting_together_both_get_reading(env):
    friend = Member(env.guild, 11)
    friend.place(env.room)
    presses = await asyncio.gather(start(env), start(env, friend))
    assert env.tts.is_on(1) and len(env.room.sent) == 1
    assert "켰어요" in presses[0].said[0] and "이미 읽고" in presses[1].said[0]
    presses = await asyncio.gather(start(env), start(env, friend))
    assert not env.tts.is_on(1) and "이미 멈췄" in presses[1].said[0]


async def test_refusals(env):
    outsider = Member(env.guild, 12)
    assert "먼저 들어간" in (await start(env, outsider)).said[0]
    await start(env)
    outsider.place(env.other)
    assert "<#1>" in (await start(env, outsider)).said[0]
    press = Press(outsider)
    with pytest.raises(ui.Refusal):
        await env.tts.stop(press)
    assert env.tts.is_on(1)


async def test_problems_with_joining(env):
    env.room.permissions = discord.Permissions(view_channel=True, connect=True)
    assert "권한" in (await start(env)).said[0]
    env.room.permissions = discord.Permissions(
        view_channel=True, connect=True, speak=True, send_messages=True
    )
    env.room.user_limit = 1
    assert "꽉" in (await start(env)).said[0]
    env.room.user_limit = 0
    env.tts.engine.available = False
    assert "준비" in (await start(env)).said[0]
    env.tts.engine.available = True
    for error in (TimeoutError(), RuntimeError("no library"), discord.ClientException("x")):
        env.room.connect_error = error
        assert "못했어요" in (await start(env)).said[0]
    assert env.tts._reading is None


async def test_nothing_is_read_without_the_notice(env, monkeypatch):
    env.room.permissions = discord.Permissions(view_channel=True, connect=True, speak=True)
    assert "안내" in (await start(env)).said[0] and env.guild.voice_client is None
    env.room.permissions = discord.Permissions.all()
    env.room.send_error = http_error(discord.Forbidden, 403)
    assert "안내" in (await start(env)).said[0]
    assert env.tts._reading is None and env.guild.voice_client is None
    # Messages written while the notice is on its way are not sent anywhere either.
    env.room.send_error = None
    starting = asyncio.create_task(start(env))
    await until(lambda: env.tts._reading is not None)
    env.tts.on_message(message(env.member, env.room, "너무 일러요"))
    with pytest.raises(ui.Refusal):
        await env.tts.try_voice(Press(env.member))
    await starting
    await asyncio.sleep(0.03)
    assert env.tts.is_on(1) and env.tts.engine.asked == []


async def test_stop_button(env):
    await start(env)
    press = Press(env.member)
    await env.tts.stop(press)
    assert "멈췄어요" in press.said[0] and not env.tts.is_on(1)
    with pytest.raises(ui.Refusal):
        await env.tts.stop(Press(env.member))


# reading ----------------------------------------------------------------


async def test_name_is_said_only_when_the_writer_changes(env):
    await start(env)
    friend = Member(env.guild, 11, name="수빈")
    friend.place(env.room)
    for who, text in ((env.member, "안녕"), (env.member, "뭐해"), (friend, "게임"), (env.member, "좋아")):
        env.tts.on_message(message(who, env.room, text))
    voice = env.guild.voice_client
    await until(lambda: len(voice.played) == 4)
    assert voice.played == ["지민님, 안녕", "뭐해", "수빈님, 게임", "지민님, 좋아"]


async def test_failed_speech_is_skipped_and_the_name_is_not_lost(env):
    env.tts.engine.fail = {"고장"}
    await start(env)
    env.tts.on_message(message(env.member, env.room, "고장"))
    env.tts.on_message(message(env.member, env.room, "다음"))
    voice = env.guild.voice_client
    await until(lambda: voice.played)
    assert voice.played == ["지민님, 다음"]


async def test_slow_speech_does_not_block_the_queue(env, monkeypatch):
    monkeypatch.setattr(module, "SYNTHESIS_SECONDS", 0.02)
    normal = env.tts.engine.speak

    async def speak(text, voice):
        if "느림" in text:
            await asyncio.sleep(60)
        return await normal(text, voice)

    env.tts.engine.speak = speak
    await start(env)
    env.tts.on_message(message(env.member, env.room, "느림"))
    env.tts.on_message(message(env.member, env.room, "빠름"))
    await until(lambda: env.guild.voice_client.played == ["지민님, 빠름"])


async def test_next_is_prepared_while_one_plays_and_the_oldest_are_dropped(env):
    await start(env)
    voice = env.guild.voice_client
    voice.hold = True
    env.tts.on_message(message(env.member, env.room, "처음"))
    await until(lambda: voice.playing)
    for number in range(MAX_QUEUE + 3):
        env.tts.on_message(message(env.member, env.room, f"글 {number}번"))
    await until(lambda: "글 3번" in env.tts.engine.asked)
    assert len(voice.played) == 1 and len(env.tts._reading.queue) == MAX_QUEUE
    assert "글 4번" not in env.tts.engine.asked
    voice.hold = False
    voice.release()
    await until(lambda: len(voice.played) == MAX_QUEUE + 1)
    assert voice.played[1] == "글 3번" and voice.played[-1] == "글 12번"


async def test_what_is_read(env):
    env.store.set_setting(CHANNEL_KEY, "3")
    text_channel = Room(env.guild, 3)
    outsider, robot = Member(env.guild, 12), Member(env.guild, 13, bot=True)
    await start(env)
    said = []
    env.tts._reading.add = lambda line: said.append(line.text)
    for args in (
        (env.member, env.room, "방에서"),
        (outsider, env.room, "밖에서 방 채팅"),
        (env.member, text_channel, "채널에서"),
        (outsider, text_channel, "밖의 사람"),
        (env.member, env.other, "다른 방"),
        (robot, env.room, "봇"),
        (env.member, env.room, ".조용히"),
        (env.member, env.room, "/명령"),
        (env.member, env.room, "||가림||"),
    ):
        env.tts.on_message(message(*args))
    env.tts.on_message(message(env.member, env.room, "x", type=discord.MessageType.pins_add))
    env.tts.on_message(message(env.member, env.room, "웹훅", webhook_id=5))
    assert said == ["방에서", "밖에서 방 채팅", "채널에서"]


# leaving ----------------------------------------------------------------


async def test_leaves_when_only_bots_remain(env):
    Member(env.guild, 13, bot=True).place(env.room)
    await start(env)
    await env.tts.on_voice(*env.member.place(None))
    assert env.guild.voice_client is None and "나가서" in json.dumps(
        env.room.edits[-1][1].to_components(), ensure_ascii=False
    )


async def test_stays_during_a_discord_outage(env):
    await start(env)
    env.guild.unavailable = True
    env.room.voice_states.clear()
    await env.tts.tick(env.guild)
    await asyncio.sleep(0.05)
    assert env.tts._reading is not None
    env.room.voice_states[env.member.id] = object()
    env.guild.unavailable = False
    await env.tts.tick(env.guild)
    assert env.tts.is_on(1)


async def test_leaves_after_ten_idle_minutes(env):
    await start(env)
    env.tts._reading.used = time.time() - module.IDLE_SECONDS
    await until(lambda: env.guild.voice_client is None and env.room.edits)
    assert env.store.get_setting(READING_KEY) == ""


async def test_being_kicked_from_voice(env):
    await start(env)
    env.guild.voice_client = None
    await until(lambda: env.tts._reading is None and env.room.edits)
    assert "켰어요" in (await start(env)).said[0]


async def test_lost_connection(env, monkeypatch):
    await start(env)
    env.guild.voice_client.connected = False
    await asyncio.sleep(0.03)
    assert env.tts._reading is not None  # it may come back
    monkeypatch.setattr(module, "RECONNECT_SECONDS", 0)
    await until(lambda: env.tts._reading is None)


async def test_being_moved(env):
    await start(env)
    voice = env.guild.voice_client
    env.member.place(env.other)
    env.other.voice_states[BOT] = env.room.voice_states.pop(BOT)
    voice.channel = env.other
    await env.tts.on_voice(env.guild.me, state(env.room), state(env.other))
    assert env.tts.is_on(2) and not env.tts.is_on(1)
    assert len(env.other.sent) == 1 and env.room.edits[0][0] == 101
    assert json.loads(env.store.get_setting(READING_KEY))["channel"] == 2


def move_bot(env):
    voice = env.guild.voice_client
    env.other.voice_states[BOT] = env.room.voice_states.pop(BOT)
    voice.channel = env.other
    return env.tts.on_voice(env.guild.me, state(env.room), state(env.other))


async def test_moving_discards_what_the_old_room_wrote(env):
    Member(env.guild, 12).place(env.other)
    await start(env)
    voice = env.guild.voice_client
    voice.hold = True
    env.tts.on_message(message(env.member, env.room, "지금 말하는 비밀"))
    await until(lambda: voice.playing)
    env.tts.on_message(message(env.member, env.room, "기다리는 비밀"))
    async with env.tts._lock:  # silence must not wait for whoever holds the lock
        moving = asyncio.create_task(move_bot(env))
        await until(lambda: voice.playing is None)
        env.tts.on_message(message(env.member, env.other, "안내 전"))
    await moving
    voice.hold = False
    env.tts.on_message(message(env.guild.members[12], env.other, "새 방"))
    await until(lambda: len(voice.played) == 2)
    assert voice.played[1] == "친구12님, 새 방" and env.tts.is_on(2)


async def test_moving_to_a_room_without_the_notice_stops(env):
    Member(env.guild, 12).place(env.other)
    env.other.send_error = http_error(discord.Forbidden, 403)
    await start(env)
    await move_bot(env)
    assert env.tts._reading is None and env.guild.voice_client is None


async def test_private_channels_are_not_read_to_others(env):
    source = Room(env.guild, 3)
    env.store.set_setting(CHANNEL_KEY, "3")
    friend = Member(env.guild, 11)
    source.hidden_from = {11}
    await start(env)
    voice = env.guild.voice_client
    voice.hold = True
    env.tts.on_message(message(env.member, source, "하나"))
    env.tts.on_message(message(env.member, source, "둘"))
    await until(lambda: voice.playing)
    await env.tts.on_voice(*friend.place(env.room))
    assert voice.playing is None and not env.tts._reading.queue
    env.tts.on_message(message(env.member, source, "셋"))
    voice.hold = False
    env.tts.on_message(message(env.member, env.room, "방 채팅"))
    await until(lambda: len(voice.played) == 2)
    assert voice.played[1].endswith("방 채팅") and "셋" not in env.tts.engine.asked


@pytest.mark.parametrize("is_thread", [False, True])
async def test_inquiries_are_never_read(env, is_thread):
    source = Room(env.guild, 3)
    source.parent_id = 4 if is_thread else None
    env.store.set_setting(CHANNEL_KEY, "3")
    env.store.set_setting(TICKETS_KEY, json.dumps({4 if is_thread else 3: {"owner": 10, "open": True}}))
    await start(env)
    env.tts.on_message(message(env.member, source, "신분증"))
    assert not env.tts._reading.queue and env.tts.engine.asked == []


async def test_forgotten_connection_is_closed(env):
    """After a new gateway session discord.py no longer lists a connection that still lives."""
    await start(env)
    voice, env.guild.voice_client = env.guild.voice_client, None
    await until(lambda: env.room.edits)
    assert not voice.connected
    await start(env)
    old, new = env.guild.voice_client, VoiceClient(env.room)
    env.guild.voice_client = new
    await until(lambda: env.tts._reading is None and len(env.room.edits) == 2)
    assert old.connected and new.connected and env.guild.voice_client is new


@pytest.mark.parametrize("why", ["timeout", "stopped", "rejected"])
async def test_stuck_player_is_cleaned_up(env, monkeypatch, why):
    monkeypatch.setattr(Source, "made", [])
    await start(env)
    voice = env.guild.voice_client
    voice.hold = voice.stuck = True
    if why == "timeout":
        monkeypatch.setattr(module, "PLAY_SECONDS", 0)
    elif why == "rejected":
        voice.playing = lambda error: None
    env.tts.on_message(message(env.member, env.room, "멈춤"))
    await until(lambda: Source.made)
    if why == "stopped":
        await env.tts.stop(Press(env.member))
    await until(lambda: Source.made[0].cleaned)


async def test_silence_while_discord_is_unreachable(env):
    source = Room(env.guild, 3)
    env.store.set_setting(CHANNEL_KEY, "3")
    stranger = Member(env.guild, 11)
    source.hidden_from = {11}
    await start(env)
    voice = env.guild.voice_client
    voice.hold = True
    for text in ("하나", "둘"):
        env.tts.on_message(message(env.member, source, text))
    await until(lambda: voice.playing)
    env.tts.on_disconnect()
    env.tts.on_disconnect()
    assert voice.playing is None and not env.tts._reading.queue
    stranger.place(env.room)
    env.tts.on_message(message(env.member, source, "셋"))
    env.room.voice_states.pop(env.member.id), env.room.voice_states.pop(11)
    await asyncio.sleep(0.05)
    await env.tts.tick(env.guild)
    assert env.tts._reading is not None and voice.connected  # stale lists end nothing
    env.member.place(env.room)
    env.guild.unavailable = True
    await env.tts.on_reconnect(env.guild)
    assert not env.tts._reading.open
    env.guild.unavailable = False
    voice.hold = False
    await asyncio.gather(env.tts.on_reconnect(env.guild), env.tts.on_reconnect(env.guild))
    env.tts.on_message(message(env.member, env.room, "다시"))
    await until(lambda: len(voice.played) == 2)
    assert voice.played[1].endswith("다시") and env.guild.voice_client is voice
    assert len(env.room.sent) == 1 and "셋" not in str(env.tts.engine.asked)


async def test_everyone_left_while_discord_was_unreachable(env):
    await start(env)
    env.tts.on_disconnect()
    env.member.place(None)
    await env.tts.on_reconnect(env.guild)
    assert env.tts._reading is None and env.guild.voice_client is None


async def test_lost_again_while_reconnecting(env):
    await start(env)
    env.tts.on_disconnect()
    async with env.tts._lock:
        reconnecting = asyncio.create_task(env.tts.on_reconnect(env.guild))
        await asyncio.sleep(0)
        env.tts.on_disconnect()
    await reconnecting
    assert env.tts._reading.held
    await env.tts.on_reconnect(env.guild)
    assert env.tts._reading.open


@pytest.mark.parametrize("voice_alive", [True, False])
async def test_goes_back_after_a_new_gateway_session(env, voice_alive):
    """READY makes discord.py forget its voice connections and build new objects."""
    await start(env)
    old = env.guild.voice_client
    env.tts.on_disconnect()
    closed = []
    leave = old.disconnect

    async def disconnect(*, force=False):
        closed.append(force)
        await leave(force=force)

    old.disconnect, old.connected = disconnect, voice_alive
    env.guild.voice_client = None
    await asyncio.sleep(0.03)
    guild = Guild()
    room = Room(guild, 1)
    Member(guild, 10).place(room)
    env.tts.bot.guild = guild
    await env.tts.on_reconnect(guild)
    await env.tts.on_reconnect(guild)
    assert closed == [True] and env.tts._reading.open and guild.voice_client.connected
    assert not room.sent and [id for id, _ in room.edits] == [101]


async def test_deleted_notice_is_posted_again(env):
    await start(env)
    voice = env.guild.voice_client
    voice.hold = True
    env.tts.on_message(message(env.member, env.room, "하나"))
    await until(lambda: voice.playing)
    await env.tts.on_message_delete(1, 5)
    await env.tts.on_message_delete(2, 101)
    assert voice.playing and len(env.room.sent) == 1
    env.room.gone.add(101)
    deleting = asyncio.create_task(env.tts.on_message_delete(1, 101))
    await until(lambda: voice.playing is None)
    assert not env.tts._reading.open
    await deleting
    assert env.tts._reading.open and len(env.room.sent) == 2
    assert json.loads(env.store.get_setting(READING_KEY))["message"] == 102
    env.room.send_error = http_error(discord.Forbidden, 403)
    await env.tts.on_message_delete(1, 102)
    assert env.tts._reading is None and env.guild.voice_client is None


async def test_notice_deleted_before_its_id_is_known(env):
    send = env.room.send

    async def slow(**options):
        sent = await send(**options)
        await asyncio.sleep(0.02)
        return sent

    env.room.send = slow
    starting = asyncio.create_task(start(env))
    await until(lambda: env.room.sent)
    env.room.gone.add(101)
    await asyncio.gather(starting, env.tts.on_message_delete(1, 101))
    assert env.tts._reading.open and env.tts._reading.message_id == 102


async def test_changing_the_channel_updates_the_notice(env):
    source = Room(env.guild, 3)
    await start(env)
    press = Press(env.member)
    await env.tts.set_channel(press, source)
    assert "<#3>" in str(env.room.edits[-1][1].to_components()) and env.tts._reading.open and press.said
    await env.tts.set_channel(Press(env.member), None)
    assert "<#3>" not in str(env.room.edits[-1][1].to_components())
    env.room.gone.add(101)
    await env.tts.set_channel(Press(env.member), source)
    assert "<#3>" in str(env.room.sent[-1].to_components()) and env.tts._reading.message_id == 102


async def test_deleted_card_and_deleted_room(env):
    await start(env)
    env.room.gone.add(101)
    await start(env)
    assert not env.tts.is_on(1)
    await start(env)
    del env.guild.channels[1]
    env.guild.voice_client = None
    await env.tts.tick(env.guild)
    assert env.tts._reading is None


# restarts ---------------------------------------------------------------


async def restart(env):
    """Like a container restart: the client closes, then a new process starts."""
    env.tts.bot.closed = True
    task = env.tts._reading.task
    await env.guild.voice_client.disconnect(force=True)
    await asyncio.wait_for(task, 1)
    env.tts = TTS(Bot(env.store, env.guild), Engine())


async def test_goes_back_to_the_room_after_a_restart(env):
    await start(env)
    await restart(env)
    await env.tts.tick(env.guild)
    assert env.tts._reading.open and len(env.room.sent) == 1
    assert [(id, type(card)) for id, card in env.room.edits] == [(101, ReadingCard)]
    await start(env)
    assert env.room.edits[-1][0] == 101 and not isinstance(env.room.edits[-1][1], ReadingCard)
    env.tts._reading = None


@pytest.mark.parametrize("message_id", [None, 55])
async def test_restart_without_a_notice_posts_it(env, message_id):
    env.room.gone.add(55)  # deleted during the restart
    record = {"channel": 1, "message": message_id, "used": time.time()}
    env.store.set_setting(READING_KEY, json.dumps(record))
    await env.tts.tick(env.guild)
    assert env.tts._reading.open and len(env.room.sent) == 1


@pytest.mark.parametrize("why", ["old", "empty", "error"])
async def test_finishes_the_card_when_it_cannot_go_back(env, why):
    await start(env)
    await restart(env)
    if why == "old":
        record = json.loads(env.store.get_setting(READING_KEY))
        env.store.set_setting(READING_KEY, json.dumps({**record, "used": record["used"] - 3600}))
    elif why == "empty":
        env.member.place(None)
    else:
        env.room.connect_error = TimeoutError()
    await env.tts.tick(env.guild)
    await env.tts.tick(env.guild)
    assert not env.tts.is_on(1) and len(env.room.edits) == 1


# voices -----------------------------------------------------------------


async def test_default_voices_are_stable_and_differ(env):
    ids = [(n << 22) + 5 for n in range(12)]
    assert {env.tts.choice(i)[0] for i in ids} == set(VOICES)
    assert [env.tts.voice_of(i) for i in ids] == [env.tts.voice_of(i) for i in ids]


async def test_choosing_and_trying_a_voice(env):
    press = Press(env.member)
    await env.tts.show_voice(press)
    assert press.views[0].is_finished()
    await env.tts.choose(Press(env.member), "voice", "injoon_low")
    await env.tts.choose(Press(env.member), "speed", "fast")
    assert env.tts.choice(10) == ("injoon_low", "fast")
    with pytest.raises(ui.Refusal):
        await env.tts.choose(Press(env.member), "voice", "gone")
    with pytest.raises(ui.Refusal):
        await env.tts.try_voice(Press(env.member))
    await start(env)
    await env.tts.try_voice(Press(env.member))
    await until(lambda: env.guild.voice_client.played == [module.SAMPLE])
    env.tts._reading.queue.append(Line(10, "", module.SAMPLE, 1))
    with pytest.raises(ui.Refusal):
        await env.tts.try_voice(Press(env.member))


async def test_read_channel_setting(env):
    env.room.guild = env.guild
    await env.tts.set_channel(Press(env.member), env.room)
    assert env.tts.channel_id() == 1
    await env.tts.set_channel(Press(env.member), None)
    assert env.tts.channel_id() is None
    env.room.permissions = discord.Permissions.none()
    with pytest.raises(ui.Refusal):
        await env.tts.set_channel(Press(env.member), env.room)


async def test_cards_and_commands(env):
    for card in previews().values():
        assert card.to_components() and card.content_length() <= 4000
    views = env.tts.views()
    assert [type(v) for v in views] == [ReadingCard, VoiceCard] and all(v.is_persistent() for v in views)
    tree = discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    for command in env.tts.commands():
        tree.add_command(command)
        assert command.to_dict(tree)


async def test_moved_while_discord_was_unreachable(env):
    await start(env)
    env.tts.on_disconnect()
    del env.room.voice_states[BOT]  # the fresh voice states have the bot elsewhere
    await env.tts.on_reconnect(env.guild)
    assert env.tts._reading is None and env.guild.voice_client is None


async def test_writing_in_the_reading_channel_starts_reading(env):
    env.store.set_setting(CHANNEL_KEY, "3")
    source = Room(env.guild, 3)
    for text in (".조용히", "/명령", "||가림||"):
        env.tts.on_message(message(env.member, source, text))
    env.tts.on_message(message(Member(env.guild, 12), source, "방에 없는 사람"))
    env.tts.on_message(message(env.member, env.room, "방 채팅은 켜야 읽음"))
    await asyncio.sleep(0.03)
    assert env.tts._reading is None
    for text in ("하나", "둘", "셋"):
        env.tts.on_message(message(env.member, source, text))
    await until(lambda: env.guild.voice_client and len(env.guild.voice_client.played) == 3)
    assert [text.split()[-1] for text in env.guild.voice_client.played] == ["하나", "둘", "셋"]
    assert len(env.room.sent) == 1


async def test_writing_does_not_start_where_somebody_cannot_see_the_channel(env):
    env.store.set_setting(CHANNEL_KEY, "3")
    source = Room(env.guild, 3)
    Member(env.guild, 11).place(env.room)
    source.hidden_from = {11}
    env.tts.on_message(message(env.member, source, "하나"))
    await asyncio.sleep(0.03)
    assert env.tts._reading is None and env.guild.voice_client is None


async def test_writer_learns_why_reading_did_not_start(env):
    env.store.set_setting(CHANNEL_KEY, "3")
    env.room.connect_error, said = asyncio.TimeoutError(), []

    async def reply(text, **options):
        said.append(text)

    env.tts.on_message(message(env.member, Room(env.guild, 3), "하나", reply=reply))
    await until(lambda: said)
    assert "들어가지 못했어요" in said[0] and env.tts._reading is None
