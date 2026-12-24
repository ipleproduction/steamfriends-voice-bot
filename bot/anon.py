"""Anonymous chat: a form whose text the bot posts under a nickname of the day.

Who wrote a post is never stored or logged. What stays in memory is a random key, thrown
away every day, and for a few seconds the IDs of people who have just posted.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
import secrets
import time
from datetime import date, datetime
from typing import TYPE_CHECKING

import aiohttp
import discord
from discord import app_commands

from . import ui
from .config import KST

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.anon")

CHANNEL_KEY = "anon_channel_id"
MAX_LENGTH = 1000
QUOTE_LENGTH = 60
WAIT_SECONDS = 20
REQUEST_SECONDS = 8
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

    def __init__(self, anon: Anon | None = None) -> None:
        super().__init__()
        self.fill(
            "🎭 익명으로 이야기해요",
            "버튼을 눌러 글을 쓰면 별명으로 올라가요.\n별명은 하루 동안 같고, 날이 바뀌면 새로 정해져요.",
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

    def views(self) -> list[discord.ui.LayoutView]:
        return [PanelCard(self), PostCard(self)]

    def _drop_old_key(self) -> None:
        """Without the old key nobody can work out who had which nickname yesterday."""
        today = datetime.fromtimestamp(time.time(), KST).date()
        if today != self._day:
            self._day, self._key = today, secrets.token_bytes(32)

    def nickname(self, user_id: int) -> str:
        self._drop_old_key()
        digest = hmac.new(self._key, str(user_id).encode(), hashlib.sha256).digest()
        number = int.from_bytes(digest[:8])
        animal = list(ANIMALS)[number % len(ANIMALS)]
        adjective = ADJECTIVES[number // len(ANIMALS) % len(ADJECTIVES)]
        return f"{ANIMALS[animal]} {adjective} {animal}"

    # posting ------------------------------------------------------------

    def _check_channel(self, interaction: discord.Interaction) -> None:
        """Old cards stay in channels the feature has moved away from."""
        current = int(self.store.get_setting(CHANNEL_KEY) or 0)
        if interaction.channel_id == current:
            return
        if self.bot.get_channel(current) is None:
            raise ui.Refusal("지금은 익명 글을 받지 않아요.")
        raise ui.Refusal(f"익명 글은 이제 <#{current}>에서 쓸 수 있어요.")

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
        nickname = self.nickname(user_id)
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

    async def tick(self, guild: discord.Guild) -> None:
        self._drop_old_key()

    # commands -----------------------------------------------------------

    async def install(self, interaction: discord.Interaction, channel: discord.TextChannel) -> None:
        access = channel.permissions_for(channel.guild.me)
        if not (access.view_channel and access.send_messages):
            raise ui.Refusal(f"{channel.mention}에서 봇에게 채널 보기와 메시지 보내기 권한을 주세요.")
        await interaction.response.defer(ephemeral=True)
        await ui.post(channel, PanelCard(self))
        self.store.set_setting(CHANNEL_KEY, str(channel.id))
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

        return [group]
