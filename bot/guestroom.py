"""Join-to-create voice rooms for people outside the server.

A member enters the lobby channel; the bot creates a room, moves the member into it
and posts an invite link in the room's chat. Empty rooms are deleted, which also ends
their links.

Rooms are open to @everyone, so whoever follows the link can talk without verification
or a role. Discord's own guest invites (create_invite(guest=True)) would keep visitors
out of the member list, but Discord refuses them for this server: 400, "Cannot create a
guest invite for this server" (2026-12-24). The invites ask for temporary membership
instead, which ends when the visitor goes offline unless some bot gave them a role.
entrance.py gives none to visitors, whom came_by_link() recognises.

The lobby and the rooms are excluded from the voice statistics.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands

from .temprooms import TempRooms

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.guestroom")

LOBBY_KEY = "guest_lobby_channel_id"
ROOMS_KEY = "guest_rooms"  # JSON: {channel id: owner's user id}
USES_KEY = "guest_invite_uses"  # JSON: {channel id: times its link was used}
LOBBY_NAME = "➕ㅣ외부인 초대방"
INVITE_SECONDS = 24 * 3600
REASON = "외부인방"

NEEDED_PERMISSIONS = (
    ("view_channel", "채널 보기"),
    ("manage_channels", "채널 관리"),
    ("move_members", "멤버 이동"),
    ("create_instant_invite", "초대 코드 만들기"),
    ("connect", "연결"),
    ("send_messages", "메시지 보내기"),
    # A bot can only grant permissions it holds itself (see ROOM_ACCESS).
    ("speak", "말하기"),
    ("stream", "화면 공유"),
    ("use_voice_activation", "음성 감지 사용"),
    ("read_message_history", "메시지 기록 보기"),
)

ROOM_ACCESS = discord.PermissionOverwrite(
    view_channel=True,
    connect=True,
    speak=True,
    stream=True,
    use_voice_activation=True,
    send_messages=True,
    read_message_history=True,
)


def room_name(display_name: str) -> str:
    suffix = "님의 외부인방"
    return f"🎮ㅣ{display_name[: 100 - len(suffix) - 2]}{suffix}"


class GuestRooms(TempRooms):
    lobby_key = LOBBY_KEY
    rooms_key = ROOMS_KEY
    lobby_name = LOBBY_NAME
    reason = REASON
    needed_permissions = NEEDED_PERMISSIONS
    counted = False

    def __init__(self, bot: VoiceBot) -> None:
        super().__init__(bot)
        self._uses_lock = asyncio.Lock()
        self._unclaimed = 0  # link uses whose member has not been handled yet

    def room_name(self, display_name: str) -> str:
        return room_name(display_name)

    def room_options(self, guild: discord.Guild) -> dict[str, Any]:
        return {"overwrites": {guild.default_role: ROOM_ACCESS}}

    async def came_by_link(self, guild: discord.Guild) -> bool:
        """Whether a guest room link was used since the last call: the member who just
        joined is a visitor. Discord does not say which invite a member used, so when a
        member and a visitor join in the same second the two may be mixed up."""
        async with self._uses_lock:
            await self._count_uses(guild)
            if self._unclaimed == 0:
                return False
            self._unclaimed -= 1
            return True

    async def _count_uses(self, guild: discord.Guild) -> None:
        seen = json.loads(self.store.get_setting(USES_KEY) or "{}")
        uses = {}
        for channel_id in self.rooms():
            channel, key = guild.get_channel(channel_id), str(channel_id)
            if channel is None:
                continue
            try:
                uses[key] = sum(i.uses or 0 for i in await channel.invites())
            except discord.DiscordException:
                log.exception("could not read the invites of room %s", channel_id)
                uses[key] = seen.get(key, 0)
        self.store.set_setting(USES_KEY, json.dumps(uses))
        self._unclaimed += sum(max(0, count - seen.get(key, 0)) for key, count in uses.items())

    async def welcome(self, member: discord.Member, room: discord.VoiceChannel) -> None:
        try:
            invite = await room.create_invite(
                max_age=INVITE_SECONDS, max_uses=0, temporary=True, unique=True, reason=REASON
            )
            text = (
                f"{member.mention} 외부인방을 만들었어요. 아래 링크를 친구에게 보내주세요.\n"
                f"{invite.url}\n"
                "- 친구는 인증이나 역할 없이 이 방에 바로 들어올 수 있어요.\n"
                "- 링크는 24시간 동안 쓸 수 있고, 모두 나가면 방과 함께 사라져요.\n"
                "- 이 방에서 보낸 시간은 음성 통계에 들어가지 않아요."
            )
        except discord.DiscordException:
            log.exception("could not create an invite for room %s", room.id)
            text = f"{member.mention} 초대 링크를 만들지 못했어요. 나갔다가 다시 들어와 주세요."
        try:
            await room.send(text, allowed_mentions=discord.AllowedMentions(users=[member]))
        except discord.DiscordException:
            log.exception("could not post in guest room %s", room.id)


def build_guest_group(rooms: GuestRooms) -> app_commands.Group:
    group = app_commands.Group(
        name="외부인방",
        description="서버 밖 친구를 부르는 음성방",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @group.command(name="설치", description="들어가면 외부인방이 생기는 음성채널 만들기")
    @app_commands.rename(category="카테고리")
    async def install_command(
        interaction: discord.Interaction, category: discord.CategoryChannel
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(await rooms.install(category), ephemeral=True)

    return group
