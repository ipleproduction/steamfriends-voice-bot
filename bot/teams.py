"""팀 나누기: split the people in a voice room into even random teams."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands, ui as dui

from . import ui

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.teams")

TEAM_MARKS = ("🔴", "🔵", "🟢", "🟡", "🟣", "🟠", "🟤", "⚪")
MIN_TEAMS, MAX_TEAMS = 2, len(TEAM_MARKS)
KEEP_SECONDS = 24 * 3600
NETWORK_TIMEOUT_SECONDS = 20
SHUFFLE_TRIES = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams_cards (
    message_id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    room_id INTEGER NOT NULL,
    teams TEXT NOT NULL,  -- JSON: [[user id]]
    created_at REAL NOT NULL
);
"""


def _groups(teams: list[list[int]]) -> set[frozenset[int]]:
    return {frozenset(team) for team in teams}


def split(people: list[int], count: int, previous: list[list[int]] | None = None) -> list[list[int]]:
    """Even random teams, different from the previous ones when chance allows."""
    teams: list[list[int]] = []
    for _ in range(SHUFFLE_TRIES):
        order = random.sample(people, len(people))
        teams = [order[i::count] for i in range(count)]
        if previous is None or _groups(teams) != _groups(previous):
            break
    return teams


def people_in(room: discord.VoiceChannel | discord.StageChannel, count: int) -> list[int]:
    people = [member.id for member in room.members if not member.bot]
    if len(people) < count:
        raise ui.Refusal(
            f"{count}팀으로 나누려면 통화방에 {count}명은 있어야 해요. 지금은 {len(people)}명이에요."
        )
    return people


def refuse_outsiders(
    channel: discord.abc.GuildChannel | discord.Thread, room: discord.VoiceChannel | discord.StageChannel
) -> None:
    """The card names who is in the room, so everyone who can read it must see the room too."""
    if channel.id == room.id:
        return
    guild = room.guild
    readers: list[discord.Member | discord.Role] = [m for m in guild.members if not m.bot]
    if not guild.chunked:
        readers.append(guild.default_role)  # stands in for the members not loaded yet
    for reader in readers:
        if (
            channel.permissions_for(reader).view_channel
            and not room.permissions_for(reader).view_channel
        ):
            raise ui.Refusal(
                "이 채널에는 그 통화방을 볼 수 없는 사람도 있어요. 통화방 채팅에서 **/팀나누기**를 해주세요."
            )


class TeamsCard(ui.Card):
    """`teams` holds the people ready to print."""

    def __init__(
        self, feature: Teams | None, room: str, teams: list[list[str]], *, finished: bool = False
    ) -> None:
        super().__init__()
        self.feature = feature
        total = sum(len(team) for team in teams)
        again = ui.Press("다시 섞기", "teams:again", self._again, emoji="🎲")
        self.fill(
            "⚔️ 팀 나누기",
            f"{room} · {total}명을 {len(teams)}팀으로 나눴어요",
            "\n\n".join(
                f"{TEAM_MARKS[i]} {i + 1}팀 · {len(team)}명\n" + " · ".join(team)
                for i, team in enumerate(teams)
            ),
            color=ui.QUIET if finished else ui.BRAND,
            rows=() if finished else (dui.ActionRow(again),),
            footer=None if finished else "다시 섞으면 지금 통화방에 있는 사람으로 나눠요",
        )

    async def _again(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.feature.shuffle_again(interaction)


class Teams:
    def __init__(self, bot: VoiceBot) -> None:
        self.bot = bot
        self.store = bot.store
        self.store.conn.executescript(SCHEMA)
        # Held while a card is posted or redrawn, so presses are handled one by one.
        self._lock = asyncio.Lock()

    def views(self) -> list[dui.LayoutView]:
        return [TeamsCard(self, "", [])]

    # stored state -------------------------------------------------------

    def _save(self, message_id: int, teams: list[list[int]]) -> None:
        self.store.conn.execute(
            "UPDATE teams_cards SET teams = ? WHERE message_id = ?", (json.dumps(teams), message_id)
        )

    def on_message_delete(self, message_id: int) -> None:
        self.store.conn.execute("DELETE FROM teams_cards WHERE message_id = ?", (message_id,))

    def _card(
        self, guild: discord.Guild, room_id: int, teams: list[list[int]], *, finished: bool = False
    ) -> TeamsCard:
        names = [[ui.who(guild, user_id) for user_id in team] for team in teams]
        room = "통화방" if finished else f"<#{room_id}>"
        return TeamsCard(self, room, names, finished=finished)

    # actions ------------------------------------------------------------

    async def start(self, interaction: discord.Interaction, team_count: int) -> None:
        """Split the caller's voice room and post the card as the answer."""
        voice = interaction.user.voice
        if voice is None or voice.channel is None:
            raise ui.Refusal("먼저 통화방에 들어간 뒤 해주세요. 그 방 사람들로 팀을 나눠요.")
        room = voice.channel
        refuse_outsiders(interaction.channel, room)
        teams = split(people_in(room, team_count), team_count)
        card = self._card(interaction.guild, room.id, teams)
        # Answered before waiting for the lock, which a slow redraw may hold for long.
        await interaction.response.defer(thinking=True)
        async with self._lock:
            refuse_outsiders(interaction.channel, room)  # may have changed while waiting
            try:
                sent = await interaction.followup.send(
                    view=card, allowed_mentions=ui.NO_MENTIONS, wait=True
                )
            finally:
                card.stop()  # see ui.post
            self.store.conn.execute(
                "INSERT INTO teams_cards VALUES (?, ?, ?, ?, ?)",
                (sent.id, interaction.channel_id, room.id, json.dumps(teams), time.time()),
            )

    async def shuffle_again(self, interaction: discord.Interaction) -> None:
        message_id = interaction.message.id
        async with self._lock:
            row = self.store.conn.execute(
                "SELECT room_id, teams FROM teams_cards WHERE message_id = ?", (message_id,)
            ).fetchone()
            room = interaction.guild.get_channel(row[0]) if row else None
            if room is None:
                raise ui.Refusal("끝난 팀 나누기예요. 통화방에서 **/팀나누기**를 새로 해주세요.")
            if interaction.user.id not in room.voice_states:
                raise ui.Refusal(f"{room.mention}에 있는 사람만 다시 섞을 수 있어요.")
            refuse_outsiders(interaction.channel, room)
            before = json.loads(row[1])
            teams = split(people_in(room, len(before)), len(before), before)
            # A request that outlives the wait still lands, so what it shows is stored first.
            self._save(message_id, teams)
            try:
                posted = await self._show(interaction.guild, interaction.message, room.id, teams)
            except TimeoutError:
                raise ui.Refusal("디스코드가 느려요. 새 팀은 잠시 뒤 카드에 보여요.") from None
            except discord.DiscordException:
                self._save(message_id, before)
                raise
            if not posted:
                self.on_message_delete(message_id)

    async def _show(
        self,
        guild: discord.Guild,
        message: discord.Message | discord.PartialMessage,
        room_id: int,
        teams: list[list[int]],
        *,
        finished: bool = False,
    ) -> bool:
        """Redraw a card; call with the lock held. False when the message is gone."""

        async def landed_late(posted: bool) -> None:
            # It may have covered a newer card, which then has to be drawn again.
            async with self._lock:
                row = self.store.conn.execute(
                    "SELECT teams FROM teams_cards WHERE message_id = ?", (message.id,)
                ).fetchone()
                latest = json.loads(row[0]) if row else teams
                if posted and (latest, row is None) != (teams, finished):
                    await self._show(guild, message, room_id, latest, finished=row is None)

        card = self._card(guild, room_id, teams, finished=finished)
        return await ui.within(NETWORK_TIMEOUT_SECONDS, ui.redraw(message, card), late=landed_late)

    # upkeep -------------------------------------------------------------

    async def tick(self, guild: discord.Guild) -> None:
        """Retire the cards whose room is gone, and those a day old."""
        if guild.unavailable:
            return
        rows = self.store.conn.execute(
            "SELECT message_id, channel_id, room_id, created_at FROM teams_cards"
        ).fetchall()
        for message_id, channel_id, room_id, created_at in rows:
            if guild.get_channel(room_id) is None or time.time() - created_at > KEEP_SECONDS:
                try:
                    await self._retire(guild, message_id, channel_id, room_id)
                except Exception:
                    log.exception("could not retire team card %s", message_id)

    async def _retire(
        self, guild: discord.Guild, message_id: int, channel_id: int, room_id: int
    ) -> None:
        async with self._lock:
            row = self.store.conn.execute(
                "SELECT teams FROM teams_cards WHERE message_id = ?", (message_id,)
            ).fetchone()
            if row is None:
                return
            # Dropped first: one attempt is enough, the button refuses without a record.
            self.on_message_delete(message_id)
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                return  # the card was in the room itself
            message = channel.get_partial_message(message_id)
            try:
                await self._show(guild, message, room_id, json.loads(row[0]), finished=True)
            except (discord.DiscordException, OSError) as exc:
                log.warning("could not retire team card %s: %s", message_id, exc)

    # commands -----------------------------------------------------------

    def commands(self) -> list[app_commands.Command[Any, ..., Any] | app_commands.Group]:
        @app_commands.command(name="팀나누기", description="지금 통화방에 있는 사람을 무작위로 팀 나누기")
        @app_commands.guild_only()
        @app_commands.rename(team_count="팀수")
        @app_commands.describe(team_count=f"몇 팀으로 나눌지 ({MIN_TEAMS}~{MAX_TEAMS})")
        async def split_teams(
            interaction: discord.Interaction,
            team_count: app_commands.Range[int, MIN_TEAMS, MAX_TEAMS],
        ) -> None:
            await self.start(interaction, team_count)

        return [split_teams]


def previews() -> dict[str, ui.Card]:
    names = [f"**{name}**" for name in ("민수", "지은", "현우", "서연", "도윤", "하린", "준호")]
    crowd = [f"**이름이아주아주긴친구의별명입니다{n:02d}**" for n in range(1, 100)]
    room = "🔊 민수님의 통화방"
    return {
        "두 팀": TeamsCard(None, room, [names[::2], names[1::2]]),
        "한 명씩": TeamsCard(None, room, [names[:1], names[1:2]]),
        "여덟 팀 가득": TeamsCard(None, room, [crowd[i::MAX_TEAMS] for i in range(MAX_TEAMS)]),
        "끝남": TeamsCard(None, "통화방", [names[::2], names[1::2]], finished=True),
    }
