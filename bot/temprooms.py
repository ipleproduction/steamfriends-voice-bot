"""Voice rooms that appear when a member enters a lobby channel and vanish when empty."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any

import discord

from . import ui

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.rooms")

# sweep() leaves younger rooms alone: their owner may still be on the way in.
SWEEP_MIN_AGE_SECONDS = 60
MOVE_WAIT_STEPS = 30  # x 0.1 s
CREATE_TIMEOUT_SECONDS = 20  # discord.py waits when the daily limit is used up


def has_people(channel: discord.VoiceChannel) -> bool:
    for user_id in channel.voice_states:
        member = channel.guild.get_member(user_id)
        if member is None or not member.bot:
            return True
    return False


class TempRooms:
    """Join-to-create rooms. Subclasses set the class attributes and override the hooks."""

    lobby_key: str
    rooms_key: str  # setting holding JSON: {channel id: owner's user id}
    lobby_name: str
    reason: str
    needed_permissions: tuple[tuple[str, str], ...]
    counted = True  # False keeps the lobby and the rooms out of the voice statistics

    def __init__(self, bot: VoiceBot) -> None:
        self.bot = bot
        self.store = bot.store
        # One at a time, so a room is never deleted while its owner is being moved in.
        self._lock = asyncio.Lock()

    # hooks --------------------------------------------------------------

    def room_name(self, display_name: str) -> str:
        raise NotImplementedError

    def room_options(self, guild: discord.Guild) -> dict[str, Any]:
        """Extra create_voice_channel arguments. Without overwrites a room copies its category's."""
        return {}

    async def welcome(self, member: discord.Member, room: discord.VoiceChannel) -> None:
        """Called once the owner is in the new room."""

    # stored state -------------------------------------------------------

    def lobby_id(self) -> int | None:
        raw = self.store.get_setting(self.lobby_key)
        return int(raw) if raw else None

    def rooms(self) -> dict[int, int]:
        raw = self.store.get_setting(self.rooms_key)
        return {int(k): v for k, v in json.loads(raw).items()} if raw else {}

    def _remember(self, channel_id: int, owner_id: int) -> None:
        # Together, or a crash in between would count the room's time in the statistics.
        with self.store.transaction():
            self.store.set_setting(self.rooms_key, json.dumps({**self.rooms(), channel_id: owner_id}))
            if not self.counted:
                self.store.add_excluded_channel(channel_id, time.time())

    def _forget(self, channel_id: int) -> None:
        rooms = self.rooms()
        if rooms.pop(channel_id, None) is not None:
            self.store.set_setting(self.rooms_key, json.dumps(rooms))
            if not self.counted:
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
            self.store.set_setting(self.lobby_key, "")
            if not self.counted:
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
            room = await ui.within(
                CREATE_TIMEOUT_SECONDS,
                member.guild.create_voice_channel(
                    self.room_name(member.display_name),
                    category=lobby.category,
                    reason=self.reason,
                    **self.room_options(member.guild),
                ),
                late=lambda room: room.delete(reason=self.reason),
            )
        except (discord.DiscordException, TimeoutError):
            log.exception("could not create a room (%s)", self.reason)
            return
        self._remember(room.id, member.id)
        # They may have gone elsewhere while the room was being made.
        if member.id not in lobby.voice_states or not await self._move(member, room):
            await self._delete_if_empty(room)
            return
        await self.welcome(member, room)

    async def _move(self, member: discord.Member, room: discord.VoiceChannel) -> bool:
        try:
            await member.move_to(room, reason=self.reason)
        except discord.DiscordException as exc:  # usually: the member already left voice
            log.warning("could not move a member into room %s: %s", room.id, exc)
            return False
        # The response can beat the voice event. Until the event arrives the room looks
        # empty and a queued deletion would remove it.
        for _ in range(MOVE_WAIT_STEPS):
            if member.id in room.voice_states:
                break
            await asyncio.sleep(0.1)
        return True

    async def _delete_if_empty(self, channel: discord.VoiceChannel) -> None:
        # During an outage every room looks empty, and while events are replayed after a
        # reconnect somebody may be inside already. sweep() comes back later.
        if channel.guild.unavailable or not self.bot.online:
            return
        if channel.id in self.rooms() and not has_people(channel):
            await self._delete(channel)

    async def _delete(self, channel: discord.VoiceChannel) -> None:
        try:
            await channel.delete(reason=self.reason)
        except discord.NotFound:
            pass
        except discord.DiscordException:
            log.exception("could not delete room %s; will retry", channel.id)
            return
        self._forget(channel.id)

    async def install(self, category: discord.CategoryChannel) -> str:
        """Create the lobby in `category`, which decides who may enter it."""
        guild = category.guild
        current = guild.get_channel(self.lobby_id() or 0)
        if current is not None:
            return f"이미 있어요: {current.mention}"
        missing = [
            label for name, label in self.needed_permissions if not getattr(guild.me.guild_permissions, name)
        ]
        if missing:
            return f"봇 역할에 권한이 부족해요: {', '.join(missing)}"
        try:
            lobby = await guild.create_voice_channel(self.lobby_name, category=category, reason=self.reason)
        except discord.DiscordException as exc:
            log.exception("could not create the lobby (%s)", self.reason)
            return f"채널을 만들지 못했어요: {exc}"
        self.store.set_setting(self.lobby_key, str(lobby.id))
        if not self.counted:
            self.store.add_excluded_channel(lobby.id, time.time())
        return f"{lobby.mention} 채널을 만들었어요. 들어가면 {self.reason}이 생겨요."
