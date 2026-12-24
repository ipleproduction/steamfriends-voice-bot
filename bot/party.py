"""구인: members look for others to play with.

One form, one card per party. The member list is ordered by joining: the first `size`
people play and everybody after them waits, so a free seat fills itself.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands, ui as dui

from . import ui
from .config import KST

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.party")

CHANNEL_KEY = "party_channel_id"
MIN_SIZE, MAX_SIZE, DEFAULT_SIZE = 2, 20, 4
MAX_GAME_LENGTH = 80
FINISH_AFTER_SECONDS = 4 * 3600
# After downtime a start is still announced within this time, and never later.
START_PING_LIMIT_SECONDS = 15 * 60
KEEP_ENDED_SECONDS = 24 * 3600
NETWORK_TIMEOUT_SECONDS = 20
STEAM_TIMEOUT_SECONDS = 10
MAX_WAITING_SHOWN = 5
# TimeoutError and connection failures are OSErrors.
NETWORK_ERRORS = (discord.DiscordException, OSError)

SCHEMA = """
CREATE TABLE IF NOT EXISTS party_parties (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL,
    message_id INTEGER UNIQUE,  -- NULL only while the card is being posted
    host_id INTEGER NOT NULL,
    game TEXT NOT NULL,
    size INTEGER NOT NULL,
    note TEXT NOT NULL,
    starts_at REAL NOT NULL,
    room_id INTEGER,
    thumbnail TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed', 'finished')),
    full_pinged INTEGER NOT NULL DEFAULT 0,
    start_pinged INTEGER NOT NULL DEFAULT 0,
    dirty INTEGER NOT NULL DEFAULT 0  -- the posted card is older than this row
);
CREATE TABLE IF NOT EXISTS party_members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    party_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    UNIQUE (party_id, user_id)
);
"""


# start time ---------------------------------------------------------------

START_HELP = "시작 시간을 알아듣지 못했어요. **지금**, **21:30**, **9시 반**, **내일 8시**처럼 적어 주세요."
WEEKDAYS = "월화수목금토일"
MORNING, AFTERNOON = ("오전", "아침", "새벽"), ("오후", "점심", "낮", "저녁", "밤")
_CLOCK = re.compile(
    r"(오늘|내일|모레|[월화수목금토일]요일)?"
    r"(오전|아침|새벽|오후|점심|낮|저녁|밤)?"
    r"([0-9]{1,2})(?::([0-9]{2})|시(?:(반)|([0-9]{1,2})분?)?)"
)
_LATER = re.compile(r"(?:([0-9]{1,2})시간)?(?:(반)|([0-9]{1,3})분)?(?:뒤|후|있다가)")
JUST_PASSED = timedelta(minutes=10)
FAR_MORNING = timedelta(hours=6)


def parse_start(text: str, now: datetime) -> datetime:
    """The KST time meant by free text; Refusal when it is unclear or already past."""
    now = now.astimezone(KST)
    flat = re.sub(r"\s+", "", text)
    flat = re.sub(r"(에|쯤|부터|정도|시작)+$", "", flat)
    if flat in ("지금", "지금바로", "바로", "당장"):
        return now
    if later := _LATER.fullmatch(flat):
        hours, half, minutes = later.groups()
        wait = timedelta(hours=int(hours or 0), minutes=30 if half else int(minutes or 0))
        if not wait or (half and not hours) or wait > timedelta(hours=24):
            raise ui.Refusal(START_HELP)
        return now + wait
    clock = _CLOCK.fullmatch(flat)
    if clock is None:
        raise ui.Refusal(START_HELP)
    day, part, hour_text, colon_minute, half, minute_text = clock.groups()
    hour, minute = int(hour_text), 30 if half else int(colon_minute or minute_text or 0)
    if hour > 24 or minute > 59 or (hour == 24 and minute):
        raise ui.Refusal(START_HELP)

    bare = part is None and 1 <= hour <= 12 and not hour_text.startswith("0")
    if part is not None:
        hour = _with_part(part, hour)
    hours = (hour % 12, hour % 12 + 12) if bare else (hour,)

    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if day not in (None, "오늘"):
        # On another day a bare hour means the afternoon or evening.
        time_of_day = timedelta(hours=hours[-1], minutes=minute)
        if day.endswith("요일"):
            ahead = (WEEKDAYS.index(day[0]) - now.weekday()) % 7
            if midnight + timedelta(days=ahead) + time_of_day <= now:
                ahead += 7
        else:
            ahead = 1 if day == "내일" else 2
        return midnight + timedelta(days=ahead) + time_of_day

    candidates = sorted(
        midnight + timedelta(days=ahead, hours=h, minutes=minute)
        for ahead in (-1, 0, 1)  # "밤 1시" of last night may still be ahead
        for h in hours
    )
    for start in candidates:
        if start < now - JUST_PASSED:
            continue
        # "9시" typed at night means tomorrow evening, but "1시" means soon after midnight.
        if bare and 1 <= start.hour < 12 and start - now > FAR_MORNING:
            continue
        # "오늘" still covers the small hours that follow.
        if day == "오늘" and start >= midnight + timedelta(days=1, hours=6):
            break
        return max(start, now)
    raise ui.Refusal("이미 지난 시간이에요. **내일 8시**처럼 앞으로 올 시간을 적어 주세요.")


def _with_part(part: str, hour: int) -> int:
    if part in MORNING:
        if hour > 12:
            raise ui.Refusal(START_HELP)
        return hour % 12
    if part == "밤" and (hour == 12 or hour <= 4):
        return 24 + hour % 12  # after midnight, on the night of that day
    if hour == 0 or (part == "저녁" and hour == 12):
        raise ui.Refusal(START_HELP)
    if hour > 12:
        return hour
    if part in ("점심", "낮") and hour == 11:
        return 11
    return hour % 12 + 12


# records ------------------------------------------------------------------


@dataclass(frozen=True)
class Party:
    id: int
    channel_id: int
    message_id: int | None
    host_id: int
    game: str
    size: int
    note: str
    starts_at: float
    room_id: int | None = None
    thumbnail: str | None = None
    status: str = "open"
    full_pinged: int = 0
    start_pinged: int = 0
    dirty: int = 0


COLUMNS = ", ".join(Party.__dataclass_fields__)


@dataclass(frozen=True)
class Draft:
    """What was typed in the form, kept so that a refused form can be reopened."""

    game: str = ""
    size: int = DEFAULT_SIZE
    start: str = ""
    note: str = ""


# cards --------------------------------------------------------------------


def _numbered(people: list[str]) -> str:
    return "\n".join(f"{number}. {person}" for number, person in enumerate(people, 1))


class PartyCard(ui.Card):
    """A party. `people` are ready to print, in the order they joined, host first."""

    def __init__(self, parties: Parties | None, party: Party, people: list[str]) -> None:
        super().__init__()
        self.parties = parties
        seated, waiting = people[: party.size], people[party.size :]
        free = party.size - len(seated)
        starts = datetime.fromtimestamp(party.starts_at, KST)
        when = f"🕘 {discord.utils.format_dt(starts, 'f')} ({discord.utils.format_dt(starts, 'R')})"
        gauge = f"{ui.bar(len(seated), party.size, min(party.size, 10))}  **{len(seated)}/{party.size}명**"
        rows: tuple[dui.ActionRow, ...] = ()
        if party.status == "open":
            color = ui.GOOD if free else ui.WARN
            state = f"{free}자리 남았어요" if free else "다 모였어요"
            if party.room_id:
                when += f"\n🔊 <#{party.room_id}>"
            rows = (self._buttons(full=not free),)
            footer = (
                "참가를 누르면 바로 들어가요" if free else "대기를 누르면 자리가 날 때 알려드려요"
            )
        else:
            color = ui.QUIET
            state = "모집을 마감했어요" if party.status == "closed" else "모집이 끝났어요"
            footer = None
        members = [f"{person} 👑" if i == 0 else person for i, person in enumerate(seated)]
        blocks = [f"-# 함께하는 사람\n{_numbered(members)}"]
        if waiting:
            text = f"-# 대기\n{_numbered(waiting[:MAX_WAITING_SHOWN])}"
            if len(waiting) > MAX_WAITING_SHOWN:
                text += f"\n외 {len(waiting) - MAX_WAITING_SHOWN}명"
            blocks.append(text)
        if party.note:
            blocks.append(f"💬 {ui.plain(party.note, 200)}")
        self.fill(
            f"🎮 {ui.plain(party.game)}",
            f"{when}\n\n{gauge}\n{state}",
            "\n\n".join(blocks),
            color=color,
            thumbnail=party.thumbnail,
            rows=rows,
            footer=footer,
        )

    def _buttons(self, *, full: bool) -> dui.ActionRow:
        green, blue = discord.ButtonStyle.success, discord.ButtonStyle.primary
        if full:
            join = ui.Press("대기", "party:join", self._join, emoji="⏳", style=blue)
        else:
            join = ui.Press("참가", "party:join", self._join, emoji="✋", style=green)
        return dui.ActionRow(
            join,
            ui.Press("빠지기", "party:leave", self._leave, emoji="👋"),
            ui.Press("통화방", "party:room", self._room, emoji="🔊"),
            ui.Press("마감", "party:close", self._close, emoji="🔒"),
        )

    async def _join(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        place = await self.parties.join(interaction.message.id, interaction.user.id)
        if place:
            await ui.reply(interaction, f"대기 {place}번이에요. 자리가 나면 알려드릴게요.")

    async def _leave(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.parties.leave(interaction.message.id, interaction.user.id)

    async def _room(self, interaction: discord.Interaction) -> None:
        voice = interaction.user.voice
        room_id = voice.channel.id if voice and voice.channel else None
        await interaction.response.defer()
        text = await self.parties.link_room(interaction.message.id, interaction.user.id, room_id)
        await ui.reply(interaction, text)

    async def _close(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.parties.close(
            interaction.message.id, interaction.user.id, interaction.permissions.manage_guild
        )


class PanelCard(ui.Card):
    def __init__(self, parties: Parties | None) -> None:
        super().__init__()
        self.parties = parties
        self.fill(
            "🎮 같이 할 사람 구하기",
            "게임과 시간만 적으면 모집 카드가 올라가요.\n꽉 차거나 시작할 때가 되면 알려드려요.",
            rows=(
                dui.ActionRow(
                    ui.Press(
                        "모집하기",
                        "party:new",
                        self._new,
                        emoji="📣",
                        style=discord.ButtonStyle.primary,
                    )
                ),
            ),
        )

    async def _new(self, interaction: discord.Interaction) -> None:
        await self.parties.open_form(interaction)


class RetryCard(ui.Card):
    """Private answer to a form that could not be used; keeps what was typed."""

    def __init__(
        self, parties: Parties | None, problem: str, draft: Draft, room_id: int | None
    ) -> None:
        super().__init__(timeout=600)
        self.parties, self.draft, self.room_id = parties, draft, room_id
        # A custom id of its own: each of these cards remembers a different draft.
        again = ui.Press(
            "다시 쓰기",
            f"party:again:{uuid.uuid4().hex}",
            self._again,
            emoji="✏️",
            style=discord.ButtonStyle.primary,
        )
        self.fill(
            "✏️ 조금만 고쳐 주세요",
            problem,
            color=ui.WARN,
            rows=(dui.ActionRow(again),),
            footer="적은 내용은 그대로 남아 있어요",
        )

    async def _again(self, interaction: discord.Interaction) -> None:
        await self.parties.open_form(interaction, room_id=self.room_id, draft=self.draft)


class PartyForm(ui.Form):
    def __init__(self, parties: Parties, room_id: int | None, draft: Draft) -> None:
        super().__init__(title="같이 할 사람 구하기")
        self.parties, self.room_id = parties, room_id
        self.game: dui.TextInput = dui.TextInput(
            default=draft.game or None, placeholder="예: 리썰 컴퍼니", max_length=MAX_GAME_LENGTH
        )
        self.size: dui.Select = dui.Select(
            options=[
                discord.SelectOption(label=f"{n}명", value=str(n), default=n == draft.size)
                for n in range(MIN_SIZE, MAX_SIZE + 1)
            ]
        )
        self.start: dui.TextInput = dui.TextInput(
            default=draft.start or None, placeholder="지금, 21:30, 9시 반, 내일 8시", max_length=30
        )
        self.note: dui.TextInput = dui.TextInput(
            default=draft.note or None,
            placeholder="예: 처음이어도 괜찮아요",
            required=False,
            max_length=200,
        )
        self.add_item(dui.Label(text="게임", component=self.game))
        self.add_item(dui.Label(text="인원", description="나를 포함한 전체 인원", component=self.size))
        self.add_item(dui.Label(text="시작", component=self.start))
        self.add_item(dui.Label(text="한마디 (선택)", component=self.note))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        draft = Draft(
            self.game.value.strip(), int(self.size.values[0]), self.start.value, self.note.value.strip()
        )
        try:
            if not draft.game:
                raise ui.Refusal("어떤 게임인지 적어 주세요.")
            starts = parse_start(draft.start, datetime.fromtimestamp(time.time(), KST))
        except ui.Refusal as problem:
            await interaction.response.send_message(
                view=RetryCard(self.parties, str(problem), draft, self.room_id), ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        party = await self.parties.post(interaction, draft, starts.timestamp(), self.room_id)
        await ui.reply(interaction, f"모집 카드를 올렸어요: {self.parties.link(party)}")
        await self.parties.add_thumbnail(party)


# feature ------------------------------------------------------------------


class Parties:
    def __init__(self, bot: VoiceBot) -> None:
        self.bot = bot
        self.store = bot.store
        self.store.conn.executescript(SCHEMA)
        # Held while a change is stored and drawn, so an older card never lands last.
        self._lock = asyncio.Lock()

    def views(self) -> list[dui.LayoutView]:
        # Only the custom ids matter here; the pressed message tells which party it is.
        return [PanelCard(self), PartyCard(self, Party(0, 0, None, 0, "구인", 2, "", 0), [])]

    # stored state -------------------------------------------------------

    def _select(self, where: str, *values: object) -> list[Party]:
        rows = self.store.conn.execute(f"SELECT {COLUMNS} FROM party_parties WHERE {where}", values)
        return [Party(*row) for row in rows.fetchall()]

    def _update(self, party_id: int, **changes: object) -> None:
        names = ", ".join(f"{name} = ?" for name in changes)
        self.store.conn.execute(
            f"UPDATE party_parties SET {names} WHERE id = ?", (*changes.values(), party_id)
        )

    def _delete(self, party_id: int) -> None:
        with self.store.transaction():
            self.store.conn.execute("DELETE FROM party_members WHERE party_id = ?", (party_id,))
            self.store.conn.execute("DELETE FROM party_parties WHERE id = ?", (party_id,))

    def people(self, party_id: int) -> list[int]:
        rows = self.store.conn.execute(
            "SELECT user_id FROM party_members WHERE party_id = ? ORDER BY id", (party_id,)
        )
        return [user_id for (user_id,) in rows.fetchall()]

    def _add(self, party_id: int, user_id: int) -> None:
        self.store.conn.execute(
            "INSERT INTO party_members (party_id, user_id) VALUES (?, ?)", (party_id, user_id)
        )

    def _hosted_by(self, user_id: int) -> Party | None:
        found = self._select(
            "host_id = ? AND status = 'open' AND message_id IS NOT NULL AND starts_at > ?",
            user_id,
            time.time() - FINISH_AFTER_SECONDS,
        )
        return found[0] if found else None

    def _pressed(self, message_id: int) -> Party:
        found = self._select(
            "message_id = ? AND status = 'open' AND starts_at > ?",
            message_id,
            time.time() - FINISH_AFTER_SECONDS,
        )
        if not found:
            raise ui.Refusal("이미 끝난 모집이에요.")
        return found[0]

    def on_message_delete(self, message_id: int) -> None:
        for party in self._select("message_id = ?", message_id):
            self._delete(party.id)

    # opening ------------------------------------------------------------

    async def open_form(
        self,
        interaction: discord.Interaction,
        *,
        room_id: int | None = None,
        draft: Draft = Draft(),
        game: str = "",
    ) -> None:
        """`game` fills in the name, for a caller that already knows it."""
        if game:
            draft = replace(draft, game=ui.clip(game, MAX_GAME_LENGTH))
        current = self._hosted_by(interaction.user.id)
        if current is None:
            await interaction.response.send_modal(PartyForm(self, room_id, draft))
            return
        # The card may have been deleted while the bot was away; drawing it finds out.
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self._lock:
            await self._draw(current.id)
        self._refuse_second(interaction)
        raise ui.Refusal("지워진 모집을 정리했어요. 한 번 더 눌러 주세요.")

    def _refuse_second(self, interaction: discord.Interaction) -> None:
        current = self._hosted_by(interaction.user.id)
        if current is not None:
            raise ui.Refusal(
                f"이미 모집 중이에요: {self.link(current)}\n"
                "새로 모집하려면 그 카드를 먼저 마감해 주세요."
            )

    async def start_from_room(self, interaction: discord.Interaction) -> None:
        """Open the form with the caller's voice room already linked."""
        voice = interaction.user.voice
        if voice is None or voice.channel is None:
            raise ui.Refusal("먼저 통화방에 들어간 뒤 눌러 주세요.")
        await self.open_form(interaction, room_id=voice.channel.id)

    async def post(
        self, interaction: discord.Interaction, draft: Draft, starts_at: float, room_id: int | None
    ) -> Party:
        configured = self.bot.get_channel(int(self.store.get_setting(CHANNEL_KEY) or 0))
        channel = configured or interaction.channel
        async with self._lock:
            self._refuse_second(interaction)
            with self.store.transaction():
                party_id = self.store.conn.execute(
                    "INSERT INTO party_parties"
                    " (channel_id, host_id, game, size, note, starts_at, room_id, start_pinged)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        channel.id,
                        interaction.user.id,
                        draft.game,
                        draft.size,
                        draft.note,
                        starts_at,
                        room_id,
                        # Starting right away: the card itself is the announcement.
                        int(starts_at <= time.time()),
                    ),
                ).lastrowid
                self._add(party_id, interaction.user.id)
            card = self._card(self._select("id = ?", party_id)[0])
            try:
                # Refused below when it takes too long, so a card arriving later must go.
                message = await ui.within(
                    NETWORK_TIMEOUT_SECONDS,
                    ui.post(channel, card),
                    late=lambda message: message.delete(),
                )
            except NETWORK_ERRORS as exc:
                log.warning("could not post a party in %s: %s", channel.id, exc)
                self._delete(party_id)
                raise ui.Refusal(
                    f"{channel.mention}에 카드를 올리지 못했어요. 관리자에게 봇의 채널 권한을 확인해 달라고 해 주세요."
                ) from exc
            self._update(party_id, message_id=message.id)
            return self._select("id = ?", party_id)[0]

    async def add_thumbnail(self, party: Party) -> None:
        """Decoration, fetched after the card is up so that it can neither delay nor stop it."""
        steam = getattr(self.bot, "steam", None)
        if steam is None:
            return
        try:
            async with asyncio.timeout(STEAM_TIMEOUT_SECONDS):
                found = await steam.find(party.game)
        except Exception as exc:
            log.warning("no thumbnail: %s", exc)
            return
        if found is None or not found.image:
            return
        async with self._lock:
            self._update(party.id, thumbnail=found.image, dirty=1)
            if not await self._draw(party.id):
                # Never let a picture Discord rejects block the later updates.
                self._update(party.id, thumbnail=None)

    # buttons ------------------------------------------------------------

    async def join(self, message_id: int, user_id: int) -> int | None:
        """Returns the place on the waiting list, or None with a seat."""
        async with self._lock:
            party = self._pressed(message_id)
            people = self.people(party.id)
            if user_id in people:
                raise ui.Refusal("이미 이름이 올라가 있어요.")
            people.append(user_id)
            filled = len(people) == party.size and not party.full_pinged
            with self.store.transaction():
                self._add(party.id, user_id)
                self._update(party.id, dirty=1, full_pinged=int(party.full_pinged or filled))
            await self._draw(party.id)
            filled = filled and self._is_open(party.id)
        if filled:
            starts = discord.utils.format_dt(datetime.fromtimestamp(party.starts_at, KST), "R")
            await self._ping(party, people, f"다 모였어요! 시작은 {starts}예요.")
        return len(people) - party.size if len(people) > party.size else None

    async def leave(self, message_id: int, user_id: int) -> None:
        async with self._lock:
            party = self._pressed(message_id)
            if user_id == party.host_id:
                raise ui.Refusal("모집한 사람은 빠질 수 없어요. 그만 모으려면 마감을 눌러 주세요.")
            if user_id not in self.people(party.id):
                raise ui.Refusal("아직 참가하지 않았어요.")
            promoted = self._remove(party, {user_id})
            await self._draw(party.id)
            if not self._is_open(party.id):
                return
        await self._ping_promoted(party, promoted)

    def _is_open(self, party_id: int) -> bool:
        """False also after _draw found the card deleted."""
        return bool(self._select("id = ? AND status = 'open'", party_id))

    def _remove(self, party: Party, gone: set[int]) -> list[int]:
        """Returns the members who moved up from the waiting list."""
        before = self.people(party.id)
        after = [user_id for user_id in before if user_id not in gone]
        with self.store.transaction():
            self.store.conn.executemany(
                "DELETE FROM party_members WHERE party_id = ? AND user_id = ?",
                [(party.id, user_id) for user_id in gone],
            )
            self._update(party.id, dirty=1)
        return [user_id for user_id in after[: party.size] if user_id not in before[: party.size]]

    async def link_room(self, message_id: int, user_id: int, room_id: int | None) -> str:
        async with self._lock:
            party = self._pressed(message_id)
            if user_id != party.host_id:
                if party.room_id is None:
                    raise ui.Refusal("아직 정해진 통화방이 없어요. 모집한 사람이 정하면 카드에 보여요.")
                return f"여기로 오세요: <#{party.room_id}>"
            if room_id is None:
                raise ui.Refusal("먼저 통화방에 들어간 뒤 눌러 주세요. 그 방을 카드에 보여드려요.")
            self._update(party.id, room_id=room_id, dirty=1)
            await self._draw(party.id)
        return f"카드에 <#{room_id}> 방을 연결했어요."

    async def close(self, message_id: int, user_id: int, is_manager: bool) -> None:
        async with self._lock:
            party = self._pressed(message_id)
            if user_id != party.host_id and not is_manager:
                raise ui.Refusal("모집한 사람만 마감할 수 있어요.")
            self._update(party.id, status="closed", dirty=1)
            await self._draw(party.id)

    # messages -----------------------------------------------------------

    def link(self, party: Party) -> str:
        guild_id = self.bot.cfg.guild_id
        return f"https://discord.com/channels/{guild_id}/{party.channel_id}/{party.message_id}"

    def _card(self, party: Party) -> PartyCard:
        guild = self.bot.get_guild(self.bot.cfg.guild_id)
        return PartyCard(self, party, [ui.who(guild, user_id) for user_id in self.people(party.id)])

    async def _channel(self, channel_id: int) -> discord.abc.Messageable:
        # Archived threads are not in the cache.
        return self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)

    async def _edit(self, party: Party) -> bool:
        """False when the card is gone."""
        try:
            channel = await self._channel(party.channel_id)
        except discord.NotFound:
            return False
        return await ui.redraw(channel.get_partial_message(party.message_id), self._card(party))

    async def _draw(self, party_id: int) -> bool:
        """Bring the posted card up to date; call with the lock held. A failed card stays
        dirty for the next tick, and the record of a deleted one is dropped."""
        found = self._select("id = ?", party_id)
        if not found:
            return True

        async def landed_late(_: bool) -> None:
            # It may have covered a newer card, so the next tick draws again.
            self._update(party_id, dirty=1)

        try:
            posted = await ui.within(
                NETWORK_TIMEOUT_SECONDS, self._edit(found[0]), late=landed_late
            )
        except NETWORK_ERRORS as exc:
            log.warning("could not update party %s: %s", party_id, exc)
            return False
        if posted:
            self._update(party_id, dirty=0)
        else:
            self._delete(party_id)
        return True

    async def _ping(self, party: Party, user_ids: list[int], text: str) -> None:
        room = f"\n🔊 <#{party.room_id}>" if party.room_id else ""
        names = " ".join(f"<@{user_id}>" for user_id in user_ids)

        async def send() -> None:
            channel = await self._channel(party.channel_id)
            await channel.send(
                f"{names}\n**{ui.plain(party.game)}** {text}{room}\n{self.link(party)}",
                allowed_mentions=discord.AllowedMentions(
                    everyone=False,
                    roles=False,
                    users=[discord.Object(user_id) for user_id in user_ids],
                ),
            )

        try:
            await ui.within(NETWORK_TIMEOUT_SECONDS, send())
        except NETWORK_ERRORS as exc:
            log.warning("could not ping for party %s: %s", party.id, exc)

    async def _ping_promoted(self, party: Party, promoted: list[int]) -> None:
        if promoted:
            await self._ping(party, promoted, "자리가 났어요! 이제 함께할 수 있어요.")

    # upkeep -------------------------------------------------------------

    async def tick(self, guild: discord.Guild) -> None:
        if guild.unavailable:
            return
        async with self._lock:
            # Posting holds the lock, so a row without a message was cut off by a restart.
            for party in self._select("message_id IS NULL"):
                self._delete(party.id)
        long_ago = time.time() - FINISH_AFTER_SECONDS - KEEP_ENDED_SECONDS
        for party in self._select("starts_at < ?", long_ago):
            self._delete(party.id)
        for party in self._select("status = 'open' OR dirty"):
            try:
                await self._advance(party.id, guild)
            except Exception:
                log.exception("could not advance party %s", party.id)

    async def _advance(self, party_id: int, guild: discord.Guild) -> None:
        now = time.time()
        promoted: list[int] = []
        due = starting = False
        async with self._lock:
            found = self._select("id = ?", party_id)
            if not found:
                return
            party = found[0]
            if party.status == "open":
                if now >= party.starts_at + FINISH_AFTER_SECONDS:
                    self._update(party.id, status="finished", dirty=1)
                else:
                    promoted = self._drop_missing(party, guild)
                    due = now >= party.starts_at and not party.start_pinged
                    starting = due and now - party.starts_at <= START_PING_LIMIT_SECONDS
            party = self._select("id = ?", party_id)[0]
            drawn = True
            if party.dirty or starting:
                # Before a start is announced this also finds out whether the card still exists.
                drawn = await self._draw(party.id)
            if party.status != "open" or not self._select("id = ?", party_id):
                return
            if starting and not drawn:
                due = starting = False  # not sure about the card: the next tick tries again
        await self._ping_promoted(party, promoted)
        if not due:
            return
        async with self._lock:
            # Read again: the party may have been closed or left during that ping.
            found = self._select("id = ? AND status = 'open' AND NOT start_pinged", party_id)
            if not found:
                return
            party = found[0]
            # Stored first: a restart may lose this ping but never repeats it.
            self._update(party.id, start_pinged=1)
            seated = self.people(party.id)[: party.size]
        if starting:
            await self._ping(party, seated, "시작할 시간이에요!")

    def _drop_missing(self, party: Party, guild: discord.Guild) -> list[int]:
        """Forget a deleted room and people who left the server."""
        if party.room_id and guild.get_channel(party.room_id) is None:
            self._update(party.id, room_id=None, dirty=1)
        if not guild.chunked:
            return []  # the member list is not complete yet
        gone = {user_id for user_id in self.people(party.id) if guild.get_member(user_id) is None}
        if party.host_id in gone:
            self._update(party.id, status="closed", dirty=1)
            return []
        return self._remove(party, gone) if gone else []

    # commands -----------------------------------------------------------

    def commands(self) -> list[app_commands.Command[Any, ..., Any] | app_commands.Group]:
        @app_commands.command(name="구인", description="같이 게임할 사람 구하기")
        @app_commands.guild_only()
        async def recruit(interaction: discord.Interaction) -> None:
            await self.open_form(interaction)

        settings = app_commands.Group(
            name="구인설정",
            description="같이 할 사람 구하기 설정",
            guild_only=True,
            default_permissions=discord.Permissions(manage_guild=True),
        )

        @settings.command(name="채널", description="모집 카드가 올라갈 채널 정하기")
        @app_commands.rename(channel="채널")
        async def set_channel(
            interaction: discord.Interaction, channel: discord.TextChannel
        ) -> None:
            access = channel.permissions_for(interaction.guild.me)
            if not (access.view_channel and access.send_messages):
                raise ui.Refusal(f"봇이 {channel.mention}에 글을 쓸 수 없어요. 채널 권한을 먼저 열어 주세요.")
            self.store.set_setting(CHANNEL_KEY, str(channel.id))
            await ui.reply(interaction, f"이제 모집 카드는 {channel.mention}에 올라가요.")

        @settings.command(name="버튼", description="모집하기 버튼을 채널에 올리기")
        @app_commands.rename(channel="채널")
        async def post_panel(
            interaction: discord.Interaction, channel: discord.TextChannel
        ) -> None:
            await interaction.response.defer(ephemeral=True)
            try:
                await ui.post(channel, PanelCard(self))
            except discord.DiscordException as exc:
                log.warning("could not post the party panel: %s", exc)
                raise ui.Refusal(
                    f"{channel.mention}에 올리지 못했어요. 봇의 채널 권한을 확인해 주세요."
                ) from exc
            await ui.reply(interaction, f"{channel.mention}에 모집하기 버튼을 올렸어요.")

        return [recruit, settings]


def previews() -> dict[str, ui.Card]:
    soon = time.time() + 2 * 3600
    names = ["민수", "지은", "현우", "서연", "도윤", "하린", "준호", "유나", "태민", "소희"]

    def show(people: list[str], **changes: Any) -> PartyCard:
        base: dict[str, Any] = dict(
            id=1, channel_id=1, message_id=1, host_id=1, game="리썰 컴퍼니", size=4,
            note="처음이어도 괜찮아요. 마이크만 있으면 돼요!", starts_at=soon,
        )  # fmt: skip
        return PartyCard(None, Party(**{**base, **changes}), [f"**{name}**" for name in people])

    make: dict[str, Callable[[], ui.Card]] = {
        "구인 버튼": lambda: PanelCard(None),
        "방금 올림": lambda: show(names[:1], note=""),
        "모집 중": lambda: show(
            names[:3],
            thumbnail="https://cdn.cloudflare.steamstatic.com/steam/apps/1966720/header.jpg",
        ),
        "꽉 참과 대기": lambda: show(names[:6]),
        "마감": lambda: show(names[:3], status="closed"),
        "끝남": lambda: show(names[:4], status="finished", starts_at=time.time() - 5 * 3600),
        "가장 긴 글": lambda: show(
            [f"이름이아주아주긴친구의별명입니다{n:02d}" for n in range(1, 46)],
            game="세상에서가장긴게임이름" * 7,
            size=MAX_SIZE,
            note="같이 재미있게 놀아요 " * 16,
        ),
        "다시 쓰기": lambda: RetryCard(None, START_HELP, Draft("리썰 컴퍼니", 4, "이따가"), None),
    }
    return {name: build() for name, build in make.items()}
