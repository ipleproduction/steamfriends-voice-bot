"""Reads chat aloud in a voice room.

One room at a time. Messages from the room's own chat, and messages people in that room
write in the configured text channel, are turned into speech and played in order. Reading
survives a restart: the room, the card and the time of the last message are stored, never
the messages.
"""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import logging
import re
import shutil
import time
import unicodedata
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Protocol

import aiohttp
import discord
from discord import app_commands

from . import ui

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.tts")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tts_voices (
    user_id INTEGER PRIMARY KEY,
    voice TEXT,
    speed TEXT
);
"""

CHANNEL_KEY = "tts_channel_id"
READING_KEY = "tts_reading"  # JSON: {"channel", "message", "used"}; empty when not reading

MAX_TEXT = 100
MAX_NAME = 20
MAX_QUEUE = 10
IDLE_SECONDS = 600
CHECK_SECONDS = 5
CONNECT_SECONDS = 15
RECONNECT_SECONDS = 30
REQUEST_SECONDS = 8
PLAY_SECONDS = 60  # far longer than the longest message; only a stuck player reaches it
# Usually under a second, but now and then one connection hangs while a new one is quick.
SYNTHESIS_SECONDS = 4
SYNTHESIS_TRIES = 2
SAMPLE = "안녕하세요, 제가 쓴 글은 이런 목소리로 읽어 드려요."

NETWORK_ERRORS = (discord.DiscordException, aiohttp.ClientError, OSError)  # includes TimeoutError

# The third Korean voice, ko-KR-HyunsuMultilingualNeural, is left out: in a test on
# 2026-12-24 it gave no audio for three of four short sentences. Pitch adds variety instead.
VOICES = {
    "sunhi": ("선희", "밝은 여자 목소리", "ko-KR-SunHiNeural", "+0Hz"),
    "sunhi_high": ("선희 높은 톤", "더 가볍고 발랄해요", "ko-KR-SunHiNeural", "+30Hz"),
    "sunhi_low": ("선희 낮은 톤", "더 차분해요", "ko-KR-SunHiNeural", "-25Hz"),
    "injoon": ("인준", "차분한 남자 목소리", "ko-KR-InJoonNeural", "+0Hz"),
    "injoon_high": ("인준 높은 톤", "더 앳된 목소리예요", "ko-KR-InJoonNeural", "+25Hz"),
    "injoon_low": ("인준 낮은 톤", "더 묵직해요", "ko-KR-InJoonNeural", "-18Hz"),
}
SPEEDS = {
    "slow": ("느리게", "-20%"),
    "normal": ("보통", "+0%"),
    "fast": ("빠르게", "+25%"),
    "faster": ("아주 빠르게", "+50%"),
}


# text -------------------------------------------------------------------

# The speech service returns no audio at all for lone consonants and vowels.
SHORTHAND = {
    "ㅇㅇ": "응응",
    "ㄴㄴ": "노노",
    "ㄱㄱ": "고고",
    "ㅇㅋ": "오케이",
    "ㄱㅅ": "감사",
    "ㅊㅋ": "축하",
    "ㅅㄱ": "수고",
    "ㄹㅇ": "레알",
    "ㅎㅇ": "하이",
    "ㅂㅂ": "바이바이",
    "ㄷㄷ": "덜덜",
}
JAMO_SOUNDS = {"ㅋ": "크", "ㅎ": "흐", "ㅠ": "흑", "ㅜ": "흑"}


def _squeeze(text: str, longest: int) -> str:
    return re.sub(rf"(.)\1{{{longest},}}", lambda m: m[1] * longest, text)


def _say_jamo(match: re.Match[str]) -> str:
    run = match[0]
    known = SHORTHAND.get(_squeeze(run, 2))
    return f" {known} " if known else "".join(JAMO_SOUNDS.get(c, "") for c in _squeeze(run, 3))


def _shorten_run(match: re.Match[str]) -> str:
    return match[1] * (1 if unicodedata.category(match[1]) == "So" else 3)


def _without_hidden(text: str) -> str:
    """Drop spoilers and code, and rather too much than too little.

    Bars inside code or after a backslash can pair up wrongly and uncover a spoiler, so
    everything between the first and the last bars goes. Code is looked for in every way
    the backticks could be read."""

    def blank(pattern: str, source: str) -> str:
        return re.sub(pattern, lambda m: " " * len(m[0]), source, flags=re.DOTALL)

    without_spoilers = blank(r"\|\|.*\|\|", text)
    shown = list(without_spoilers)
    for reading in (text, without_spoilers, blank(r"\\[^\w\s]", text)):
        for match in re.finditer(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)", reading, re.DOTALL):
            shown[match.start() : match.end()] = " " * len(match[0])
    return "".join(shown)


def _speakable(text: str) -> bool:
    return any(unicodedata.category(c)[0] in "LN" or unicodedata.category(c) == "So" for c in text)


def spoken_text(content: str, resolve: Callable[[str, int], str] = lambda kind, id: "") -> str:
    """What to say for a message; empty when there is nothing to say.

    `resolve` turns the kind of a mention ("@", "@&" or "#") and its ID into a name."""
    text = _without_hidden(content)
    text = re.sub(r"\[([^\]]+)\]\(<?https?://[^)]*\)", r"\1", text)
    text = re.sub(r"<?(?:https?://|www\.|discord\.gg/)[^\s가-힣]+", " 링크 ", text)
    # Emoji names are mostly English file names, which sound like noise.
    text = re.sub(r"<a?:(\w+):\d+>", lambda m: f" {m[1]} " if re.search("[가-힣]", m[1]) else " ", text)
    text = re.sub(r"<(@&|@|#)!?(\d+)>", lambda m: f" {resolve(m[1], int(m[2]))} ", text)
    text = re.sub(r"</([^:>]+):\d+>", r" \1 ", text)
    text = re.sub(r"<t:\d+(?::\w)?>", " ", text)
    text = re.sub(r"@(everyone|here)\b", "모두", text)
    text = re.sub(r"^\s*(?:>{1,3}|#{1,3}|-#|[-*])\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"[*_`|\\]|~~", " ", text)
    text = re.sub("[ㄱ-ㅎㅏ-ㅣ]+", _say_jamo, text)
    text = re.sub(r"([^\d\s])\1{3,}", _shorten_run, text)
    text = " ".join(text.split())
    if not _speakable(text):
        return ""
    return text if len(text) <= MAX_TEXT else f"{text[:MAX_TEXT].rstrip()}, 이하 생략"


def spoken_name(display_name: str) -> str:
    letters = re.sub(r"[^\w\s]|_", " ", re.sub("[ㄱ-ㅎㅏ-ㅣ]+", _say_jamo, display_name))
    return " ".join(letters.split())[:MAX_NAME].strip() or "친구"


def _attachment_word(attachment: discord.Attachment) -> str:
    kind = (attachment.content_type or "").split("/")[0]
    return {"video": "영상", "audio": "소리 파일", "application": "파일", "text": "파일"}.get(kind, "사진")


def message_text(message: discord.Message) -> str:
    guild = message.guild

    def resolve(kind: str, id: int) -> str:
        if kind == "#":
            return "채널"  # its name may be hidden from somebody in the room
        if kind == "@&":
            role = guild.get_role(id)
            return spoken_name(role.name) if role else "역할"
        member = guild.get_member(id) or discord.utils.get(message.mentions, id=id)
        return spoken_name(member.display_name) if member else "친구"

    words = dict.fromkeys(_attachment_word(a) for a in message.attachments)
    return ", ".join(filter(None, [spoken_text(message.content, resolve), *words]))


# speech -----------------------------------------------------------------


@dataclass(frozen=True)
class Voice:
    name: str
    rate: str = "+0%"
    pitch: str = "+0Hz"


class Engine(Protocol):
    async def ready(self) -> bool: ...

    async def speak(self, text: str, voice: Voice) -> bytes:
        """An audio file in any format ffmpeg can read."""
        ...


class EdgeEngine:
    """Microsoft's online voices through the edge-tts package. Needs no key."""

    async def ready(self) -> bool:
        try:
            await asyncio.to_thread(importlib.import_module, "edge_tts")
        except ImportError:
            return False
        return shutil.which("ffmpeg") is not None

    async def speak(self, text: str, voice: Voice) -> bytes:
        import edge_tts

        speech = edge_tts.Communicate(text, voice.name, rate=voice.rate, pitch=voice.pitch)
        return b"".join([part["data"] async for part in speech.stream() if part["type"] == "audio"])


# reading ----------------------------------------------------------------


@dataclass(eq=False)
class Line:
    author_id: int
    name: str  # empty for a voice sample, which is said without a name
    text: str
    room_id: int  # the only room it may be heard in
    source: discord.TextChannel | None = None  # where it was written, unless in the room's chat
    script: str = ""
    audio: asyncio.Task[bytes | None] | None = field(default=None, repr=False)

    @property
    def speaker(self) -> int | None:
        return self.author_id if self.name else None

    def drop(self) -> None:
        if self.audio is not None:
            self.audio.cancel()


def people(room: discord.VoiceChannel) -> int:
    """How many humans are in the room. Members missing from the cache count as humans."""
    members = (room.guild.get_member(user_id) for user_id in room.voice_states)
    return sum(1 for m in members if m is None or not m.bot)


def _may_hear(line: Line, room: discord.VoiceChannel) -> bool:
    """Everyone in the room must be able to read the channel the message comes from."""
    if room.id != line.room_id:
        return False
    if line.source is None:
        return True
    if room.guild.unavailable:  # the list of who is in the room is empty then
        return False
    members = [room.guild.get_member(user_id) for user_id in room.voice_states]
    return all(m is not None and (m.bot or line.source.permissions_for(m).view_channel) for m in members)


class Reading:
    """The queue and the player for one voice connection."""

    def __init__(
        self,
        voice: discord.VoiceClient,
        engine: Engine,
        voice_of: Callable[[int], Voice],
        used: float,
    ) -> None:
        self.voice, self.engine, self.voice_of, self.used = voice, engine, voice_of, used
        self.guild = voice.guild
        self.card_channel_id: int = voice.channel.id
        self.message_id: int | None = None
        # The room where the notice about Microsoft stands. Nothing is read anywhere else.
        self.notified_room_id: int | None = None
        # While Discord is unreachable nobody knows who has joined, so nothing is said.
        self.held = False
        self.queue: deque[Line] = deque()
        self.task: asyncio.Task[None] | None = None
        self._added = asyncio.Event()
        self._current: Line | None = None
        self._last_speaker: int | None = None
        self._lost_at: float | None = None

    @property
    def room(self) -> discord.VoiceChannel | None:
        """Follows the bot when somebody moves it."""
        return self.voice.channel

    @property
    def registered(self) -> bool:
        """False once Discord removed the bot from voice, such as after a kick."""
        return self.guild.voice_client is self.voice

    def ending(self) -> str | None:
        """Why reading should stop now; None while all is well."""
        if self.voice.is_connected():
            self._lost_at = None
        elif self._lost_at is None:
            self._lost_at = time.time()
        lost = self._lost_at is not None and time.time() - self._lost_at >= RECONNECT_SECONDS
        if not self.registered or self.room is None or lost:
            return "gone"
        # During an outage Discord empties the list of who is in the room.
        if not self.guild.unavailable and not people(self.room):
            return "empty"
        return "idle" if time.time() - self.used >= IDLE_SECONDS else None

    @property
    def open(self) -> bool:
        """Whether messages may be read in the room the bot is in now."""
        return not self.held and self.room is not None and self.room.id == self.notified_room_id

    def _allowed(self, line: Line) -> bool:
        return self.open and _may_hear(line, self.room)

    def recheck(self) -> None:
        """Fall silent at once when the wrong people would hear what is waiting or playing."""
        for line in [waiting for waiting in self.queue if not self._allowed(waiting)]:
            self.queue.remove(line)
            line.drop()
        if self._current is not None and not self._allowed(self._current):
            self._current.drop()
            self.voice.stop()

    def hold(self) -> None:
        self.held = True
        self.recheck()

    def release(self) -> None:
        self.held, self._lost_at = False, None

    def add(self, line: Line) -> None:
        self.used = time.time()
        self.queue.append(line)
        if len(self.queue) > MAX_QUEUE:
            self.queue.popleft().drop()
        self._prepare_next()
        self._added.set()

    def clear(self) -> None:
        if self._current is not None:
            self._current.drop()
        while self.queue:
            self.queue.pop().drop()

    def _prepare_next(self) -> None:
        if self.queue and self._allowed(self.queue[0]):
            before = self._current.speaker if self._current else self._last_speaker
            self._prepare(self.queue[0], before)

    def _prepare(self, line: Line, before: int | None) -> None:
        """Start the synthesis, or restart it when the name must now be said or left out."""
        named = line.name and line.speaker != before
        script = f"{line.name}님, {line.text}" if named else line.text
        if line.audio is None or line.script != script:
            line.drop()
            line.script = script
            line.audio = asyncio.create_task(self._synthesize(script, self.voice_of(line.author_id)))

    async def _synthesize(self, text: str, voice: Voice) -> bytes | None:
        for _ in range(SYNTHESIS_TRIES):
            try:
                async with asyncio.timeout(SYNTHESIS_SECONDS):
                    return await self.engine.speak(text, voice) or None
            except Exception as exc:
                log.warning("speech failed: %s", type(exc).__name__)
        return None

    async def run(self) -> str:
        """Read until there is a reason to stop, and return it."""
        while True:
            reason = None if self.held else self.ending()
            if reason is not None:
                return reason
            if not self.queue:
                self._added.clear()
                try:
                    await asyncio.wait_for(self._added.wait(), CHECK_SECONDS)
                except TimeoutError:
                    pass
                continue
            line = self._current = self.queue.popleft()
            if self._allowed(line):
                self._prepare(line, self._last_speaker)
                self._prepare_next()
                await asyncio.wait({line.audio})  # recheck() may cancel it
                audio = None if line.audio.cancelled() else line.audio.result()
                if audio is not None and await self._play(line, audio):
                    self._last_speaker = line.speaker
            self._current = None
            self._prepare_next()

    async def _play(self, line: Line, audio: bytes) -> bool:
        while not self.voice.is_connected():  # Discord sometimes moves a call to another server
            if self.ending() is not None:
                return False
            await asyncio.sleep(1)
        if not self._allowed(line):
            return False
        done, loop = asyncio.Event(), asyncio.get_running_loop()
        errors: list[Exception] = []

        def after(error: Exception | None) -> None:  # called from the player's thread
            if error is not None:
                errors.append(error)
            loop.call_soon_threadsafe(done.set)

        source: discord.AudioSource | None = None
        try:
            source = discord.FFmpegOpusAudio(io.BytesIO(audio), pipe=True, bitrate=64)
            self.voice.play(source, after=after)
            give_up = time.monotonic() + PLAY_SECONDS
            while not done.is_set():
                try:
                    await asyncio.wait_for(done.wait(), CHECK_SECONDS)
                except TimeoutError:
                    if self.ending() is not None or time.monotonic() >= give_up:
                        return False
        except (discord.ClientException, OSError) as exc:
            log.warning("could not play: %s", exc)
            return False
        finally:
            if source is not None and not done.is_set():
                self.voice.stop()
                # stop() alone leaves the player's thread waiting for an ffmpeg that hangs.
                # In another thread, because cleaning up waits for the process to end.
                loop.run_in_executor(None, source.cleanup)
        if errors:
            log.warning("playback failed: %s", type(errors[0]).__name__)
        return not errors and self._allowed(line)


# cards ------------------------------------------------------------------

ENDINGS = {
    "asked": "다시 들으려면 음성방에서 `/읽어줘`를 써 주세요.",
    "idle": "10분 동안 새 글이 없어서 나왔어요. 다시 들으려면 `/읽어줘`를 써 주세요.",
    "empty": "모두 나가서 저도 나왔어요. 다음에 또 `/읽어줘`로 불러 주세요.",
    "gone": "음성방 연결이 끊겨서 멈췄어요. 다시 들으려면 `/읽어줘`를 써 주세요.",
    "moved": "다른 방으로 옮겨서 거기서 이어 읽어요.",
}


async def _nothing(_: discord.Interaction) -> None:
    """For cards that are only shown, such as previews."""


class ReadingCard(ui.Card):
    """Persistent: posted in the room's chat while reading is on."""

    def __init__(self, tts: TTS | None = None, channel: str | None = None) -> None:
        super().__init__()
        elsewhere = f"\n이 방에 있는 사람이 {channel}에 쓴 글도 읽어요." if channel else ""
        self.fill(
            "🔊 채팅을 읽어 드릴게요",
            f"이 방 채팅에 글을 쓰면 목소리로 읽어요.{elsewhere}",
            "읽지 않을 글은 앞에 점(.)을 찍어 주세요. 가린 글과 코드는 건너뛰어요.",
            color=ui.GOOD,
            rows=(
                discord.ui.ActionRow(
                    ui.Press("내 목소리", "tts:mine", tts.show_voice if tts else _nothing, emoji="🎙️"),
                    ui.Press("그만 읽기", "tts:stop", tts.stop if tts else _nothing, emoji="🔇"),
                ),
            ),
            footer="글을 목소리로 바꾸려고 마이크로소프트 음성 서비스로 보내요.",
        )


def ended_card(reason: str) -> ui.Card:
    return ui.card("🔇 읽어주기를 마쳤어요", ENDINGS[reason], color=ui.QUIET)


class Choice(discord.ui.Select[Any]):
    def __init__(self, tts: TTS | None, column: str, current: str, labels: dict[str, tuple[str, ...]]) -> None:
        super().__init__(
            custom_id=f"tts:{column}",
            options=[
                discord.SelectOption(
                    label=label[0],
                    description=label[1] if column == "voice" else None,
                    value=value,
                    default=value == current,
                )
                for value, label in labels.items()
            ],
        )
        self.tts, self.column = tts, column

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.tts is not None:
            await self.tts.choose(interaction, self.column, self.values[0])


class VoiceCard(ui.Card):
    """Persistent: shown privately to one member, who is known from the press itself."""

    def __init__(
        self, tts: TTS | None = None, voice: str = "sunhi", speed: str = "normal", can_try: bool = True
    ) -> None:
        super().__init__()
        rows = [
            discord.ui.ActionRow(Choice(tts, "voice", voice, VOICES)),
            discord.ui.ActionRow(Choice(tts, "speed", speed, SPEEDS)),
        ]
        hint = "읽어주는 방에 들어가면 여기서 미리 들어볼 수 있어요."
        if can_try:
            hint = "고른 다음 들어보기를 누르면 방에 있는 모두에게 들려요."
            rows.append(
                discord.ui.ActionRow(
                    ui.Press("들어보기", "tts:try", tts.try_voice if tts else _nothing, emoji="▶️")
                )
            )
        self.fill(
            "🎙️ 내 목소리",
            ui.facts(("목소리", VOICES[voice][0]), ("빠르기", SPEEDS[speed][0])),
            hint,
            rows=tuple(rows),
        )


def previews() -> dict[str, ui.Card]:
    return {
        "reading": ReadingCard(),
        "reading_with_channel": ReadingCard(channel="**#채팅방**"),
        **{f"ended_{reason}": ended_card(reason) for reason in ENDINGS},
        "voice": VoiceCard(voice="injoon_low", speed="faster"),
        "voice_outside": VoiceCard(can_try=False),
    }


# feature ----------------------------------------------------------------


def _room_of(user: discord.abc.User) -> discord.VoiceChannel | None:
    state = getattr(user, "voice", None)
    return state.channel if state else None


async def _defer(interaction: discord.Interaction) -> None:
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)


class TTS:
    def __init__(self, bot: VoiceBot, engine: Engine | None = None) -> None:
        self.bot = bot
        self.store = bot.store
        self.store.conn.executescript(SCHEMA)
        self.engine: Engine = engine or EdgeEngine()
        self._reading: Reading | None = None
        self._leaving: int | None = None  # the room being left because a member asked
        self._held = False  # between losing Discord and knowing again who is in voice
        self._starting: set[asyncio.Task[None]] = set()
        self._lock = asyncio.Lock()  # held while joining, leaving or moving

    def views(self) -> list[discord.ui.LayoutView]:
        return [ReadingCard(self), VoiceCard(self)]

    def is_on(self, channel_id: int) -> bool:
        reading = self._reading
        if reading is None or not reading.registered or reading.room is None:
            return False
        return reading.room.id == channel_id

    # stored state -------------------------------------------------------

    def channel_id(self) -> int | None:
        raw = self.store.get_setting(CHANNEL_KEY)
        return int(raw) if raw else None

    @staticmethod
    def _record(reading: Reading) -> dict[str, Any]:
        return {
            "channel": reading.card_channel_id,
            "message": reading.message_id,
            "used": reading.used,
        }

    def _save(self, reading: Reading) -> None:
        self.store.set_setting(READING_KEY, json.dumps(self._record(reading)))

    def _take_record(self) -> dict[str, Any] | None:
        raw = self.store.get_setting(READING_KEY)
        if raw:
            self.store.set_setting(READING_KEY, "")
        return json.loads(raw) if raw else None

    def choice(self, user_id: int) -> tuple[str, str]:
        """The member's voice and speed, or a stable default that differs between people."""
        row = self.store.conn.execute(
            "SELECT voice, speed FROM tts_voices WHERE user_id = ?", (user_id,)
        ).fetchone()
        voice, speed = row or (None, None)
        names = list(VOICES)
        # The low bits of an ID are nearly constant; the time in the high bits is not.
        return (
            voice if voice in VOICES else names[(user_id >> 22) % len(names)],
            speed if speed in SPEEDS else "normal",
        )

    def voice_of(self, user_id: int) -> Voice:
        voice, speed = self.choice(user_id)
        _, _, name, pitch = VOICES[voice]
        return Voice(name, SPEEDS[speed][1], pitch)

    # joining and leaving; the callers hold the lock ----------------------

    async def _join(self, room: discord.VoiceChannel, used: float) -> Reading:
        access = room.permissions_for(room.guild.me)
        if not (access.view_channel and access.connect and access.speak):
            raise ui.Refusal("이 방에 들어가 말할 권한이 없어요. 관리자에게 알려 주세요.")
        if not access.send_messages:
            raise ui.Refusal("이 방 채팅에 안내를 올릴 권한이 없어서 읽을 수 없어요. 관리자에게 알려 주세요.")
        if room.type is discord.ChannelType.stage_voice:
            raise ui.Refusal("스테이지에서는 읽어 드릴 수 없어요. 일반 음성방에서 불러 주세요.")
        if room.user_limit and len(room.voice_states) >= room.user_limit and not access.move_members:
            raise ui.Refusal("방이 꽉 차서 들어갈 자리가 없어요. 인원 제한을 한 자리 늘려 주세요.")
        if not await self.engine.ready():
            log.error("edge-tts or ffmpeg is not installed")
            raise ui.Refusal("읽어주기가 아직 준비되지 않았어요. 관리자에게 알려 주세요.")
        try:
            if room.guild.voice_client is not None:  # left over from a failed connection
                await room.guild.voice_client.disconnect(force=True)
            voice = await room.connect(timeout=CONNECT_SECONDS, self_deaf=True)
        except (*NETWORK_ERRORS, RuntimeError) as exc:
            log.warning("could not join voice: %s", exc or type(exc).__name__)
            raise ui.Refusal("음성방에 들어가지 못했어요. 잠시 뒤 다시 불러 주세요.") from exc
        reading = Reading(voice, self.engine, self.voice_of, used)
        reading.held = self._held
        self._reading = reading
        reading.task = asyncio.create_task(self._run(reading))
        return reading

    async def _run(self, reading: Reading) -> None:
        while True:
            try:
                reason = await reading.run()
            except Exception:
                log.exception("reading failed")
                reason = "gone"
            if self.bot.is_closed():
                return  # keep the record, so that reading goes on after the restart
            async with self._lock:
                if self._reading is not reading:
                    return
                if reading.held:
                    continue  # on_reconnect() decides
                # Somebody may have come back or written while this waited for the lock.
                if reason == "gone" or reading.ending() is not None:
                    await self._close(reading, reason)
                    return

    async def _close(self, reading: Reading, reason: str) -> None:
        self._leaving = reading.room.id if reason == "asked" and reading.room else None
        self._reading = None
        try:
            await self._leave(reading, reason)
        finally:
            self._leaving = None

    async def _leave(self, reading: Reading, reason: str) -> None:
        self._take_record()
        await self._hang_up(reading)
        await self._finish_card(reading.card_channel_id, reading.message_id, reason)

    def _is_new_session(self, reading: Reading) -> bool:
        """Whether discord.py has rebuilt everything since. Resuming keeps the same objects."""
        channel = self.bot.get_channel(reading.card_channel_id)
        return channel is not None and channel.guild is not reading.guild

    async def _hang_up(self, reading: Reading) -> None:
        if reading.task is not None and reading.task is not asyncio.current_task():
            reading.task.cancel()
            await asyncio.gather(reading.task, return_exceptions=True)
        reading.clear()
        # Discord starting a new session makes discord.py forget the connection, but its own
        # attempts to reconnect go on and would end the next connection. A replacement must
        # be left alone: disconnecting twice would remove it.
        forgotten = reading.guild.voice_client is None and (
            reading.voice.is_connected() or self._is_new_session(reading)
        )
        if reading.registered or forgotten:
            try:
                await reading.voice.disconnect(force=True)
            except Exception:
                log.warning("could not leave voice", exc_info=True)

    async def _finish_card(self, channel_id: int, message_id: int | None, reason: str) -> None:
        channel = self.bot.get_channel(channel_id)
        if channel is None or message_id is None:
            return
        message = channel.get_partial_message(message_id)
        try:
            await ui.within(REQUEST_SECONDS, ui.redraw(message, ended_card(reason)))
        except NETWORK_ERRORS as exc:
            log.warning("could not finish the reading card: %s", exc or type(exc).__name__)

    def _reading_card(self) -> ReadingCard:
        channel_id = self.channel_id()
        return ReadingCard(self, f"<#{channel_id}>" if channel_id else None)

    async def _post_card(self, reading: Reading, room: discord.VoiceChannel) -> bool:
        """Reading starts only once this notice stands. False when it could not be posted."""

        async def keep(message: discord.Message) -> None:
            if self._reading is reading and reading.card_channel_id == room.id:
                reading.message_id = message.id
                reading.notified_room_id = room.id
                self._save(reading)
            else:  # it arrived after reading ended or moved on
                await self._finish_card(room.id, message.id, "asked")

        reading.card_channel_id, reading.message_id = room.id, None
        self._save(reading)
        try:
            await keep(await ui.within(REQUEST_SECONDS, ui.post(room, self._reading_card()), late=keep))
        except NETWORK_ERRORS as exc:
            log.warning("could not post the reading card: %s", exc or type(exc).__name__)
            return False
        return True

    async def _refresh_card(self, reading: Reading, room: discord.VoiceChannel) -> bool:
        """Bring the notice up to date, which also shows whether it still stands."""
        if reading.message_id is None or reading.card_channel_id != room.id:
            return False
        message = room.get_partial_message(reading.message_id)
        try:
            if not await ui.within(REQUEST_SECONDS, ui.redraw(message, self._reading_card())):
                return False
        except NETWORK_ERRORS as exc:
            log.warning("could not refresh the reading card: %s", exc or type(exc).__name__)
            return False
        reading.notified_room_id = room.id
        self._save(reading)
        return True

    async def _notify(self, reading: Reading) -> None:
        """Make sure a valid notice stands in the room the bot is in, or leave."""
        room, old = reading.room, (reading.card_channel_id, reading.message_id)
        if await self._refresh_card(reading, room):
            return
        posted = await self._post_card(reading, room)
        if not posted:
            await self._close(reading, "gone")
        if old[0] != room.id:
            await self._finish_card(*old, "moved" if posted else "gone")

    async def _check(self, reading: Reading) -> None:
        if self.bot.is_closed() or reading.held:
            return  # shutting down also leaves the room, but the record must stay
        reason = reading.ending()
        if reason is not None:
            await self._close(reading, reason)
        elif reading.room.id != reading.notified_room_id:
            await self._notify(reading)

    # what members do ----------------------------------------------------

    async def toggle(self, interaction: discord.Interaction) -> None:
        """Start or stop reading in the caller's room. Answers the caller in every case."""
        try:
            await ui.reply(interaction, await self._toggle(interaction))
        except Exception as error:
            await ui.report(interaction, error)

    async def _toggle(self, interaction: discord.Interaction) -> str:
        room = _room_of(interaction.user)
        if room is None:
            raise ui.Refusal("음성방에 먼저 들어간 다음 불러 주세요.")
        # Decided at the press: of two people pressing together, the second must not undo it.
        stopping = self.is_on(room.id) or self._leaving == room.id
        await _defer(interaction)
        async with self._lock:
            room = _room_of(interaction.user)
            if room is None:
                raise ui.Refusal("음성방에 먼저 들어간 다음 불러 주세요.")
            if stopping:
                if not self.is_on(room.id):
                    return "이미 멈췄어요."
                await self._close(self._reading, "asked")
                return "읽어주기를 멈췄어요."
            if self.is_on(room.id):
                return "이미 읽고 있어요. 이 방 채팅에 글을 써 보세요."
            if self._reading is not None:
                reason = self._reading.ending()
                if reason is None:
                    raise ui.Refusal(
                        f"지금은 {self._reading.room.mention}에서 읽고 있어요. 거기서 끝나면 다시 불러 주세요."
                    )
                await self._close(self._reading, reason)
            await self._start(room)
        return "읽어주기를 켰어요. 이 방 채팅에 글을 쓰면 읽어 드려요."

    async def _start(self, room: discord.VoiceChannel) -> None:
        """The caller holds the lock."""
        await self._forget_old_card()
        reading = await self._join(room, time.time())
        if not await self._post_card(reading, reading.room or room):
            await self._close(reading, "gone")
            raise ui.Refusal("방 채팅에 안내를 올리지 못해서 읽지 않았어요. 잠시 뒤 다시 불러 주세요.")

    async def _start_by_message(self, message: discord.Message) -> None:
        """Writing in the reading channel is enough to be read. Messages written while the
        bot is joining wait here for the lock, in order."""
        try:
            async with self._lock:
                room = _room_of(message.author)
                if room is None or self._held or self.bot.is_closed():
                    return
                if self._reading is not None and self._reading.ending() is not None:
                    await self._close(self._reading, self._reading.ending() or "gone")
                if self._reading is None:
                    line = Line(message.author.id, "", "", room.id, message.channel)
                    if not _may_hear(line, room):
                        return
                    await self._start(room)
            self._read(message)
        except ui.Refusal as refusal:
            try:
                await message.reply(str(refusal), delete_after=20, allowed_mentions=ui.NO_MENTIONS)
            except NETWORK_ERRORS as exc:
                log.warning("could not explain why reading did not start: %s", exc)
        except Exception:
            log.exception("could not start reading")

    async def _forget_old_card(self) -> None:
        record = self._take_record()
        if record is not None:
            await self._finish_card(record["channel"], record["message"], "gone")

    async def stop(self, interaction: discord.Interaction) -> None:
        await _defer(interaction)
        async with self._lock:
            reading = self._reading
            if reading is None or reading.room is None:
                raise ui.Refusal("지금은 읽고 있지 않아요.")
            if interaction.user.id not in reading.room.voice_states:
                raise ui.Refusal("같은 음성방에 있는 사람만 멈출 수 있어요.")
            await self._close(reading, "asked")
        await ui.reply(interaction, "읽어주기를 멈췄어요.")

    def _voice_card(self, user_id: int) -> VoiceCard:
        room = self._reading.room if self._reading else None
        voice, speed = self.choice(user_id)
        card = VoiceCard(self, voice, speed, can_try=room is not None and user_id in room.voice_states)
        card.stop()  # the registered copy answers the presses; this one need not stay in memory
        return card

    async def show_voice(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(view=self._voice_card(interaction.user.id), ephemeral=True)

    async def choose(self, interaction: discord.Interaction, column: str, value: str) -> None:
        known = {"voice": VOICES, "speed": SPEEDS}[column]
        if value not in known:
            raise ui.Refusal("이제 없는 목소리예요. `/목소리`를 다시 열어 주세요.")
        self.store.conn.execute(
            f"INSERT INTO tts_voices (user_id, {column}) VALUES (?, ?)"
            f" ON CONFLICT(user_id) DO UPDATE SET {column} = excluded.{column}",
            (interaction.user.id, value),
        )
        await interaction.response.edit_message(view=self._voice_card(interaction.user.id))

    async def try_voice(self, interaction: discord.Interaction) -> None:
        reading, user_id = self._reading, interaction.user.id
        if reading is None or reading.room is None or user_id not in reading.room.voice_states:
            raise ui.Refusal("읽어주는 방에 들어가 있을 때 들어볼 수 있어요.")
        if not reading.open:
            raise ui.Refusal("읽을 준비를 하고 있어요. 잠시 뒤 다시 눌러 주세요.")
        if any(line.author_id == user_id and not line.name for line in reading.queue):
            raise ui.Refusal("곧 들려 드릴게요. 앞의 글을 먼저 읽고 있어요.")
        reading.add(Line(user_id, "", SAMPLE, reading.room.id))
        await interaction.response.defer()

    # events -------------------------------------------------------------

    def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot or message.webhook_id is not None:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        if message.channel.id == self.channel_id() and (self._reading is None or self._lock.locked()):
            if message_text(message) and not message.content.lstrip().startswith((".", "/")):
                if _room_of(message.author) is not None:
                    task = asyncio.create_task(self._start_by_message(message))
                    self._starting.add(task)
                    task.add_done_callback(self._starting.discard)
            return
        self._read(message)

    def _read(self, message: discord.Message) -> None:
        reading = self._reading
        if reading is None or not reading.open:
            return
        channel, room = message.channel, reading.room
        in_room_chat = channel.id == room.id
        if not in_room_chat and (channel.id != self.channel_id() or message.author.id not in room.voice_states):
            return
        if {channel.id, getattr(channel, "parent_id", None)} & self.bot.tickets.all().keys():
            return  # inquiries stay between the member and the administrators
        if message.content.lstrip().startswith((".", "/")):
            return
        text = message_text(message)
        name = spoken_name(message.author.display_name)
        line = Line(message.author.id, name, text, room.id, None if in_room_chat else channel)
        if text and _may_hear(line, room):
            reading.add(line)

    async def on_voice(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        """Also call this for the bot itself, so that it notices being moved at once."""
        if before.channel == after.channel or (self._reading is None and not self._lock.locked()):
            return
        if self._reading is not None:
            self._reading.recheck()  # before waiting for the lock: somebody may be listening
        async with self._lock:
            if self._reading is not None:
                await self._check(self._reading)

    def on_disconnect(self) -> None:
        """Call when the gateway is lost or the guild becomes unavailable. The voice
        connection may live on, but who listens to it is no longer known."""
        self._held = True
        if self._reading is not None:
            self._reading.hold()

    async def on_reconnect(self, guild: discord.Guild) -> None:
        """Call once the voice states are fresh again; more than once does no harm."""
        if guild.unavailable:
            return
        self._held = False
        async with self._lock:
            reading = self._reading
            if reading is None or self._held:  # lost again while waiting
                return
            if reading.registered or guild is reading.guild:
                room = reading.room
                if room is not None and guild.me.id not in room.voice_states:
                    # Moved during the outage, which the voice connection was not told.
                    await self._close(reading, "gone")
                    return
                reading.release()
                await self._check(reading)
                return
            # A new session: Discord has taken the bot out of the room.
            self._reading = None
            self._take_record()
            await self._hang_up(reading)
            await self._resume(guild, self._record(reading))

    async def on_message_delete(self, channel_id: int, message_id: int) -> None:
        """Call for every deleted message, cached or not. Reading needs its notice."""
        if self._is_notice(channel_id, message_id):
            self._reading.notified_room_id = None
            self._reading.recheck()
        elif not self._lock.locked():  # otherwise the notice may just be on its way
            return
        async with self._lock:
            if self._is_notice(channel_id, message_id):
                self._reading.message_id = self._reading.notified_room_id = None
                self._reading.recheck()
                self._save(self._reading)
                await self._check(self._reading)

    def _is_notice(self, channel_id: int, message_id: int) -> bool:
        reading = self._reading
        return reading is not None and (reading.card_channel_id, reading.message_id) == (channel_id, message_id)

    async def tick(self, guild: discord.Guild) -> None:
        if guild.unavailable or self._held:
            return
        async with self._lock:
            if self._reading is not None:
                await self._check(self._reading)
                if self._reading is not None:
                    self._save(self._reading)
                return
            record = self._take_record()
            if record is not None:
                await self._resume(guild, record)

    async def _resume(self, guild: discord.Guild, record: dict[str, Any]) -> None:
        """Go back to the room after a restart, unless everyone left or it was long ago."""
        room = guild.get_channel(record["channel"])
        if room is not None and people(room) and time.time() - record["used"] < IDLE_SECONDS:
            try:
                reading = await self._join(room, record["used"])
            except ui.Refusal as exc:
                log.warning("could not go back to the room: %s", exc)
            else:
                reading.message_id = record["message"]
                self._save(reading)
                if reading.room is not None:  # otherwise reading ends by itself
                    await self._notify(reading)  # the notice may have been deleted meanwhile
                return
        await self._finish_card(record["channel"], record["message"], "gone")

    # commands -----------------------------------------------------------

    async def set_channel(self, interaction: discord.Interaction, channel: discord.TextChannel | None) -> None:
        await _defer(interaction)
        if channel is None:
            self.store.set_setting(CHANNEL_KEY, "")
            await self._source_changed()
            await ui.reply(interaction, "이제 음성방 채팅에 쓴 글만 읽어요.")
            return
        if not channel.permissions_for(channel.guild.me).view_channel:
            raise ui.Refusal(f"{channel.mention} 채널이 저에게 안 보여요. 채널 권한에서 봇에게 채널 보기를 켜 주세요.")
        self.store.set_setting(CHANNEL_KEY, str(channel.id))
        await self._source_changed()
        await ui.reply(
            interaction,
            f"음성방에 있는 사람이 {channel.mention}에 글을 쓰면 저절로 읽기 시작해요.\n"
            "그 채널을 못 보는 사람이 방에 있으면 읽지 않아요.",
        )

    async def _source_changed(self) -> None:
        """The notice names the channel, so reading pauses until it is right again."""
        if self._reading is not None:
            self._reading.notified_room_id = None
            self._reading.recheck()
        async with self._lock:
            if self._reading is not None:
                self._reading.notified_room_id = None
                await self._check(self._reading)

    def commands(self) -> list[app_commands.Command | app_commands.Group]:
        @app_commands.command(name="읽어줘", description="지금 있는 음성방에서 채팅 읽어주기를 켜고 꺼요")
        @app_commands.guild_only()
        async def read_command(interaction: discord.Interaction) -> None:
            await self.toggle(interaction)

        @app_commands.command(name="목소리", description="내 글을 읽어줄 목소리와 빠르기를 골라요")
        @app_commands.guild_only()
        async def voice_command(interaction: discord.Interaction) -> None:
            try:
                await self.show_voice(interaction)
            except Exception as error:
                await ui.report(interaction, error)

        settings = app_commands.Group(
            name="읽기설정",
            description="채팅 읽어주기 설정",
            guild_only=True,
            default_permissions=discord.Permissions(manage_guild=True),
        )

        @settings.command(name="채널", description="음성방 채팅 말고 함께 읽을 채널 (비우면 해제)")
        @app_commands.rename(channel="채널")
        async def channel_command(
            interaction: discord.Interaction, channel: discord.TextChannel | None = None
        ) -> None:
            try:
                await self.set_channel(interaction, channel)
            except Exception as error:
                await ui.report(interaction, error)

        return [read_command, voice_command, settings]
