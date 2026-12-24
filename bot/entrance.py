"""Roles for newcomers: one on joining, one for accepting the rules by reaction.

Visitors who came through a guest room link get no role, so Discord removes them
when they go offline (see guestroom.py).
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.entrance")

JOIN_ROLE_KEY = "join_role_id"
RULES_CHANNEL_KEY = "rules_channel_id"
RULES_MESSAGE_KEY = "rules_message_id"
RULES_EMOJI_KEY = "rules_emoji"
RULES_ROLE_KEY = "rules_role_id"


def role_problem(guild: discord.Guild, role: discord.Role, asked_by: discord.Member) -> str | None:
    """Why this member may not have the bot hand out this role; None when they may."""
    if asked_by.id != guild.owner_id and not asked_by.guild_permissions.administrator:
        if not asked_by.guild_permissions.manage_roles or role >= asked_by.top_role:
            return "본인이 줄 수 있는 역할만 정할 수 있어요."
    if role.is_default() or role.managed:
        return "봇이 줄 수 없는 역할이에요."
    if not guild.me.guild_permissions.manage_roles:
        return "봇 역할에 \"역할 관리\" 권한이 필요해요."
    if role >= guild.me.top_role:
        return "서버 설정에서 봇 역할을 이 역할보다 위로 옮겨 주세요."
    return None


class Entrance:
    def __init__(self, bot: VoiceBot) -> None:
        self.bot = bot
        self.store = bot.store
        # In order of arrival: a slow grant must not overtake the later removal.
        self._lock = asyncio.Lock()

    def _role(self, guild: discord.Guild, key: str) -> discord.Role | None:
        raw = self.store.get_setting(key)
        return guild.get_role(int(raw)) if raw else None

    async def on_join(self, member: discord.Member) -> None:
        if member.bot:
            return
        # Always ask, so that the link's use count stays up to date.
        visitor = await self.bot.guest_rooms.came_by_link(member.guild)
        role = self._role(member.guild, JOIN_ROLE_KEY)
        if role is not None and not visitor:
            await self._change(member, role, add=True, reason="입장")

    async def on_leave(self, guild: discord.Guild, user: discord.abc.User) -> None:
        """Take back the leaver's rules reaction. Discord keeps it, and a member who came
        back would find it already pressed and never get the role."""
        channel = guild.get_channel(int(self.store.get_setting(RULES_CHANNEL_KEY) or 0))
        if channel is None or user.bot:
            return
        message = channel.get_partial_message(int(self.store.get_setting(RULES_MESSAGE_KEY)))
        try:
            await message.remove_reaction(self.store.get_setting(RULES_EMOJI_KEY), user)
        except discord.NotFound:
            pass  # they had not reacted
        except discord.DiscordException:
            log.exception("could not remove the rules reaction of %s", user.id)

    async def on_reaction(
        self, guild: discord.Guild, payload: discord.RawReactionActionEvent, add: bool
    ) -> None:
        if str(payload.message_id) != self.store.get_setting(RULES_MESSAGE_KEY):
            return
        # Custom emoji compare by id, so a renamed one still matches.
        if payload.emoji != discord.PartialEmoji.from_str(self.store.get_setting(RULES_EMOJI_KEY) or ""):
            return
        role, member = self._role(guild, RULES_ROLE_KEY), guild.get_member(payload.user_id)
        if role is None or member is None or member.bot:
            return
        async with self._lock:
            # A guest room visitor who accepts the rules becomes an ordinary newcomer.
            newcomer = self._role(guild, JOIN_ROLE_KEY)
            if add and newcomer is not None and len(member.roles) <= 1:
                await self._change(member, newcomer, add=True, reason="규칙 동의")
            await self._change(member, role, add=add, reason="규칙 동의" if add else "규칙 동의 취소")

    async def clear_left_members(self, guild: discord.Guild) -> None:
        """At startup: take back the reactions of members who left while the bot was away."""
        channel = guild.get_channel(int(self.store.get_setting(RULES_CHANNEL_KEY) or 0))
        if channel is None or not guild.chunked:
            return
        try:
            message = await channel.fetch_message(int(self.store.get_setting(RULES_MESSAGE_KEY)))
            wanted = discord.PartialEmoji.from_str(self.store.get_setting(RULES_EMOJI_KEY))
            for reaction in message.reactions:
                if discord.PartialEmoji.from_str(str(reaction.emoji)) != wanted:
                    continue
                gone = [u async for u in reaction.users() if not u.bot and guild.get_member(u.id) is None]
                for user in gone:
                    await self.on_leave(guild, user)
        except discord.DiscordException:
            log.exception("could not check the rules reactions")

    async def _change(
        self, member: discord.Member, role: discord.Role, *, add: bool, reason: str
    ) -> None:
        try:
            await (member.add_roles if add else member.remove_roles)(role, reason=reason)
        except discord.DiscordException:
            log.exception("could not change role %s of member %s", role.id, member.id)


def build_entrance_group(entrance: Entrance) -> app_commands.Group:
    group = app_commands.Group(
        name="입장",
        description="새로 온 사람에게 주는 역할",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @group.command(name="역할", description="서버에 들어오면 바로 줄 역할")
    @app_commands.rename(role="역할")
    async def join_role_command(interaction: discord.Interaction, role: discord.Role) -> None:
        problem = role_problem(interaction.guild, role, interaction.user)
        if problem is None:
            entrance.store.set_setting(JOIN_ROLE_KEY, str(role.id))
        await interaction.response.send_message(
            problem or f"이제 들어오는 사람에게 {role.mention} 역할을 줘요. 외부인방 손님은 빼고요.",
            ephemeral=True,
        )

    @group.command(name="규칙", description="규칙 글에 반응을 누르면 줄 역할")
    @app_commands.rename(link="글링크", emoji="이모지", role="역할")
    @app_commands.describe(link="규칙 글에서 '메시지 링크 복사'로 얻은 주소")
    async def rules_command(
        interaction: discord.Interaction, link: str, emoji: str, role: discord.Role
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        parts = link.strip().rstrip("/").split("/")
        problem = role_problem(interaction.guild, role, interaction.user)
        if problem is None:
            try:
                channel = interaction.guild.get_channel(int(parts[-2]))
                message = await channel.fetch_message(int(parts[-1]))
                await message.add_reaction(emoji.strip())
            except (IndexError, ValueError, AttributeError):
                problem = "글 링크를 확인해 주세요."
            except discord.DiscordException as exc:
                problem = f"그 글에 반응을 달지 못했어요: {exc}"
        if problem is None:
            entrance.store.set_setting(RULES_CHANNEL_KEY, str(channel.id))
            entrance.store.set_setting(RULES_MESSAGE_KEY, str(message.id))
            entrance.store.set_setting(RULES_EMOJI_KEY, emoji.strip())
            entrance.store.set_setting(RULES_ROLE_KEY, str(role.id))
        await interaction.followup.send(
            problem or f"그 글에 {emoji.strip()}를 누르면 {role.mention} 역할을 줘요.", ephemeral=True
        )

    return group
