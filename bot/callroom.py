"""Join-to-create call rooms for members, and the member count channel.

Rooms copy the category's permissions, so whoever may enter the lobby may enter them.
Unlike guest rooms, they count towards the voice statistics.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

import discord
from discord import app_commands

from .temprooms import TempRooms

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.callroom")

LOBBY_NAME = "➕ㅣ통화방 만들기"
COUNT_KEY = "member_count_channel_id"
# Discord allows two channel renames per 10 minutes; discord.py would wait silently.
RENAME_TIMEOUT_SECONDS = 8
COUNT_MIN_INTERVAL_SECONDS = 600
MAX_USER_LIMIT = 99

NEEDED_PERMISSIONS = (
    ("view_channel", "채널 보기"),
    ("manage_channels", "채널 관리"),
    ("move_members", "멤버 이동"),
    ("connect", "연결"),
    ("send_messages", "메시지 보내기"),
)


def room_name(display_name: str) -> str:
    suffix = "님의 통화방"
    return f"🎮ㅣ{display_name[: 100 - len(suffix) - 3]}{suffix}"


def count_name(people: int, bots: int) -> str:
    return f"👥 {people} 명 | 🤖 {bots} 개"


class CallRooms(TempRooms):
    lobby_key = "call_lobby_channel_id"
    rooms_key = "call_rooms"
    lobby_name = LOBBY_NAME
    reason = "통화방"
    needed_permissions = NEEDED_PERMISSIONS

    def room_name(self, display_name: str) -> str:
        return room_name(display_name)

    async def welcome(self, member: discord.Member, room: discord.VoiceChannel) -> None:
        try:
            await room.send(
                f"{member.mention} 통화방을 만들었어요. 아래 버튼으로 방을 바꿀 수 있어요.\n"
                "- 모두 나가면 방은 사라져요.\n"
                "- 방 주인이 나가면 남은 사람이 버튼을 쓸 수 있어요.",
                view=RoomPanel(self),
                allowed_mentions=discord.AllowedMentions(users=[member]),
            )
        except discord.DiscordException:
            log.exception("could not post in call room %s", room.id)

    def refusal(self, user_id: int, room: discord.VoiceChannel | None) -> str | None:
        """Why this member may not change the room; None when they may."""
        owner_id = self.rooms().get(room.id) if room is not None else None
        if room is None or owner_id is None:
            return "이미 사라진 방이에요."
        if user_id not in room.voice_states:
            return "이 방에 들어와 있는 사람만 바꿀 수 있어요."
        if user_id != owner_id and owner_id in room.voice_states:
            return "방 주인만 바꿀 수 있어요."
        return None

    async def edit(self, room: discord.VoiceChannel, **changes: object) -> str | None:
        """Apply the changes; returns an error message or None."""
        try:
            async with asyncio.timeout(RENAME_TIMEOUT_SECONDS):
                await room.edit(reason=self.reason, **changes)
        except TimeoutError:
            return "디스코드가 잠시 막았어요. 방 이름은 10분에 두 번까지만 바꿀 수 있어요."
        except discord.DiscordException:
            log.exception("could not edit call room %s", room.id)
            return "바꾸지 못했어요. 잠시 뒤 다시 해주세요."
        return None


class RoomModal(discord.ui.Modal):
    """One text field that changes the room once submitted."""

    def __init__(self, rooms: CallRooms, title: str, label: str, max_length: int) -> None:
        super().__init__(title=title)
        self.rooms = rooms
        self.field: discord.ui.TextInput = discord.ui.TextInput(label=label, max_length=max_length)
        self.add_item(self.field)

    def changes(self, value: str) -> dict[str, object] | None:
        raise NotImplementedError

    async def on_submit(self, interaction: discord.Interaction) -> None:
        room = interaction.channel
        # The member may have left while the form was open.
        problem = self.rooms.refusal(interaction.user.id, room)
        changes = self.changes(self.field.value.strip())
        if problem is None and changes is None:
            problem = "입력한 값을 쓸 수 없어요."
        if problem is not None:
            await interaction.response.send_message(problem, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        error = await self.rooms.edit(room, **changes)
        await interaction.followup.send(error or "바꿨어요.", ephemeral=True)


class NameModal(RoomModal):
    def __init__(self, rooms: CallRooms) -> None:
        super().__init__(rooms, "방 이름 바꾸기", "새 이름", 100)

    def changes(self, value: str) -> dict[str, object] | None:
        return {"name": value} if value else None


class LimitModal(RoomModal):
    def __init__(self, rooms: CallRooms) -> None:
        super().__init__(rooms, "인원 제한", f"최대 인원 (0은 제한 없음, 최대 {MAX_USER_LIMIT})", 2)

    def changes(self, value: str) -> dict[str, object] | None:
        if not (value.isascii() and value.isdigit()):
            return None
        return {"user_limit": int(value)}


class RoomPanel(discord.ui.View):
    """Persistent: the custom ids let the buttons survive a restart."""

    def __init__(self, rooms: CallRooms) -> None:
        super().__init__(timeout=None)
        self.rooms = rooms

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        problem = self.rooms.refusal(interaction.user.id, interaction.channel)
        if problem is not None:
            await interaction.response.send_message(problem, ephemeral=True)
        return problem is None

    @discord.ui.button(label="이름 바꾸기", emoji="✏️", custom_id="callroom:name")
    async def rename(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_modal(NameModal(self.rooms))

    @discord.ui.button(label="인원 제한", emoji="👥", custom_id="callroom:limit")
    async def limit(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_modal(LimitModal(self.rooms))

    @discord.ui.button(label="잠그기", emoji="🔒", custom_id="callroom:lock")
    async def lock(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        # A full room keeps others out without needing the permission to edit roles.
        room = interaction.channel
        await interaction.response.defer(ephemeral=True)
        error = await self.rooms.edit(room, user_limit=min(len(room.voice_states), MAX_USER_LIMIT))
        await interaction.followup.send(
            error or "지금 있는 사람 수로 잠갔어요. 누가 나가면 그만큼 자리가 비어요.", ephemeral=True
        )

    @discord.ui.button(label="열기", emoji="🔓", custom_id="callroom:unlock")
    async def unlock(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        error = await self.rooms.edit(interaction.channel, user_limit=0)
        await interaction.followup.send(error or "누구나 들어올 수 있게 열었어요.", ephemeral=True)


class MemberCount:
    """A voice channel nobody can join whose name shows the number of members."""

    def __init__(self, bot: VoiceBot) -> None:
        self.store = bot.store
        self._renamed_at = 0.0

    def channel_id(self) -> int | None:
        raw = self.store.get_setting(COUNT_KEY)
        return int(raw) if raw else None

    @staticmethod
    def name_for(guild: discord.Guild) -> str:
        bots = sum(1 for m in guild.members if m.bot)
        return count_name(len(guild.members) - bots, bots)

    def on_channel_delete(self, channel_id: int) -> None:
        if channel_id == self.channel_id():
            self.store.set_setting(COUNT_KEY, "")

    async def refresh(self, guild: discord.Guild) -> None:
        channel = guild.get_channel(self.channel_id() or 0)
        # Before chunking, guild.members holds only some of the members.
        if channel is None or not guild.chunked:
            return
        name = self.name_for(guild)
        if channel.name == name or time.time() - self._renamed_at < COUNT_MIN_INTERVAL_SECONDS:
            return
        self._renamed_at = time.time()
        try:
            async with asyncio.timeout(RENAME_TIMEOUT_SECONDS):
                await channel.edit(name=name, reason="인원수")
        except (discord.DiscordException, TimeoutError):
            log.warning("could not update the member count channel", exc_info=True)

    async def install(self, category: discord.CategoryChannel) -> str:
        guild = category.guild
        current = guild.get_channel(self.channel_id() or 0)
        if current is not None:
            return f"이미 있어요: {current.mention}"
        if not guild.chunked:
            return "아직 멤버 목록을 읽는 중이에요. 잠시 뒤 다시 해주세요."
        overwrites = {target: access for target, access in category.overwrites.items()}
        overwrites.setdefault(guild.default_role, discord.PermissionOverwrite())
        for access in overwrites.values():
            access.update(connect=False)
        # Discord lets a bot edit a voice channel only if it can connect to it.
        overwrites[guild.me] = discord.PermissionOverwrite(view_channel=True, connect=True)
        try:
            channel = await guild.create_voice_channel(
                self.name_for(guild), category=category, overwrites=overwrites, reason="인원수"
            )
        except discord.DiscordException as exc:
            log.exception("could not create the member count channel")
            return f"채널을 만들지 못했어요: {exc}"
        self.store.set_setting(COUNT_KEY, str(channel.id))
        return f"{channel.mention} 채널을 만들었어요. 인원수는 10분 안에 반영돼요."


def build_call_group(rooms: CallRooms, count: MemberCount) -> app_commands.Group:
    group = app_commands.Group(
        name="통화방",
        description="들어가면 생기는 통화방과 인원수 표시",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @group.command(name="설치", description="들어가면 통화방이 생기는 음성채널 만들기")
    @app_commands.rename(category="카테고리")
    async def install_command(
        interaction: discord.Interaction, category: discord.CategoryChannel
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(await rooms.install(category), ephemeral=True)

    @group.command(name="인원수", description="서버 인원수를 이름으로 보여주는 채널 만들기")
    @app_commands.rename(category="카테고리")
    async def count_command(
        interaction: discord.Interaction, category: discord.CategoryChannel
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(await count.install(category), ephemeral=True)

    return group
