"""Private inquiry channels.

A member presses the panel button and gets a channel that only they and the server's
administrators can see. Closing it takes the member's access away; an administrator then
deletes or reopens it. Members post ID photos here for verification, so channel contents
are never copied anywhere else.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.tickets")

TICKETS_KEY = "tickets"  # JSON: {channel id: {"owner": user id, "open": bool}}
NUMBER_KEY = "ticket_number"
CREATE_TIMEOUT_SECONDS = 20
REASON = "문의"

NEEDED_PERMISSIONS = (
    ("view_channel", "채널 보기"),
    ("manage_channels", "채널 관리"),
    ("manage_roles", "역할 관리"),
    ("send_messages", "메시지 보내기"),
    ("read_message_history", "메시지 기록 보기"),
    ("attach_files", "파일 첨부"),
)
MEMBER_ACCESS = discord.PermissionOverwrite(
    view_channel=True, send_messages=True, read_message_history=True, attach_files=True
)


class Tickets:
    def __init__(self, bot: VoiceBot) -> None:
        self.bot = bot
        self.store = bot.store
        # One at a time, so pressing the button twice opens one channel.
        self._lock = asyncio.Lock()

    # stored state -------------------------------------------------------

    def all(self) -> dict[int, dict]:
        raw = self.store.get_setting(TICKETS_KEY)
        return {int(k): v for k, v in json.loads(raw).items()} if raw else {}

    def _save(self, tickets: dict[int, dict]) -> None:
        self.store.set_setting(TICKETS_KEY, json.dumps(tickets))

    def _set(self, channel_id: int, owner_id: int, is_open: bool) -> None:
        self._save({**self.all(), channel_id: {"owner": owner_id, "open": is_open}})

    def on_channel_delete(self, channel_id: int) -> None:
        tickets = self.all()
        if tickets.pop(channel_id, None) is not None:
            self._save(tickets)

    # actions ------------------------------------------------------------

    async def open(self, member: discord.Member, panel: discord.TextChannel) -> str:
        async with self._lock:
            guild = member.guild
            for channel_id, ticket in self.all().items():
                current = guild.get_channel(channel_id)
                if ticket["owner"] == member.id and ticket["open"] and current is not None:
                    return f"이미 열려 있는 문의가 있어요: {current.mention}"
            number = int(self.store.get_setting(NUMBER_KEY) or 0) + 1
            try:
                async with asyncio.timeout(CREATE_TIMEOUT_SECONDS):
                    channel = await guild.create_text_channel(
                        f"문의-{number:04d}",
                        category=panel.category,
                        overwrites={
                            guild.default_role: discord.PermissionOverwrite(view_channel=False),
                            guild.me: MEMBER_ACCESS,
                            member: MEMBER_ACCESS,
                        },
                        reason=REASON,
                    )
            except (discord.DiscordException, TimeoutError):
                log.exception("could not create a ticket channel")
                return "문의방을 만들지 못했어요. 잠시 뒤 다시 눌러 주세요."
            self.store.set_setting(NUMBER_KEY, str(number))
            self._set(channel.id, member.id, True)
        try:
            await channel.send(
                f"{member.mention} 문의방이에요. 여기 쓰는 내용은 본인과 관리자만 볼 수 있어요.\n"
                "무엇을 도와드릴지 적어 주세요. 사진도 올릴 수 있어요.",
                view=OpenTicketView(self),
                allowed_mentions=discord.AllowedMentions(users=[member]),
            )
        except discord.DiscordException:
            log.exception("could not post in ticket %s", channel.id)
        return f"문의방을 만들었어요: {channel.mention}"

    async def close(self, channel: discord.TextChannel) -> str | None:
        """Returns an error message or None."""
        async with self._lock:
            ticket = self.all().get(channel.id)
            if ticket is None or not ticket["open"]:
                return "이미 닫힌 문의예요."
            try:
                # The owner may have left the server; the access must go all the same.
                owner = channel.guild.get_member(ticket["owner"])
                if owner is None:
                    owner = await self.bot.fetch_user(ticket["owner"])
                await channel.set_permissions(owner, overwrite=None, reason=REASON)
            except discord.DiscordException:
                log.exception("could not close ticket %s", channel.id)
                return "문의를 닫지 못했어요. 잠시 뒤 다시 눌러 주세요."
            self._set(channel.id, ticket["owner"], False)
        await channel.send(
            f"<@{ticket['owner']}> 님의 문의를 닫았어요. 이제 관리자만 볼 수 있어요.\n"
            "신분증 사진이 있으면 확인한 뒤 지워 주세요.",
            view=ClosedTicketView(self),
        )
        return None

    async def reopen(self, channel: discord.TextChannel) -> str | None:
        async with self._lock:
            ticket = self.all().get(channel.id)
            if ticket is None or ticket["open"]:
                return "이미 열려 있어요."
            member = channel.guild.get_member(ticket["owner"])
            if member is None:
                return "문의한 사람이 서버를 나갔어요."
            try:
                await channel.set_permissions(member, overwrite=MEMBER_ACCESS, reason=REASON)
            except discord.DiscordException:
                log.exception("could not reopen ticket %s", channel.id)
                return "문의를 다시 열지 못했어요."
            self._set(channel.id, ticket["owner"], True)
        await channel.send(
            f"{member.mention} 문의를 다시 열었어요.",
            view=OpenTicketView(self),
            allowed_mentions=discord.AllowedMentions(users=[member]),
        )
        return None


class PanelView(discord.ui.View):
    """Persistent, like the two views below: the custom ids survive a restart."""

    def __init__(self, tickets: Tickets) -> None:
        super().__init__(timeout=None)
        self.tickets = tickets

    @discord.ui.button(
        label="문의하기", emoji="📩", style=discord.ButtonStyle.primary, custom_id="ticket:open"
    )
    async def open(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        text = await self.tickets.open(interaction.user, interaction.channel)
        await interaction.followup.send(text, ephemeral=True)


class OpenTicketView(discord.ui.View):
    def __init__(self, tickets: Tickets) -> None:
        super().__init__(timeout=None)
        self.tickets = tickets

    @discord.ui.button(label="문의 닫기", emoji="🔒", custom_id="ticket:close")
    async def close(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        error = await self.tickets.close(interaction.channel)
        if error:
            await interaction.followup.send(error, ephemeral=True)


class ClosedTicketView(discord.ui.View):
    def __init__(self, tickets: Tickets) -> None:
        super().__init__(timeout=None)
        self.tickets = tickets

    @discord.ui.button(label="다시 열기", emoji="🔓", custom_id="ticket:reopen")
    async def reopen(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        error = await self.tickets.reopen(interaction.channel)
        if error:
            await interaction.followup.send(error, ephemeral=True)

    @discord.ui.button(
        label="지우기", emoji="🗑️", style=discord.ButtonStyle.danger, custom_id="ticket:delete"
    )
    async def delete(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        ticket = self.tickets.all().get(interaction.channel.id)
        if ticket is None or ticket["open"]:
            await interaction.followup.send("닫힌 문의만 지울 수 있어요.", ephemeral=True)
            return
        try:
            await interaction.channel.delete(reason=f"{REASON}: {interaction.user}")
        except discord.DiscordException:
            log.exception("could not delete ticket %s", interaction.channel.id)
            await interaction.followup.send("지우지 못했어요. 잠시 뒤 다시 눌러 주세요.", ephemeral=True)


def build_ticket_group(tickets: Tickets) -> app_commands.Group:
    group = app_commands.Group(
        name="문의",
        description="관리자에게 보내는 비공개 문의",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @group.command(name="설치", description="문의하기 버튼을 채널에 올리기")
    @app_commands.rename(channel="채널", start="시작번호")
    @app_commands.describe(start="다음 문의 번호 (비우면 이어서)")
    async def install_command(
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        start: app_commands.Range[int, 1, 9999] | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        permissions = interaction.guild.me.guild_permissions
        missing = [label for name, label in NEEDED_PERMISSIONS if not getattr(permissions, name)]
        if missing:
            text = f"봇 역할에 권한이 부족해요: {', '.join(missing)}"
        else:
            if start is not None:
                tickets.store.set_setting(NUMBER_KEY, str(start - 1))
            embed = discord.Embed(
                title="문의하기",
                description="아래 버튼을 누르면 본인과 관리자만 보이는 문의방이 생겨요.",
                color=0x5865F2,
            )
            try:
                await channel.send(embed=embed, view=PanelView(tickets))
                text = f"{channel.mention}에 문의하기 버튼을 올렸어요."
            except discord.DiscordException as exc:
                text = f"{channel.mention}에 올리지 못했어요: {exc}"
        await interaction.followup.send(text, ephemeral=True)

    return group
