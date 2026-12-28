"""Server log for the staff: joins, voice, deleted and edited messages, admin actions.

Admin actions come from Discord's audit log, which names who did them. Channel changes
made by bots are skipped: join-to-create rooms would drown everything else.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from typing import TYPE_CHECKING

import discord
from discord import app_commands

from .ui import clip

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.serverlog")

LOG_CHANNEL_KEY = "log_channel_id"
FLUSH_SECONDS = 2
EMBEDS_PER_MESSAGE = 10
QUEUE_LIMIT = 500
TEXT_LIMIT = 500
MESSAGE_LIMIT = 6000  # Discord counts the text of all embeds in a message together

GREEN, RED, YELLOW, GREY = 0x57F287, 0xED4245, 0xFEE75C, 0x99AAB5

Action = discord.AuditLogAction
CHANNEL_ACTIONS = {
    Action.channel_create: "채널 만듦",
    Action.channel_update: "채널 바꿈",
    Action.channel_delete: "채널 지움",
    Action.overwrite_create: "채널 권한 바꿈",
    Action.overwrite_update: "채널 권한 바꿈",
    Action.overwrite_delete: "채널 권한 바꿈",
}
ACTIONS = {
    **CHANNEL_ACTIONS,
    Action.kick: "추방",
    Action.ban: "차단",
    Action.unban: "차단 해제",
    Action.member_role_update: "역할 바꿈",
    Action.member_update: "멤버 정보 바꿈",
    Action.role_create: "역할 만듦",
    Action.role_update: "역할 설정 바꿈",
    Action.role_delete: "역할 지움",
}


def quote(text: str, limit: int = TEXT_LIMIT) -> str:
    return clip("> " + text.replace("\n", "\n> "), limit) if text else "> (글 없음)"


def audit_text(entry: discord.AuditLogEntry) -> str | None:
    """One log line for an audit log entry, or None when it is not worth a line."""
    label = ACTIONS.get(entry.action)
    if label is None:
        return None
    if entry.action in CHANNEL_ACTIONS and (entry.user is None or entry.user.bot):
        return None
    before, after = entry.changes.before, entry.changes.after
    name = getattr(entry.target, "name", None) or getattr(before, "name", None)
    target = getattr(entry.target, "mention", None) or name or "알 수 없음"
    if entry.action in (Action.kick, Action.ban, Action.unban) and target == "알 수 없음" and entry.target:
        target = f"<@{entry.target.id}>"  # already gone, so only the ID is known
    if entry.action in (Action.channel_delete, Action.role_delete):
        target = name or "알 수 없음"
    actor = entry.user.mention if entry.user else "알 수 없음"
    details = []
    if entry.action is Action.member_role_update:
        details += [f"+ <@&{r.id}>" for r in getattr(after, "roles", None) or []]
        details += [f"- <@&{r.id}>" for r in getattr(before, "roles", None) or []]
    else:
        for key, title in (("name", "이름"), ("nick", "별명")):
            old, new = getattr(before, key, None), getattr(after, key, None)
            if old != new and (old or key == "nick"):
                details.append(f"{title}: {old or '없음'} → {new or '없음'}")
        until, was = getattr(after, "timed_out_until", None), getattr(before, "timed_out_until", None)
        if until is not None:
            label = "타임아웃"
            details.append(f"{discord.utils.format_dt(until, 'f')}까지")
        elif was is not None:
            label = "타임아웃 해제"
    if entry.reason:
        details.append(f"사유: {entry.reason}")
    return clip("\n".join([f"**{label}** {target} (한 사람: {actor})", *details]), TEXT_LIMIT)


class ServerLog:
    def __init__(self, bot: VoiceBot) -> None:
        self.bot = bot
        self.store = bot.store
        self._queue: deque[discord.Embed] = deque(maxlen=QUEUE_LIMIT)

    def channel_id(self) -> int | None:
        raw = self.store.get_setting(LOG_CHANNEL_KEY)
        return int(raw) if raw else None

    def set_channel(self, channel_id: int | None) -> None:
        self.store.set_setting(LOG_CHANNEL_KEY, str(channel_id or ""))
        self._queue.clear()

    def add(self, text: str, color: int) -> None:
        if self.channel_id() is not None:
            self._queue.append(
                discord.Embed(description=text, color=color, timestamp=discord.utils.utcnow())
            )

    async def run(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_SECONDS)
            try:
                await self.flush()
            except Exception:
                log.exception("server log failed")

    async def flush(self) -> None:
        if not self._queue:
            return
        channel = self.bot.get_channel(self.channel_id() or 0)
        if channel is None:  # reconnecting; the queue is bounded
            return
        batch: list[discord.Embed] = []
        for embed in self._queue:
            if len(batch) == EMBEDS_PER_MESSAGE or sum(map(len, batch)) + len(embed) > MESSAGE_LIMIT:
                break
            batch.append(embed)
        try:
            await channel.send(embeds=batch, silent=True)
        except discord.HTTPException as exc:
            log.warning("could not write %d server log entries", len(batch), exc_info=True)
            if exc.status >= 500:
                return  # Discord's trouble: try the same lines again
        for embed in batch:
            if self._queue and self._queue[0] is embed:
                self._queue.popleft()

    # events -------------------------------------------------------------

    def on_join(self, member: discord.Member) -> None:
        self.add(f"**들어옴** {member.mention} {member} (계정 생성 {discord.utils.format_dt(member.created_at, 'R')})", GREEN)

    def on_leave(self, user: discord.abc.User) -> None:
        self.add(f"**나감** {user.mention} {user}", RED)

    def on_voice(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        left, entered = before.channel, after.channel
        if left == entered:
            return
        # Names, because a temporary room's mention stops resolving once it is deleted.
        if left is None:
            self.add(f"**통화 입장** {member.mention} · {entered.name}", GREEN)
        elif entered is None:
            self.add(f"**통화 퇴장** {member.mention} · {left.name}", GREY)
        else:
            self.add(f"**통화 이동** {member.mention} · {left.name} → {entered.name}", GREY)

    def _private(self, message: discord.Message) -> bool:
        """Inquiries stay between the member and the administrators, and anonymous posts and
        passing messages must not turn up here with a name."""
        if self.bot.unnamed(message.channel):
            return True
        tickets = self.bot.tickets.all()
        # A thread inside an inquiry has an id of its own.
        return message.channel.id in tickets or getattr(message.channel, "parent_id", None) in tickets

    def on_delete(self, message: discord.Message) -> None:
        if message.author.bot or self._private(message):
            return
        files = f"\n첨부 {len(message.attachments)}개" if message.attachments else ""
        self.add(
            f"**글 지워짐** {message.author.mention} · {message.channel.mention}\n"
            f"{quote(message.content)}{files}",
            RED,
        )

    def on_edit(self, before: discord.Message, after: discord.Message) -> None:
        # Discord also sends an edit when it adds a link preview.
        if after.author.bot or before.content == after.content or self._private(after):
            return
        self.add(
            f"**글 고침** {after.author.mention} · {after.jump_url}\n"
            f"{quote(before.content, 230)}\n→\n{quote(after.content, 230)}",
            YELLOW,
        )

    def on_audit(self, entry: discord.AuditLogEntry) -> None:
        text = audit_text(entry)
        if text is not None:
            self.add(text, YELLOW)


def build_log_group(server_log: ServerLog) -> app_commands.Group:
    group = app_commands.Group(
        name="서버로그",
        description="입퇴장, 통화, 지운 글, 관리 기록",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @group.command(name="채널", description="서버 로그를 올릴 채널 지정")
    @app_commands.rename(channel="채널")
    async def channel_command(
        interaction: discord.Interaction, channel: discord.TextChannel
    ) -> None:
        perms = channel.permissions_for(interaction.guild.me)
        if channel.permissions_for(interaction.guild.default_role).view_channel:
            text = "모두가 볼 수 있는 채널이에요. 지운 글까지 보이니 운영진 채널로 골라 주세요."
        elif not (perms.view_channel and perms.send_messages and perms.embed_links):
            text = f"{channel.mention}에서 봇에게 메시지 보내기, 링크 첨부 권한을 주세요."
        else:
            server_log.set_channel(channel.id)
            readers = sum(
                1 for m in interaction.guild.members if not m.bot and channel.permissions_for(m).view_channel
            )
            text = (
                f"서버 로그를 {channel.mention}에 올려요. 지운 글까지 보이는데, "
                f"지금 이 채널을 볼 수 있는 사람은 {readers}명이에요."
            )
        await interaction.response.send_message(text, ephemeral=True)

    @group.command(name="끄기", description="서버 로그 그만 올리기")
    async def off_command(interaction: discord.Interaction) -> None:
        server_log.set_channel(None)
        await interaction.response.send_message("서버 로그를 껐어요.", ephemeral=True)

    return group
