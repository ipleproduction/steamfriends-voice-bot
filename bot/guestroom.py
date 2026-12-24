"""Join-to-create voice rooms for people outside the server.

A member enters the lobby channel; the bot creates a room, moves the member into it
and posts an invite link in the room's chat. Empty rooms are deleted, which also ends
their links.

Rooms are open to @everyone, so whoever follows the link can talk without verification
or a role. Discord's own guest invites (create_invite(guest=True)) would keep visitors
out of the member list, but Discord refuses them for this server: 400, "Cannot create a
guest invite for this server" (2026-12-24). The invites ask for temporary membership
instead, which ends when the visitor goes offline unless some bot gave them a role.

The lobby and the rooms are excluded from the voice statistics.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING

import discord
from discord import app_commands

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.guestroom")

LOBBY_KEY = "guest_lobby_channel_id"
ROOMS_KEY = "guest_rooms"  # JSON: {channel id: owner's user id}
LOBBY_NAME = "➕ㅣ외부인 초대방"
INVITE_SECONDS = 24 * 3600
# sweep() leaves younger rooms alone: their owner may still be on the way in.
SWEEP_MIN_AGE_SECONDS = 60
MOVE_WAIT_STEPS = 30  # x 0.1 s
CREATE_TIMEOUT_SECONDS = 20  # discord.py waits when the daily limit is used up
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


def has_people(channel: discord.VoiceChannel) -> bool:
    for user_id in channel.voice_states:
        member = channel.guild.get_member(user_id)
        if member is None or not member.bot:
            return True
    return False


class GuestRooms:
    def __init__(self, bot: VoiceBot) -> None:
        self.bot = bot
        self.store = bot.store
        # One at a time, so a room is never deleted while its owner is being moved in.
        self._lock = asyncio.Lock()

    # stored state -------------------------------------------------------

    def lobby_id(self) -> int | None:
        raw = self.store.get_setting(LOBBY_KEY)
        return int(raw) if raw else None

    def rooms(self) -> dict[int, int]:
        raw = self.store.get_setting(ROOMS_KEY)
        return {int(k): v for k, v in json.loads(raw).items()} if raw else {}

    def _remember(self, channel_id: int, owner_id: int) -> None:
        self.store.set_setting(ROOMS_KEY, json.dumps({**self.rooms(), channel_id: owner_id}))
        self.store.add_excluded_channel(channel_id, time.time())

    def _forget(self, channel_id: int) -> None:
        rooms = self.rooms()
        if rooms.pop(channel_id, None) is not None:
            self.store.set_setting(ROOMS_KEY, json.dumps(rooms))
            # Recorded segments keep their own excluded flag.
            self.store.remove_excluded_channel(channel_id)

    # events -------------------------------------------------------------

    async def on_voice(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        # `after` is discord.py's live cached state: read it before waiting for the lock.
        left, entered = before.channel, after.channel
        if left == entered:
            return
        if entered is not None and entered.id == self.lobby_id():
            async with self._lock:
                await self._enter_lobby(member, entered)
        if left is not None and left.id in self.rooms():
            async with self._lock:
                await self._delete_if_empty(left)

    def on_channel_delete(self, channel_id: int) -> None:
        self._forget(channel_id)
        if channel_id == self.lobby_id():
            self.store.set_setting(LOBBY_KEY, "")
            self.store.remove_excluded_channel(channel_id)

    async def sweep(self, guild: discord.Guild) -> None:
        """Delete rooms that emptied while the bot was away or whose deletion failed."""
        if not self.rooms():
            return
        async with self._lock:
            for channel_id in self.rooms():
                channel = guild.get_channel(channel_id)
                if channel is None:
                    self._forget(channel_id)
                elif time.time() - channel.created_at.timestamp() >= SWEEP_MIN_AGE_SECONDS:
                    await self._delete_if_empty(channel)

    # actions ------------------------------------------------------------

    async def _enter_lobby(self, member: discord.Member, lobby: discord.VoiceChannel) -> None:
        if member.id not in lobby.voice_states:
            return  # left while waiting for the lock
        for channel_id, owner_id in self.rooms().items():
            existing = member.guild.get_channel(channel_id)
            if owner_id == member.id and existing is not None and has_people(existing):
                await self._move(member, existing)
                return
        try:
            async with asyncio.timeout(CREATE_TIMEOUT_SECONDS):
                room = await member.guild.create_voice_channel(
                    room_name(member.display_name),
                    category=lobby.category,
                    overwrites={member.guild.default_role: ROOM_ACCESS},
                    reason=REASON,
                )
        except (discord.DiscordException, TimeoutError):
            log.exception("could not create a guest room")
            return
        self._remember(room.id, member.id)
        if not await self._move(member, room):
            await self._delete_if_empty(room)
            return
        await self._post_invite(member, room)

    async def _move(self, member: discord.Member, room: discord.VoiceChannel) -> bool:
        try:
            await member.move_to(room, reason=REASON)
        except discord.DiscordException as exc:  # usually: the member already left voice
            log.warning("could not move a member into guest room %s: %s", room.id, exc)
            return False
        # The response can beat the voice event. Until the event arrives the room looks
        # empty and a queued deletion would remove it.
        for _ in range(MOVE_WAIT_STEPS):
            if member.id in room.voice_states:
                break
            await asyncio.sleep(0.1)
        return True

    async def _post_invite(self, member: discord.Member, room: discord.VoiceChannel) -> None:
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

    async def _delete_if_empty(self, channel: discord.VoiceChannel) -> None:
        if channel.id in self.rooms() and not has_people(channel):
            await self._delete(channel)

    async def _delete(self, channel: discord.VoiceChannel) -> None:
        try:
            await channel.delete(reason=REASON)
        except discord.NotFound:
            pass
        except discord.DiscordException:
            log.exception("could not delete guest room %s; will retry", channel.id)
            return
        self._forget(channel.id)

    async def install(self, category: discord.CategoryChannel) -> str:
        """Create the lobby in `category`, which decides who may enter it."""
        guild = category.guild
        current = guild.get_channel(self.lobby_id() or 0)
        if current is not None:
            return f"이미 있어요: {current.mention}"
        missing = [
            label for name, label in NEEDED_PERMISSIONS if not getattr(guild.me.guild_permissions, name)
        ]
        if missing:
            return f"봇 역할에 권한이 부족해요: {', '.join(missing)}"
        try:
            lobby = await guild.create_voice_channel(LOBBY_NAME, category=category, reason=REASON)
        except discord.DiscordException as exc:
            log.exception("could not create the guest lobby")
            return f"채널을 만들지 못했어요: {exc}"
        self.store.set_setting(LOBBY_KEY, str(lobby.id))
        self.store.add_excluded_channel(lobby.id, time.time())
        return f"{lobby.mention} 채널을 만들었어요. 들어가면 외부인방과 초대 링크가 생겨요."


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
