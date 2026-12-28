"""Join-to-create call rooms for members, and the member count channel.

Rooms copy the category's permissions, so whoever may enter the lobby may enter them.
Unlike guest rooms, they count towards the voice statistics.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Awaitable, Callable

import discord
from discord import app_commands

from . import ui
from .temprooms import TempRooms

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.callroom")

LOBBY_NAME = "➕ㅣ통화방 만들기"
COUNT_KEY = "member_count_channel_id"
LOCKED_KEY = "call_rooms_locked"  # JSON: [channel id]
# Discord allows two channel renames per 10 minutes; discord.py would wait silently.
RENAME_TIMEOUT_SECONDS = 8
COUNT_INTERVAL_SECONDS = 600
MAX_USER_LIMIT = 99

NEEDED_PERMISSIONS = (
    ("view_channel", "채널 보기"),
    ("manage_channels", "채널 관리"),
    ("manage_roles", "역할 관리"),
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

    def __init__(self, bot: VoiceBot) -> None:
        super().__init__(bot)
        self._limits: dict[int, int] = {}  # set by the host, to undo a late tightening

    async def welcome(self, member: discord.Member, room: discord.VoiceChannel) -> None:
        try:
            await ui.post(
                room,
                RoomPanel(self).show(ui.who(member.guild, member.id), room.name, limit=0, locked=False),
            )
        except discord.DiscordException:
            log.exception("could not post in call room %s", room.id)

    # who may do what ----------------------------------------------------

    def require_inside(self, interaction: discord.Interaction) -> discord.VoiceChannel:
        room = interaction.channel
        if room is None or room.id not in self.rooms():
            raise ui.Refusal("이미 사라진 방이에요.")
        if interaction.user.id not in room.voice_states:
            raise ui.Refusal("이 방에 들어와 있는 사람만 쓸 수 있어요.")
        return room

    def require_host(self, interaction: discord.Interaction) -> discord.VoiceChannel:
        """The host decides; once they have left, anyone in the room does."""
        room = self.require_inside(interaction)
        host_id = self.rooms()[room.id]
        if interaction.user.id != host_id and host_id in room.voice_states:
            raise ui.Refusal(f"방 주인 {ui.who(room.guild, host_id)} 님만 바꿀 수 있어요.")
        return room

    # stored state -------------------------------------------------------

    def locked(self, room_id: int) -> bool:
        return room_id in json.loads(self.store.get_setting(LOCKED_KEY) or "[]")

    def _set_locked(self, room_id: int, locked: bool) -> None:
        # Rewritten from the live rooms, so deleted ones drop out.
        kept = {r for r in json.loads(self.store.get_setting(LOCKED_KEY) or "[]") if r in self.rooms()}
        kept = kept | {room_id} if locked else kept - {room_id}
        self.store.set_setting(LOCKED_KEY, json.dumps(sorted(kept)))

    # actions ------------------------------------------------------------

    async def edit(self, room: discord.VoiceChannel, **changes: object) -> None:
        try:
            await ui.within(RENAME_TIMEOUT_SECONDS, room.edit(reason=self.reason, **changes))
        except TimeoutError:
            raise ui.Refusal(
                "방 이름은 10분에 두 번까지만 바로 바뀌어요. 이번 이름은 몇 분 뒤에 바뀔 거예요."
            ) from None

    async def set_limit(self, room: discord.VoiceChannel, limit: int, *, locked: bool = False) -> None:
        await self.edit(room, user_limit=limit)
        self._limits[room.id] = limit
        self._set_locked(room.id, locked)

    async def on_voice(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        left, entered = before.channel, after.channel  # `after` changes while waiting
        if left is not None and left != entered:
            # At once: the free seat must not wait for the other work.
            await asyncio.gather(super().on_voice(member, before, after), self.keep_locked(left))
        else:
            await super().on_voice(member, before, after)

    async def keep_locked(self, room: discord.VoiceChannel) -> None:
        """A locked room is a full one, so take away the seat of whoever left."""
        people = len(room.voice_states)
        if room.id not in self.rooms() or not self.locked(room.id) or not 0 < people < room.user_limit:
            return

        async def settle(_: object) -> None:
            if room.id in self.rooms() and not self.locked(room.id):  # unlocked meanwhile
                await room.edit(reason=self.reason, user_limit=self._limits.get(room.id, 0))

        try:
            request = room.edit(reason=self.reason, user_limit=people)
            await ui.within(RENAME_TIMEOUT_SECONDS, request, late=settle)
            await settle(None)
        except (discord.HTTPException, TimeoutError):
            log.warning("could not tighten locked room %s", room.id, exc_info=True)

    async def sweep(self, guild: discord.Guild) -> None:
        await super().sweep(guild)
        for room_id in self.rooms():
            room = guild.get_channel(room_id)
            if room is not None and not guild.unavailable:
                await self.keep_locked(room)

    async def hand_over(self, room: discord.VoiceChannel, member: discord.Member) -> None:
        if member.id not in room.voice_states:
            raise ui.Refusal("그 사이에 방에서 나갔어요.")
        if room.id not in self.rooms():
            raise ui.Refusal("이미 사라진 방이에요.")
        self._remember(room.id, member.id)

    async def remove(self, room: discord.VoiceChannel, member: discord.Member) -> None:
        """Out of the room, and not back in for as long as it exists."""
        if not room.permissions_for(room.guild.me).manage_roles:
            raise ui.Refusal("봇에게 역할 관리 권한이 없어서 내보낼 수 없어요. 관리자에게 알려 주세요.")
        access = room.overwrites_for(member)
        access.update(connect=False)
        await room.set_permissions(member, overwrite=access, reason=self.reason)
        if member.id in room.voice_states:
            await member.move_to(None, reason=self.reason)

    async def refresh(self, message: discord.Message, room: discord.VoiceChannel, **known: object) -> None:
        """Redraw the panel. `known` holds values Discord has accepted but not echoed yet."""
        state = {"name": room.name, "limit": room.user_limit, **known}
        panel = RoomPanel(self).show(ui.who(room.guild, self.rooms().get(room.id, 0)), locked=self.locked(room.id), **state)
        await ui.redraw(message, panel)


class RoomForm(ui.Form):
    """One text field that changes the room once submitted."""

    def __init__(self, rooms: CallRooms, title: str, label: str, max_length: int, default: str) -> None:
        super().__init__(title=title)
        self.rooms = rooms
        self.field: discord.ui.TextInput = discord.ui.TextInput(max_length=max_length, default=default)
        self.add_item(discord.ui.Label(text=label, component=self.field))

    async def apply(self, room: discord.VoiceChannel, value: str) -> dict[str, object]:
        """Change the room; returns the new values to draw."""
        raise NotImplementedError

    async def on_submit(self, interaction: discord.Interaction) -> None:
        # The member may have left while the form was open.
        room = self.rooms.require_host(interaction)
        await interaction.response.defer()
        known = await self.apply(room, self.field.value.strip())
        await self.rooms.refresh(interaction.message, room, **known)


class NameForm(RoomForm):
    def __init__(self, rooms: CallRooms, room: discord.VoiceChannel) -> None:
        super().__init__(rooms, "방 이름 바꾸기", "새 이름", 100, room.name)

    async def apply(self, room: discord.VoiceChannel, value: str) -> dict[str, object]:
        if not value:
            raise ui.Refusal("이름을 적어주세요.")
        await self.rooms.edit(room, name=value)
        return {"name": value}


class LimitForm(RoomForm):
    def __init__(self, rooms: CallRooms, room: discord.VoiceChannel) -> None:
        current = "0" if rooms.locked(room.id) else str(room.user_limit)
        super().__init__(rooms, "인원 정하기", f"최대 인원 (0이면 제한 없음, 최대 {MAX_USER_LIMIT})", 2, current)

    async def apply(self, room: discord.VoiceChannel, value: str) -> dict[str, object]:
        if not (value.isascii() and value.isdigit()):
            raise ui.Refusal(f"0부터 {MAX_USER_LIMIT}까지 숫자로 적어주세요.")
        await self.rooms.set_limit(room, int(value))
        return {"limit": int(value)}


class PickMember(discord.ui.View):
    """A private menu of the other people in the room."""

    def __init__(
        self,
        room: discord.VoiceChannel,
        me: int,
        placeholder: str,
        chosen: Callable[[discord.Interaction, discord.Member], Awaitable[None]],
    ) -> None:
        super().__init__(timeout=60)
        self.chosen = chosen
        others = [m for m in map(room.guild.get_member, room.voice_states) if m and not m.bot and m.id != me]
        if not others:
            raise ui.Refusal("지금은 방에 다른 사람이 없어요.")
        self.menu: discord.ui.Select = discord.ui.Select(
            placeholder=placeholder,
            options=[
                discord.SelectOption(label=ui.clip(m.display_name, 100), value=str(m.id)) for m in others[:25]
            ],
        )
        self.menu.callback = self._picked
        self.add_item(self.menu)

    async def _picked(self, interaction: discord.Interaction) -> None:
        member = interaction.guild.get_member(int(self.menu.values[0]))
        if member is None:
            raise ui.Refusal("그 사이에 서버에서 나갔어요.")
        await interaction.response.defer()
        await self.chosen(interaction, member)

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await ui.report(interaction, error)


class RoomPanel(ui.Card):
    """The room's control card. Persistent: the custom ids let the buttons survive a restart."""

    def __init__(self, rooms: CallRooms) -> None:
        super().__init__()
        self.rooms = rooms
        self.show("", "", limit=0, locked=False)

    def show(self, host: str, name: str, *, limit: int, locked: bool) -> "RoomPanel":
        lock = (
            ui.Press("열기", "callroom:lock", self.lock, emoji="🔓", style=discord.ButtonStyle.success)
            if locked
            else ui.Press("잠그기", "callroom:lock", self.lock, emoji="🔒")
        )
        self.fill(
            ui.plain(name) or "통화방",
            ui.facts(
                ("주인", host),
                ("인원", "잠긴 동안 그대로" if locked else f"최대 {limit}명" if limit else "제한 없음"),
                ("상태", "🔒 지금 있는 사람만 쓸 수 있어요" if locked else "🔓 누구나 들어올 수 있어요"),
            ),
            color=ui.WARN if locked else ui.GOOD,
            rows=(
                discord.ui.ActionRow(
                    ui.Press("구인", "callroom:party", self.party, emoji="📣", style=discord.ButtonStyle.primary),
                    ui.Press("팀 나누기", "callroom:teams", self.teams, emoji="🎲"),
                    ui.Press("읽어주기", "callroom:tts", self.tts, emoji="🔊"),
                ),
                discord.ui.ActionRow(
                    ui.Press("이름", "callroom:name", self.rename, emoji="✏️"),
                    ui.Press("인원", "callroom:limit", self.limit, emoji="👥"),
                    lock,
                ),
                discord.ui.ActionRow(
                    ui.Press("주인 넘기기", "callroom:host", self.host, emoji="👑"),
                    ui.Press("내보내기", "callroom:remove", self.remove, emoji="🚪"),
                ),
            ),
            footer="모두 나가면 방은 사라져요. 주인이 나가면 남은 사람이 방을 바꿀 수 있어요.",
        )
        return self

    # for everyone in the room -------------------------------------------

    async def party(self, interaction: discord.Interaction) -> None:
        self.rooms.require_inside(interaction)
        await self.rooms.bot.party.start_from_room(interaction)

    async def teams(self, interaction: discord.Interaction) -> None:
        self.rooms.require_inside(interaction)
        await self.rooms.bot.teams.start(interaction, 2)

    async def tts(self, interaction: discord.Interaction) -> None:
        self.rooms.require_inside(interaction)
        await self.rooms.bot.tts.toggle(interaction)

    # for the host -------------------------------------------------------

    async def rename(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(NameForm(self.rooms, self.rooms.require_host(interaction)))

    async def limit(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(LimitForm(self.rooms, self.rooms.require_host(interaction)))

    async def lock(self, interaction: discord.Interaction) -> None:
        # A full room keeps others out without touching anyone's permissions.
        room = self.rooms.require_host(interaction)
        await interaction.response.defer()
        locked = not self.rooms.locked(room.id)
        limit = min(len(room.voice_states), MAX_USER_LIMIT) if locked else 0
        await self.rooms.set_limit(room, limit, locked=locked)
        await self.rooms.refresh(interaction.message, room, limit=limit)

    async def host(self, interaction: discord.Interaction) -> None:
        room, panel = self.rooms.require_host(interaction), interaction.message

        async def chosen(pick: discord.Interaction, member: discord.Member) -> None:
            await self.rooms.hand_over(self._still_host(pick, room), member)
            await self.rooms.refresh(panel, room)
            await pick.edit_original_response(content=f"이제 {ui.who(room.guild, member.id)} 님이 방 주인이에요.", view=None)

        menu = PickMember(room, interaction.user.id, "새 방 주인", chosen)
        await interaction.response.send_message(view=menu, ephemeral=True)

    async def remove(self, interaction: discord.Interaction) -> None:
        room = self.rooms.require_host(interaction)

        async def chosen(pick: discord.Interaction, member: discord.Member) -> None:
            await self.rooms.remove(self._still_host(pick, room), member)
            await pick.edit_original_response(
                content=f"{ui.who(room.guild, member.id)} 님을 내보냈어요. 이 방이 없어질 때까지 다시 못 들어와요.", view=None
            )

        menu = PickMember(room, interaction.user.id, "내보낼 사람", chosen)
        await interaction.response.send_message(view=menu, ephemeral=True)

    def _still_host(self, interaction: discord.Interaction, room: discord.VoiceChannel) -> discord.VoiceChannel:
        # The menu may have been open while the room changed hands.
        host_id = self.rooms.rooms().get(room.id)
        if interaction.user.id not in room.voice_states or (
            host_id != interaction.user.id and host_id in room.voice_states
        ):
            raise ui.Refusal("이제 방 주인이 아니라서 바꿀 수 없어요.")
        return room


class MemberCount:
    """A voice channel nobody can join whose name shows the number of members."""

    def __init__(self, bot: VoiceBot) -> None:
        self.store = bot.store
        self._checked_at = 0.0

    def channel_id(self) -> int | None:
        raw = self.store.get_setting(COUNT_KEY)
        return int(raw) if raw else None

    @staticmethod
    async def name_for(guild: discord.Guild) -> str:
        # Asked afresh: after an outage the cached list can keep members who left.
        members = [m async for m in guild.fetch_members(limit=None)]
        bots = sum(1 for m in members if m.bot)
        return count_name(len(members) - bots, bots)

    def on_channel_delete(self, channel_id: int) -> None:
        if channel_id == self.channel_id():
            self.store.set_setting(COUNT_KEY, "")

    async def refresh(self, guild: discord.Guild) -> None:
        channel = guild.get_channel(self.channel_id() or 0)
        if channel is None or time.time() - self._checked_at < COUNT_INTERVAL_SECONDS:
            return
        self._checked_at = time.time()
        name = await self.name_for(guild)
        if channel.name != name:
            await channel.edit(name=name, reason="인원수")

    async def install(self, category: discord.CategoryChannel) -> str:
        guild = category.guild
        current = guild.get_channel(self.channel_id() or 0)
        if current is not None:
            return f"이미 있어요: {current.mention}"
        overwrites = {target: access for target, access in category.overwrites.items()}
        overwrites.setdefault(guild.default_role, discord.PermissionOverwrite())
        for access in overwrites.values():
            access.update(connect=False)
        # Discord lets a bot edit a voice channel only if it can connect to it.
        overwrites[guild.me] = discord.PermissionOverwrite(view_channel=True, connect=True)
        try:
            channel = await guild.create_voice_channel(
                await self.name_for(guild), category=category, overwrites=overwrites, reason="인원수"
            )
        except discord.DiscordException as exc:
            log.exception("could not create the member count channel")
            return f"채널을 만들지 못했어요: {exc}"
        self.store.set_setting(COUNT_KEY, str(channel.id))
        return f"{channel.mention} 채널을 만들었어요. 인원수는 10분 안에 반영돼요."


def previews() -> dict[str, ui.Card]:
    rooms = CallRooms.__new__(CallRooms)
    return {
        "통화방": RoomPanel(rooms).show("**심심**", "🎮ㅣ심심님의 통화방", limit=0, locked=False),
        "통화방 잠김": RoomPanel(rooms).show("**지민**", "발헤임 보스 잡는 방", limit=4, locked=True),
    }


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
