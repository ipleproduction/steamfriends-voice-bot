"""One-step member verification: a site code plus a KakaoTalk nickname.

The member copies a one-time code from the Steam Friends site, presses the button
in Discord and types it with their nickname. The site decides whether the code is
valid; this module only grants the roles and sets the server nickname.
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict, deque
from typing import TYPE_CHECKING, Callable

import aiohttp
import discord
from discord import app_commands

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.verify")

ROLE_IDS_KEY = "verify_role_ids"
BUTTON_ID = "steamfriends:verify"
MAX_ATTEMPTS = 5
ATTEMPT_WINDOW_SECONDS = 600
SITE_TIMEOUT_SECONDS = 15
UNAVAILABLE = "지금은 인증을 처리하지 못했어요. 잠시 후 다시 눌러 주시고, 계속 안 되면 문의하기로 알려 주세요."


class SiteRejected(Exception):
    """The site refused the code; the message is meant for the member."""


class SiteUnavailable(Exception):
    pass


class SiteClient:
    def __init__(self, base_url: str, key: str) -> None:
        self._url = base_url.rstrip("/") + "/api/discord/redeem"
        self._key = key

    async def redeem(self, code: str, discord_id: int, nickname: str) -> tuple[str, int | None]:
        """Returns the accepted nickname and the member's previous Discord account, if any.

        IDs travel as text: they exceed 2**53.
        """
        payload = {"code": code, "discordId": str(discord_id), "nickname": nickname}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=SITE_TIMEOUT_SECONDS)) as session:
                async with session.post(
                    self._url,
                    json=payload,
                    headers={"Authorization": f"Bearer {self._key}"},
                    allow_redirects=False,
                ) as response:
                    status = response.status
                    body = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise SiteUnavailable(f"{type(exc).__name__}: {exc}") from exc
        if not isinstance(body, dict):
            raise SiteUnavailable(f"HTTP {status}: unexpected body")
        if status == 200 and body.get("ok"):
            replaced = body["data"].get("replacedDiscordId")
            return str(body["data"]["nickname"]), int(replaced) if replaced else None
        error = body.get("error") or {}
        # 401 means our own key is wrong, which the member cannot fix.
        if status in (400, 403, 404) and error.get("message"):
            raise SiteRejected(str(error["message"]))
        raise SiteUnavailable(f"HTTP {status} {error.get('code')}")


class AttemptLimit:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._seen: dict[int, deque[float]] = defaultdict(deque)

    def allow(self, user_id: int) -> bool:
        now = self._clock()
        for key in [k for k, v in self._seen.items() if v and v[-1] <= now - ATTEMPT_WINDOW_SECONDS]:
            del self._seen[key]
        attempts = self._seen[user_id]
        while attempts and attempts[0] <= now - ATTEMPT_WINDOW_SECONDS:
            attempts.popleft()
        if len(attempts) >= MAX_ATTEMPTS:
            return False
        attempts.append(now)
        return True


def role_problem(guild: discord.Guild, roles: list[discord.Role]) -> str | None:
    """Why the bot could not grant these roles, or None."""
    me = guild.me
    if not me.guild_permissions.manage_roles:
        return "봇에 '역할 관리' 권한이 없어요."
    for role in roles:
        if role.is_default() or role.managed:
            return f"{role.name} 역할은 봇이 줄 수 없어요."
        if role >= me.top_role:
            return f"서버 설정의 역할 목록에서 봇 역할을 {role.name}보다 위로 올려 주세요."
    return None


class Verifier:
    def __init__(self, bot: "VoiceBot", site: SiteClient) -> None:
        self.bot = bot
        self.site = site
        self.limit = AttemptLimit()

    def roles(self, guild: discord.Guild) -> list[discord.Role]:
        """The configured roles, or an empty list if any of them no longer exists."""
        raw = self.bot.store.get_setting(ROLE_IDS_KEY) or ""
        found = [guild.get_role(int(part)) for part in raw.split(",") if part]
        return [role for role in found if role is not None] if all(found) else []

    async def complete(self, member: discord.Member, code: str, nickname: str) -> str:
        """Runs the whole verification and returns the message for the member."""
        roles = self.roles(member.guild)
        problem = role_problem(member.guild, roles) if roles else "인증 역할이 설정되지 않았어요."
        if problem:
            # Checked before the code is used, so the member does not lose it.
            log.error("verification is misconfigured: %s", problem)
            return UNAVAILABLE
        if not self.limit.allow(member.id):
            return "시도가 많아요. 10분 뒤에 다시 해 주세요."
        try:
            accepted, replaced = await self.site.redeem(code, member.id, nickname)
        except SiteRejected as exc:
            return str(exc)
        except SiteUnavailable as exc:
            log.error("site verification failed: %s", exc)
            return UNAVAILABLE
        if replaced is not None and not await self._revoke(member.guild, replaced, roles):
            return "전에 인증한 디스코드 계정을 정리하지 못했어요. 같은 코드로 한 번 더 눌러 주세요."
        try:
            await member.add_roles(*roles, reason="스팀 프렌즈 사이트 인증")
        except discord.HTTPException:
            log.exception("granting roles to %s failed", member.id)
            return "코드는 확인했는데 역할을 주지 못했어요. 같은 코드로 한 번 더 눌러 주세요."
        try:
            await member.edit(nick=accepted, reason="스팀 프렌즈 사이트 인증")
        except discord.HTTPException as exc:
            # The server owner and members above the bot cannot be renamed.
            log.warning("renaming %s failed: %s", member.id, exc)
            return f"인증했어요! 별명은 바꾸지 못했으니 서버 별명을 '{accepted}'(으)로 직접 바꿔 주세요."
        return f"인증했어요, {accepted}님! 이제 모든 방을 쓸 수 있어요."

    async def _revoke(self, guild: discord.Guild, user_id: int, roles: list[discord.Role]) -> bool:
        """One site member keeps one Discord account, so the previous one loses the roles."""
        try:
            previous = guild.get_member(user_id) or await guild.fetch_member(user_id)
            await previous.remove_roles(*roles, reason="스팀 프렌즈 인증 계정 변경")
        except discord.NotFound:
            return True  # That account already left the server.
        except discord.HTTPException:
            log.exception("removing roles from the previous account %s failed", user_id)
            return False
        return True


class VerifyModal(discord.ui.Modal, title="스팀 프렌즈 인증"):
    code = discord.ui.TextInput(label="사이트에서 받은 코드", placeholder="예: ABCD-2345", min_length=8, max_length=20)
    nickname = discord.ui.TextInput(label="카카오톡 닉네임", placeholder="단톡방에서 쓰는 닉네임 그대로", max_length=32)

    def __init__(self, verifier: Verifier) -> None:
        super().__init__()
        self.verifier = verifier

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        message = await self.verifier.complete(interaction.user, self.code.value, self.nickname.value)
        await interaction.followup.send(message, ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error("verification modal failed", exc_info=error)
        if interaction.response.is_done():
            await interaction.followup.send(UNAVAILABLE, ephemeral=True)
        else:
            await interaction.response.send_message(UNAVAILABLE, ephemeral=True)


class VerifyView(discord.ui.View):
    """Persistent: the button keeps working after the bot restarts."""

    def __init__(self, verifier: Verifier) -> None:
        super().__init__(timeout=None)
        self.verifier = verifier

    @discord.ui.button(label="인증하기", style=discord.ButtonStyle.primary, custom_id=BUTTON_ID)
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        member = interaction.user
        if not isinstance(member, discord.Member) or member.guild.id != self.verifier.bot.cfg.guild_id:
            await interaction.response.send_message(UNAVAILABLE, ephemeral=True)
            return
        roles = self.verifier.roles(member.guild)
        if roles and all(role in member.roles for role in roles):
            await interaction.response.send_message("이미 인증했어요. 다시 할 필요 없어요!", ephemeral=True)
            return
        await interaction.response.send_modal(VerifyModal(self.verifier))


def panel_embed(site_url: str) -> discord.Embed:
    return discord.Embed(
        title="스팀 프렌즈 인증",
        description=(
            f"1. [스팀 프렌즈 사이트]({site_url})에 로그인해요.\n"
            "2. 마이페이지 → **디스코드 인증**에서 코드를 받아요.\n"
            "3. 아래 **인증하기**를 누르고 코드와 카카오톡 닉네임을 넣어요.\n\n"
            "한 번만 하면 모든 방이 열리고, 서버 별명도 카카오톡 닉네임으로 바뀌어요.\n"
            "안 되면 문의하기로 알려 주세요."
        ),
        color=0x5865F2,
    )


def build_verify_group(verifier: Verifier) -> app_commands.Group:
    group = app_commands.Group(
        name="인증",
        description="사이트 코드 인증 설정",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @group.command(name="역할", description="인증하면 줄 역할 지정")
    @app_commands.rename(first="역할1", second="역할2")
    async def roles_command(
        interaction: discord.Interaction, first: discord.Role, second: discord.Role | None = None
    ) -> None:
        roles = [first] + ([second] if second and second != first else [])
        problem = role_problem(interaction.guild, roles)
        if problem:
            await interaction.response.send_message(f"지정하지 않았어요. {problem}", ephemeral=True)
            return
        verifier.bot.store.set_setting(ROLE_IDS_KEY, ",".join(str(role.id) for role in roles))
        names = ", ".join(role.mention for role in roles)
        await interaction.response.send_message(f"인증하면 {names} 역할을 줘요.", ephemeral=True)

    @group.command(name="버튼", description="인증 안내와 버튼을 채널에 올리기")
    @app_commands.rename(channel="채널")
    async def panel_command(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
        if not verifier.roles(interaction.guild):
            await interaction.response.send_message("먼저 `/인증 역할`로 줄 역할을 지정해 주세요.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await channel.send(embed=panel_embed(verifier.bot.cfg.site_url), view=VerifyView(verifier))
        except discord.Forbidden:
            await interaction.followup.send(
                f"{channel.mention}에 글을 쓸 수 없어요. 봇에 메시지 보내기와 링크 첨부 권한을 주세요.", ephemeral=True
            )
            return
        await interaction.followup.send(f"{channel.mention}에 인증 버튼을 올렸어요.", ephemeral=True)

    return group
