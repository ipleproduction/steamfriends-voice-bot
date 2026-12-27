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

from . import ui
from .serverlog import YELLOW

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.tickets")

TICKETS_KEY = "tickets"  # JSON: {channel id: {"owner": user id, "open": bool, "card": bool}}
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
        self._put(channel_id, {"owner": owner_id, "open": is_open, "card": False})

    def _put(self, channel_id: int, ticket: dict) -> None:
        self._save({**self.all(), channel_id: ticket})

    def on_channel_delete(self, channel_id: int) -> None:
        tickets = self.all()
        if tickets.pop(channel_id, None) is not None:
            self._save(tickets)

    # actions ------------------------------------------------------------

    async def _post_card(self, channel: discord.TextChannel) -> None:
        """Post the controls for the ticket's current state, unless they are there already."""
        ticket = self.all().get(channel.id)
        if ticket is None or ticket.get("card", True):
            return
        owner = discord.Object(ticket["owner"])
        view = (OpenTicket if ticket["open"] else ClosedTicket)(self, owner.id, ui.who(channel.guild, owner.id))
        # Only an open ticket pings: its owner cannot see a closed one.
        mentions = discord.AllowedMentions(users=[owner]) if ticket["open"] else ui.NO_MENTIONS
        try:
            await ui.post(channel, view, allowed_mentions=mentions)
        except discord.DiscordException:
            log.exception("could not post in ticket %s", channel.id)
            return
        self._put(channel.id, {**ticket, "card": True})

    def _note(self, label: str, channel: discord.TextChannel, owner_id: int, by: discord.Member) -> None:
        """What happened, never what was said."""
        text = f"**{label}** {channel.name} (문의한 사람: <@{owner_id}>)"
        if by.id != owner_id:
            text += f"\n한 사람: {by.mention}"
        self.bot.server_log.add(text, YELLOW)

    async def open(self, member: discord.Member, panel: discord.TextChannel) -> str:
        async with self._lock:
            guild = member.guild
            for channel_id, ticket in self.all().items():
                current = guild.get_channel(channel_id)
                if ticket["owner"] == member.id and ticket["open"] and current is not None:
                    await self._post_card(current)
                    return f"이미 열려 있는 문의가 있어요: {current.mention}"
            number = int(self.store.get_setting(NUMBER_KEY) or 0) + 1
            try:
                channel = await ui.within(
                    CREATE_TIMEOUT_SECONDS,
                    guild.create_text_channel(
                        f"문의-{number:04d}",
                        category=panel.category,
                        overwrites={
                            guild.default_role: discord.PermissionOverwrite(view_channel=False),
                            guild.me: MEMBER_ACCESS,
                            member: MEMBER_ACCESS,
                        },
                        reason=REASON,
                    ),
                    late=lambda channel: channel.delete(reason=REASON),
                )
            except (discord.DiscordException, TimeoutError):
                log.exception("could not create a ticket channel")
                raise ui.Refusal("문의방을 만들지 못했어요. 잠시 뒤 다시 눌러 주세요.") from None
            with self.store.transaction():
                self.store.set_setting(NUMBER_KEY, str(number))
                self._set(channel.id, member.id, True)
            self._note("문의 열림", channel, member.id, member)
            await self._post_card(channel)
        return f"문의방을 만들었어요: {channel.mention}"

    async def close(self, channel: discord.TextChannel, by: discord.Member) -> None:
        async with self._lock:
            ticket = self.all().get(channel.id)
            if ticket is None:
                raise ui.Refusal("이미 닫힌 문의예요.")
            if by.id != ticket["owner"] and not by.guild_permissions.administrator:
                raise ui.Refusal("문의한 사람과 관리자만 닫을 수 있어요.")
            if not ticket["open"]:
                await self._post_card(channel)
                raise ui.Refusal("이미 닫힌 문의예요.")
            try:
                # The owner may have left the server; the access must go all the same.
                owner = channel.guild.get_member(ticket["owner"])
                if owner is None:
                    owner = await self.bot.fetch_user(ticket["owner"])
                await channel.set_permissions(owner, overwrite=None, reason=REASON)
            except discord.DiscordException:
                log.exception("could not close ticket %s", channel.id)
                raise ui.Refusal("문의를 닫지 못했어요. 잠시 뒤 다시 눌러 주세요.") from None
            self._set(channel.id, ticket["owner"], False)
            self._note("문의 닫힘", channel, ticket["owner"], by)
            await self._post_card(channel)

    def _require_closed(self, channel: discord.TextChannel, by: discord.Member) -> dict:
        # The owner sees the old cards again once a ticket is reopened.
        if not by.guild_permissions.administrator:
            raise ui.Refusal("관리자만 할 수 있어요.")
        ticket = self.all().get(channel.id)
        if ticket is None or ticket["open"]:
            raise ui.Refusal("지금은 열려 있는 문의예요. 먼저 닫아 주세요.")
        return ticket

    async def reopen(self, channel: discord.TextChannel, by: discord.Member) -> None:
        async with self._lock:
            ticket = self._require_closed(channel, by)
            member = channel.guild.get_member(ticket["owner"])
            if member is None:
                raise ui.Refusal("문의한 사람이 서버를 나갔어요.")
            try:
                await channel.set_permissions(member, overwrite=MEMBER_ACCESS, reason=REASON)
            except discord.DiscordException:
                log.exception("could not reopen ticket %s", channel.id)
                raise ui.Refusal("문의를 다시 열지 못했어요.") from None
            self._set(channel.id, ticket["owner"], True)
            self._note("문의 다시 열림", channel, ticket["owner"], by)
            await self._post_card(channel)

    async def delete(self, channel: discord.TextChannel, by: discord.Member) -> None:
        async with self._lock:
            ticket = self._require_closed(channel, by)
            try:
                await channel.delete(reason=f"{REASON}: {by}")
            except discord.DiscordException:
                log.exception("could not delete ticket %s", channel.id)
                raise ui.Refusal("지우지 못했어요. 잠시 뒤 다시 눌러 주세요.") from None
            self._note("문의 지움", channel, ticket["owner"], by)
            self.on_channel_delete(channel.id)


class Panel(ui.Card):
    """Persistent, like the two cards below: the custom ids survive a restart."""

    def __init__(self, tickets: Tickets) -> None:
        super().__init__()
        self.tickets = tickets
        button = ui.Press(
            "문의하기", "ticket:open", self.press, emoji="📩", style=discord.ButtonStyle.primary
        )
        self.fill(
            "📩 문의하기",
            "버튼을 누르면 **나와 관리자만 보이는 방**이 생겨요.",
            "🪪 회원 인증\n🙋 건의, 도움 요청\n🚨 신고",
            rows=(discord.ui.ActionRow(button),),
            footer="다른 사람은 문의가 있는지도 알 수 없어요.",
        )

    async def press(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        await ui.reply(interaction, await self.tickets.open(interaction.user, interaction.channel))


class OpenTicket(ui.Card):
    def __init__(self, tickets: Tickets, owner_id: int = 0, name: str = "") -> None:
        super().__init__()
        self.tickets = tickets
        self.fill(
            "💬 무엇을 도와드릴까요?",
            f"<@{owner_id}> 님, 여기에 편하게 적어 주세요. 사진도 올릴 수 있어요.",
            color=ui.GOOD,
            rows=(discord.ui.ActionRow(ui.Press("문의 닫기", "ticket:close", self.close, emoji="🔒")),),
            footer="이 방은 본인과 관리자만 볼 수 있어요.",
        )

    async def close(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.tickets.close(interaction.channel, interaction.user)


class ClosedTicket(ui.Card):
    def __init__(self, tickets: Tickets, owner_id: int = 0, name: str = "") -> None:
        super().__init__()
        self.tickets = tickets
        self.fill(
            "🔒 닫힌 문의",
            f"{name} 님의 문의예요. 이제 관리자만 볼 수 있어요.",
            "🪪 신분증 사진이 있으면 확인한 뒤 꼭 지워 주세요.",
            color=ui.QUIET,
            rows=(
                discord.ui.ActionRow(
                    ui.Press("다시 열기", "ticket:reopen", self.reopen, emoji="🔓"),
                    ui.Press(
                        "방 지우기", "ticket:delete", self.delete, emoji="🗑️", style=discord.ButtonStyle.danger
                    ),
                ),
            ),
            footer="방을 지우면 대화도 함께 사라지고 되돌릴 수 없어요.",
        )

    async def reopen(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.tickets.reopen(interaction.channel, interaction.user)

    async def delete(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.tickets.delete(interaction.channel, interaction.user)


def previews() -> dict[str, ui.Card]:
    tickets = Tickets.__new__(Tickets)
    return {
        "문의 버튼": Panel(tickets),
        "문의 열림": OpenTicket(tickets, 1),
        "문의 닫힘": ClosedTicket(tickets, 1, "**심심**"),
    }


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
            try:
                await ui.post(channel, Panel(tickets))
                text = f"{channel.mention}에 문의하기 버튼을 올렸어요."
            except discord.DiscordException as exc:
                text = f"{channel.mention}에 올리지 못했어요: {exc}"
        await interaction.followup.send(text, ephemeral=True)

    return group
