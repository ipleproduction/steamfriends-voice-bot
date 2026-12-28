"""Anonymous chat: text from a form, or typed into the channel, posted by the bot under a
nickname of the day.

A typed message is deleted and posted again through a webhook. It is visible under the
writer's name for a moment, which the panel says.

Who wrote a post is never stored or logged. What stays in memory is a random key, thrown
away every day, and for a few seconds the IDs of people who have just posted.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import logging
import re
import secrets
import time
from collections import deque
from datetime import date, datetime
from pathlib import PurePath
from typing import TYPE_CHECKING

import aiohttp
import discord
from discord import app_commands

from . import ui
from .config import KST

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.anon")

# JSON {channel ID: when typed messages there began to be converted, or null for the button only}
CHANNELS_KEY = "anon_channels"
OLD_CHANNEL_KEY = "anon_channel_id"  # the only channel, before there could be several
MAX_LENGTH = 1000
QUOTE_LENGTH = 60
WAIT_SECONDS = 20
REQUEST_SECONDS = 8
CATCH_UP = 50  # messages looked through after a restart
MESSAGE_LIMIT = 2000
AVATAR_URL = "https://cdn.jsdelivr.net/gh/jdecked/twemoji@15.1.0/assets/72x72/{}.png"
WEBHOOK_NAME = "익명 이야기"
BODY_ID = 700  # component ID of the text, to find it again when somebody replies

ADJECTIVES = (
    "졸린 배고픈 신난 수줍은 용감한 느긋한 엉뚱한 다정한 씩씩한 조용한 "
    "반짝이는 폭신한 동그란 재빠른 똑똑한 심심한 궁금한 행복한 당당한 상냥한 "
    "포근한 날쌘 든든한 귀여운 멋진 웃긴 침착한 부지런한 게으른 화려한 "
    "소심한 명랑한 엄격한 순수한 노래하는 춤추는 꿈꾸는 여행하는 산책하는 하품하는"
).split()
ANIMALS = {
    "여우": "🦊", "곰": "🐻", "판다": "🐼", "토끼": "🐰", "고양이": "🐱", "강아지": "🐶",
    "호랑이": "🐯", "사자": "🦁", "코알라": "🐨", "개구리": "🐸", "원숭이": "🐵", "펭귄": "🐧",
    "병아리": "🐤", "오리": "🦆", "부엉이": "🦉", "독수리": "🦅", "늑대": "🐺", "멧돼지": "🐗",
    "유니콘": "🦄", "꿀벌": "🐝", "나비": "🦋", "달팽이": "🐌", "거북이": "🐢", "문어": "🐙",
    "오징어": "🦑", "새우": "🦐", "돌고래": "🐬", "고래": "🐳", "상어": "🦈", "악어": "🐊",
    "얼룩말": "🦓", "코끼리": "🐘", "기린": "🦒", "캥거루": "🦘", "나무늘보": "🦥", "수달": "🦦",
    "고슴도치": "🦔", "다람쥐": "🐿️", "너구리": "🦝", "앵무새": "🦜",
}  # fmt: skip


async def erase(messages: list[discord.Message]) -> None:
    """Delete messages without a trace of who wrote them. Discord's audit log names the
    writer of a single deleted message but only counts a bulk deletion, which needs two IDs.
    IDs that do not exist are allowed."""
    ids = [discord.Object(m.id) for m in messages[:99]]
    await messages[0].channel.delete_messages([*ids, discord.Object(ids[-1].id + 1)], reason="익명 채널")


def avatar_url(emoji: str) -> str:
    return AVATAR_URL.format("-".join(f"{ord(c):x}" for c in emoji if c != "\ufe0f"))


def safe_text(text: str) -> str:
    """Disarmed like ui.plain, but keeping the writer's line breaks."""
    lines = [ui.plain(line, MAX_LENGTH) for line in text.strip().splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


async def _nothing(_: discord.Interaction) -> None:
    """For cards that are only shown, such as previews."""


def _write_button(anon: Anon | None) -> ui.Press:
    return ui.Press(
        "익명 글쓰기",
        "anon:write",
        anon.open_form if anon else _nothing,
        emoji="✍️",
        style=discord.ButtonStyle.primary,
    )


class PanelCard(ui.Card):
    """Persistent, like the card below."""

    def __init__(self, anon: Anon | None = None, *, typed: bool = False) -> None:
        super().__init__()
        how = "그냥 채팅하거나 버튼을 눌러 글을 쓰면" if typed else "버튼을 눌러 글을 쓰면"
        self.fill(
            "🎭 익명으로 이야기해요",
            f"{how} 별명으로 올라가요.\n별명은 하루 동안 같고, 날이 바뀌면 새로 정해져요.",
            "채팅은 바뀌기 전에 잠깐 이름이 보이고, 휴대폰 알림에도 이름이 뜰 수 있어요.\n"
            "꼭 숨기고 싶은 글은 **버튼**으로 써 주세요." if typed else "",
            "누가 썼는지는 저장하지 않아서 관리자도 찾아볼 수 없어요.",
            rows=(discord.ui.ActionRow(_write_button(anon)),),
            footer="관리자가 글을 지울 수는 있어요.",
        )


class PostCard(ui.Card):
    def __init__(self, anon: Anon | None = None, nickname: str = "", text: str = "", quote: str = "") -> None:
        super().__init__()
        self.fill(
            nickname or "익명",
            f"> {quote}" if quote else "",
            discord.ui.TextDisplay(safe_text(text) or "-", id=BODY_ID),
            color=ui.QUIET,
            rows=(
                discord.ui.ActionRow(
                    ui.Press("답글", "anon:reply", anon.open_reply if anon else _nothing, emoji="💬"),
                    _write_button(anon),
                ),
            ),
        )


def quote_of(message: discord.Message) -> str:
    """'🦊 졸린 여우: first line' for a post, as safe text; empty when it is not a post."""
    if message.webhook_id is not None and not message.components:
        lines = [line for line in message.content.splitlines() if not line.startswith("-# ")]
        return f"{ui.plain(message.author.name, 40)}: {ui.plain(lines[0] if lines else '사진', QUOTE_LENGTH)}"
    texts = [
        part
        for box in message.components
        if isinstance(box, discord.Container)
        for part in box.children
        if isinstance(part, discord.TextDisplay)
    ]
    body = discord.utils.get(texts, id=BODY_ID)
    if body is None:
        return ""
    nickname = texts[0].content.splitlines()[0].removeprefix("### ")
    # Undo the escaping first, so that shortening cannot cut an escape in two.
    first = re.sub(r"\\([^\w\s]|_)", r"\1", body.content.splitlines()[0])
    return f"{nickname}: {ui.plain(first, QUOTE_LENGTH)}"


class PostForm(ui.Form):
    def __init__(self, anon: Anon, quote: str = "") -> None:
        super().__init__(title="익명 답글" if quote else "익명 글쓰기")
        self.anon, self.quote = anon, quote
        self.add_item(
            discord.ui.TextDisplay(
                "누가 썼는지는 저장하지도 기록하지도 않아요. 관리자를 포함해 누구도 찾아볼 수 없어요.\n"
                "관리자가 글을 지울 수는 있어요."
            )
        )
        self.text: discord.ui.TextInput = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=MAX_LENGTH
        )
        self.add_item(discord.ui.Label(text="내용", component=self.text))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.anon.submit(interaction, self.text.value, self.quote)


def previews() -> dict[str, ui.Card]:
    return {
        "panel": PanelCard(),
        "typed": PanelCard(typed=True),
        "post": PostCard(None, "🦊 졸린 여우", "오늘 밤에 협동 게임 할 사람 있어요?\n저는 아홉 시부터 돼요!"),
        "reply": PostCard(
            None, "🐻 배고픈 곰", "저요! 저녁 먹고 바로 갈게요.", "🦊 졸린 여우: 오늘 밤에 협동 게임 할 사람 있어요?"
        ),
        "longest": PostCard(
            None,
            "🦔 반짝이는 고슴도치",
            ("요즘 다 같이 노는 날이 많아져서 정말 좋아요. " * 40)[:MAX_LENGTH],
            "🐿️ 산책하는 다람쥐: " + ui.plain("다음 모임은 언제가 좋을지 다들 편하게 말해 주세요. " * 4, QUOTE_LENGTH),
        ),
    }


class Anon:
    def __init__(self, bot: VoiceBot) -> None:
        self.bot = bot
        self.store = bot.store
        self._day: date | None = None
        self._key = b""
        self._waiting: dict[int, float] = {}  # user ID: when they may post again
        self._seen: deque[int] = deque(maxlen=200)  # message IDs, handled or being handled
        self._turn = asyncio.Lock()  # keeps a conversation in order
        self._webhooks: dict[int, discord.Webhook] = {}
        old = self.store.get_setting(OLD_CHANNEL_KEY)
        if old and self.store.get_setting(CHANNELS_KEY) is None:
            self._save({int(old): None})
        self.caught_up = False  # main clears it when messages may have been missed

    def views(self) -> list[discord.ui.LayoutView]:
        return [PanelCard(self), PostCard(self)]

    def _drop_old_key(self) -> None:
        """Without the old key nobody can work out who had which nickname yesterday."""
        today = datetime.fromtimestamp(time.time(), KST).date()
        if today != self._day:
            self._day, self._key = today, secrets.token_bytes(32)

    def nickname(self, user_id: int, channel_id: int) -> str:
        """Different in every channel, so that posts cannot be connected across them."""
        self._drop_old_key()
        digest = hmac.new(self._key, f"{user_id}:{channel_id}".encode(), hashlib.sha256).digest()
        number = int.from_bytes(digest[:8])
        animal = list(ANIMALS)[number % len(ANIMALS)]
        adjective = ADJECTIVES[number // len(ANIMALS) % len(ADJECTIVES)]
        return f"{ANIMALS[animal]} {adjective} {animal}"

    # posting ------------------------------------------------------------

    def _check_channel(self, interaction: discord.Interaction) -> None:
        """Old cards stay in channels the feature has moved away from."""
        if interaction.channel_id not in self.channels():
            raise ui.Refusal("이 채널에서는 이제 익명 글을 받지 않아요.")

    def _check_wait(self, user_id: int) -> None:
        left = self._waiting.get(user_id, 0) - time.monotonic()
        if left > 0:
            raise ui.Refusal(f"{int(left) + 1}초 뒤에 다시 쓸 수 있어요.")

    async def open_form(self, interaction: discord.Interaction) -> None:
        self._check_channel(interaction)
        self._check_wait(interaction.user.id)
        await interaction.response.send_modal(PostForm(self))

    async def open_reply(self, interaction: discord.Interaction) -> None:
        self._check_channel(interaction)
        self._check_wait(interaction.user.id)
        await interaction.response.send_modal(PostForm(self, quote_of(interaction.message)))

    async def submit(self, interaction: discord.Interaction, text: str, quote: str) -> None:
        self._check_channel(interaction)
        if not any(c.isprintable() and not c.isspace() for c in text):
            raise ui.Refusal("내용을 적어 주세요.")
        user_id = interaction.user.id
        self._check_wait(user_id)
        self._waiting[user_id] = time.monotonic() + WAIT_SECONDS
        # Forgotten by itself: times next to IDs would show who wrote what.
        forget = asyncio.get_running_loop().call_later(WAIT_SECONDS, self._waiting.pop, user_id, None)
        await interaction.response.defer(ephemeral=True)
        nickname = self.nickname(user_id, interaction.channel_id)
        # Sent to the channel, not as an answer: Discord shows who caused an answer.
        try:
            await ui.within(
                REQUEST_SECONDS, ui.post(interaction.channel, PostCard(self, nickname, text, quote))
            )
        except TimeoutError:
            await ui.reply(interaction, "디스코드가 느려요. 글은 조금 뒤에 올라가니 다시 쓰지 않아도 돼요.")
            return
        except (discord.DiscordException, aiohttp.ClientError, OSError) as exc:
            log.warning("could not post: %s", type(exc).__name__)
            forget.cancel()
            self._waiting.pop(user_id, None)
            raise ui.Refusal("글을 올리지 못했어요. 잠시 뒤 다시 써 주세요.") from None
        await ui.reply(interaction, f"**{nickname}** 이름으로 올렸어요.")

    # typed messages -----------------------------------------------------

    def channels(self) -> dict[int, float | None]:
        raw = self.store.get_setting(CHANNELS_KEY)
        return {int(k): v for k, v in json.loads(raw).items()} if raw else {}

    def _save(self, channels: dict[int, float | None]) -> None:
        self.store.set_setting(CHANNELS_KEY, json.dumps(channels))

    def on_channel_delete(self, channel_id: int) -> None:
        channels = self.channels()
        if channel_id in channels:
            del channels[channel_id]
            self._save(channels)
            self._webhooks.pop(channel_id, None)

    async def on_message(self, message: discord.Message) -> None:
        since = self.channels().get(message.channel.id)
        if (
            since is None
            or message.author.bot
            or message.webhook_id is not None
            or message.type not in (discord.MessageType.default, discord.MessageType.reply)
            or message.created_at.timestamp() < since
            or message.id in self._seen
        ):
            return
        self._seen.append(message.id)
        name = self.nickname(message.author.id, message.channel.id)
        text, files = await self._contents(message)
        try:
            await erase([message])
        except discord.NotFound:
            return  # the writer took it back
        except discord.DiscordException as exc:
            # Posting it anyway would show who the nickname belongs to.
            log.warning("could not delete a typed message: %s", type(exc).__name__)
            return
        if not text and not files:
            await message.channel.send("이 글은 익명으로 올릴 수 없어서 지웠어요.", delete_after=10)
            return
        async with self._turn:
            sent = await self._speak(message.channel, name, text, files)
        if not sent:
            await self._give_back(message.author, text)

    async def _contents(self, message: discord.Message) -> tuple[str, list[tuple[bytes, str, bool]]]:
        """The text, and files as (data, neutral name, spoiler)."""
        lines = [message.content or "".join(s.content for s in message.message_snapshots[:1])]
        lines += [sticker.url for sticker in message.stickers]
        text = "\n".join(line for line in lines if line)
        target = message.reference.resolved if message.reference else None
        if isinstance(target, discord.Message) and (quote := quote_of(target)):
            text = f"-# ↪ {quote}\n{text}"
        files = []
        for number, attachment in enumerate(message.attachments, 1):
            try:
                data = await asyncio.wait_for(attachment.read(), REQUEST_SECONDS)
            except (discord.DiscordException, aiohttp.ClientError, OSError, TimeoutError):
                text += "\n-# 올리지 못한 파일이 있어요."
                continue
            # File names can give the writer away.
            name = f"file{number}{PurePath(attachment.filename).suffix[:10]}"
            files.append((data, name, attachment.is_spoiler()))
        return text.strip(), files

    async def _speak(
        self,
        channel: discord.TextChannel,
        nickname: str,
        text: str,
        files: list[tuple[bytes, str, bool]],
    ) -> bool:
        emoji, _, name = nickname.partition(" ")
        parts = [text[i : i + MESSAGE_LIMIT] for i in range(0, len(text), MESSAGE_LIMIT)] or [""]
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            for attempt in range(2):
                try:
                    hook = await self._hook(channel)
                    await hook.send(
                        part,
                        username=name,
                        avatar_url=avatar_url(emoji),
                        allowed_mentions=ui.NO_MENTIONS,
                        files=[discord.File(io.BytesIO(d), n, spoiler=s) for d, n, s in files]
                        if last
                        else [],
                        wait=True,
                    )
                    break
                except (discord.DiscordException, aiohttp.ClientError, OSError) as exc:
                    log.warning("could not post through the webhook: %s", type(exc).__name__)
                    self._webhooks.pop(channel.id, None)  # deleted, perhaps
                    if attempt:
                        return False
        return True

    async def _hook(self, channel: discord.TextChannel) -> discord.Webhook:
        if channel.id not in self._webhooks:
            mine = [h for h in await channel.webhooks() if h.token and h.user == channel.guild.me]
            self._webhooks[channel.id] = (
                mine[0] if mine else await channel.create_webhook(name=WEBHOOK_NAME)
            )
        return self._webhooks[channel.id]

    async def _give_back(self, author: discord.abc.User, text: str) -> None:
        try:
            await author.send(ui.clip(f"익명 글을 올리지 못했어요. 쓰신 글을 돌려드려요.\n\n{text}", 2000))
        except discord.DiscordException:
            log.warning("could not return a typed message")

    async def _catch_up(self, guild: discord.Guild) -> None:
        for channel_id, since in self.channels().items():
            channel = guild.get_channel(channel_id)
            if since is None or channel is None:
                continue
            for message in reversed([m async for m in channel.history(limit=CATCH_UP)]):
                await self.on_message(message)

    async def tick(self, guild: discord.Guild) -> None:
        self._drop_old_key()
        if not self.caught_up:
            self.caught_up = True
            await self._catch_up(guild)

    # commands -----------------------------------------------------------

    async def set_typed(
        self, interaction: discord.Interaction, channel: discord.TextChannel, on: bool
    ) -> None:
        channels = self.channels()
        if not on:
            channels[channel.id] = None
            self._save(channels)
            await ui.reply(interaction, f"{channel.mention}에서는 이제 버튼으로 쓴 글만 익명이에요.")
            return
        access = channel.permissions_for(channel.guild.me)
        needed = {
            "채널 보기": access.view_channel,
            "메시지 관리": access.manage_messages,
            "웹후크 관리하기": access.manage_webhooks,
            "메시지 기록 보기": access.read_message_history,
        }
        if missing := [label for label, ok in needed.items() if not ok]:
            raise ui.Refusal(f"{channel.mention}에서 봇에게 권한이 필요해요: {', '.join(missing)}")
        await interaction.response.defer(ephemeral=True)
        await self._hook(channel)
        channels[channel.id] = time.time()
        self._save(channels)
        await ui.reply(
            interaction,
            f"{channel.mention}에 그냥 친 글도 익명으로 바꿔요. `/익명설정 버튼`으로 안내를 올려 주세요.",
        )

    async def install(self, interaction: discord.Interaction, channel: discord.TextChannel) -> None:
        access = channel.permissions_for(channel.guild.me)
        if not (access.view_channel and access.send_messages):
            raise ui.Refusal(f"{channel.mention}에서 봇에게 채널 보기와 메시지 보내기 권한을 주세요.")
        await interaction.response.defer(ephemeral=True)
        channels = self.channels()
        await ui.post(channel, PanelCard(self, typed=channels.get(channel.id) is not None))
        self._save({**channels, channel.id: channels.get(channel.id)})
        await ui.reply(interaction, f"{channel.mention}에 익명 글쓰기 버튼을 올렸어요.")

    def commands(self) -> list[app_commands.Command | app_commands.Group]:
        group = app_commands.Group(
            name="익명설정",
            description="익명 이야기 설정",
            guild_only=True,
            default_permissions=discord.Permissions(manage_guild=True),
        )

        @group.command(name="버튼", description="익명 글쓰기 버튼을 채널에 올려요")
        @app_commands.rename(channel="채널")
        async def button_command(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
            try:
                await self.install(interaction, channel)
            except Exception as error:
                await ui.report(interaction, error)

        @group.command(name="채팅", description="그냥 친 글도 익명으로 바꾸기")
        @app_commands.rename(channel="채널", on="켜기")
        async def typed_command(
            interaction: discord.Interaction, channel: discord.TextChannel, on: bool
        ) -> None:
            try:
                await self.set_typed(interaction, channel, on)
            except Exception as error:
                await ui.report(interaction, error)

        return [group]
