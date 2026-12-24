"""A channel whose messages disappear after a few seconds."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

import discord
from discord import app_commands

from . import ui
from .anon import erase

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.fleeting")

CHANNEL_KEY = "fleeting_channel"  # "channel ID:when it was set"
SECONDS = 15


class Fleeting:
    def __init__(self, bot: VoiceBot) -> None:
        self.bot = bot
        self.store = bot.store

    def views(self) -> list[discord.ui.LayoutView]:
        return []

    def _setting(self) -> tuple[int, float]:
        channel, _, since = (self.store.get_setting(CHANNEL_KEY) or "0:0").partition(":")
        return int(channel), float(since)

    def channel_id(self) -> int:
        return self._setting()[0]

    def _passing(self, message: discord.Message) -> bool:
        channel_id, since = self._setting()
        # Older messages and pins were there before anybody expected them to go.
        return (
            message.channel.id == channel_id
            and message.created_at.timestamp() >= since
            and not message.pinned
            and not message.is_system()
        )

    async def on_message(self, message: discord.Message) -> None:
        if not self._passing(message):
            return
        await asyncio.sleep(SECONDS)
        await self._erase([message])

    async def _erase(self, messages: list[discord.Message]) -> None:
        try:
            await erase(messages)
        except discord.NotFound:
            pass
        except discord.DiscordException as exc:  # tick() tries again
            log.warning("could not delete passing messages: %s", type(exc).__name__)

    async def tick(self, guild: discord.Guild) -> None:
        """Delete what was left over, such as during a restart."""
        channel = guild.get_channel(self.channel_id())
        if channel is None:
            return
        old = time.time() - 2 * SECONDS
        left = [
            m
            async for m in channel.history(limit=99)
            if self._passing(m) and m.created_at.timestamp() < old
        ]
        if left:
            await self._erase(left)

    def commands(self) -> list[app_commands.Command | app_commands.Group]:
        @app_commands.command(name="비밀설정", description="글이 15초 뒤에 사라지는 채널 (비우면 꺼요)")
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.rename(channel="채널")
        async def channel_command(
            interaction: discord.Interaction, channel: discord.TextChannel | None = None
        ) -> None:
            if channel is None:
                self.store.set_setting(CHANNEL_KEY, "")
                await ui.reply(interaction, "이제 글이 저절로 사라지지 않아요.")
                return
            access = channel.permissions_for(channel.guild.me)
            if not (access.view_channel and access.manage_messages and access.read_message_history):
                raise ui.Refusal(
                    f"{channel.mention}에서 봇에게 채널 보기, 메시지 관리, 메시지 기록 보기 권한을 주세요."
                )
            self.store.set_setting(CHANNEL_KEY, f"{channel.id}:{time.time()}")
            await ui.reply(interaction, f"이제 {channel.mention}에 쓰는 글은 {SECONDS}초 뒤에 사라져요.")

        return [channel_command]
