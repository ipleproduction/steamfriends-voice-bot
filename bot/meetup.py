"""Meetups ("일정") and polls that find a date for one.

A card's message id is the key of its record, so a press finds its record after a restart.
State changes are single synchronous transactions; only drawing a card and pinging wait for
Discord. Drawing always shows the newest state, so presses that arrive together are safe.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import types
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Callable, Iterable
from weakref import WeakValueDictionary

import discord
from discord import app_commands
from discord.utils import format_dt

from . import ui
from .config import KST
from .when import WEEKDAYS, parse_when

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.meetup")

CHANNEL_KEY = "meetup_channel_id"
CLOSE_AFTER_SECONDS = 3 * 3600
KEEP_SECONDS = 30 * 86400
# column, how long before the start, how late the reminder may still go out
REMINDERS = (("day_done", 86400, 3 * 3600), ("hour_done", 3600, 1800))
THREAD_ARCHIVE_MINUTES = 7 * 24 * 60
MAX_SLOTS = 8
NAMES_LENGTH = 1800  # characters of names per card, to stay below the text limit
PINGS_PER_MESSAGE = 70
LIST_SHOWN = 10
LIST_CHANNELS = 20  # channels looked at for one list
LIST_WAIT_SECONDS = 5
REDRAW_RETRY_SECONDS = 600  # after Discord refused an edit

SCHEMA = """
CREATE TABLE IF NOT EXISTS meetup_events (
    id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    thread_id INTEGER,
    creator_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    starts_at REAL NOT NULL,
    place TEXT NOT NULL,
    capacity INTEGER,
    about TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'done', 'cancelled')),
    day_done INTEGER NOT NULL,
    hour_done INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS meetup_answers (
    position INTEGER PRIMARY KEY,
    event_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    answer TEXT NOT NULL CHECK (answer IN ('yes', 'wait', 'maybe', 'no')),
    UNIQUE (event_id, user_id)
);
CREATE TABLE IF NOT EXISTS meetup_polls (
    id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    creator_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    slots TEXT NOT NULL,
    ends_at REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'done', 'expired')),
    chosen INTEGER,
    event_url TEXT,
    passed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meetup_votes (
    poll_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    slot INTEGER NOT NULL,
    PRIMARY KEY (poll_id, user_id, slot)
);
CREATE TABLE IF NOT EXISTS meetup_stale (
    id INTEGER PRIMARY KEY,
    version INTEGER NOT NULL
);
"""

NEEDED_PERMISSIONS = (("view_channel", "채널 보기"), ("send_messages", "메시지 보내기"))
THREAD_PERMISSIONS = (
    ("create_public_threads", "공개 스레드 만들기"),
    ("send_messages_in_threads", "스레드에서 메시지 보내기"),
)


@dataclass(frozen=True)
class Event:
    id: int
    channel_id: int
    thread_id: int | None
    creator_id: int
    title: str
    starts_at: float
    place: str
    capacity: int | None
    about: str
    state: str = "open"
    day_done: int = 0
    hour_done: int = 0
    answers: tuple[tuple[int, str], ...] = ()  # (user id, answer), oldest first

    def who(self, *answers: str) -> list[int]:
        return [user_id for user_id, answer in self.answers if answer in answers]


@dataclass(frozen=True)
class Poll:
    id: int
    channel_id: int
    creator_id: int
    title: str
    slots: tuple[int, ...]
    state: str = "open"
    chosen: int | None = None
    event_url: str | None = None
    votes: tuple[tuple[int, int], ...] = ()  # (user id, slot)

    def voters(self, slot: int) -> list[int]:
        return [user_id for user_id, voted in self.votes if voted == slot]

    def best(self, now: float) -> int | None:
        """The coming slot with the most votes, the earliest of equals."""
        coming = [slot for slot in self.slots if slot > now]
        return max(coming, key=lambda slot: (len(self.voters(slot)), -slot), default=None)


@dataclass(frozen=True)
class Draft:
    """What a member typed into the event form."""

    title: str = ""
    when: str = ""
    place: str = ""
    capacity: str = ""
    about: str = ""


@dataclass(frozen=True)
class Plan:
    """A draft that has been understood. starts_at None: the time was left as it was."""

    title: str
    starts_at: float | None
    place: str
    capacity: int | None = None
    about: str = ""


class BadInput(ui.Refusal):
    """Something typed into a form cannot be used; the form can be opened again."""


# text -----------------------------------------------------------------------


def _full_time(at: float) -> str:
    moment = datetime.fromtimestamp(at, KST)
    return f"**{format_dt(moment, 'F')}** · {format_dt(moment, 'R')}"


def when_text(at: float) -> str:
    """Editable form of a time; parse_when reads it back unchanged."""
    return datetime.fromtimestamp(at, KST).strftime("%Y-%m-%d %H:%M")


def slot_label(at: float) -> str:
    """For menus, where Discord does not render its own time format."""
    t = datetime.fromtimestamp(at, KST)
    half = "오전" if t.hour < 12 else "오후"
    return f"{t.month}월 {t.day}일 ({WEEKDAYS[t.weekday()]}) {half} {t.hour % 12 or 12}:{t.minute:02d}"


def _names(names: list[str], room: int) -> str:
    """As many names as fit, then how many more there are."""
    shown: list[str] = []
    for name in names:
        room -= len(name) + 2
        if room < 0:
            break
        shown.append(name)
    hidden = len(names) - len(shown)
    return ", ".join(shown) + (f" 외 {hidden}명" if hidden else "")


def _people(event: Event, guild: discord.Guild | None) -> str:
    groups = [("✅ 참석", "yes"), ("⏳ 대기", "wait"), ("🤔 미정", "maybe"), ("🙅 불참", "no")]
    parts, room = [], NAMES_LENGTH
    for label, answer in groups:
        names = [ui.who(guild, user_id) for user_id in event.who(answer)]
        if answer == "wait" and not names:
            continue
        total = f"/{event.capacity}" if answer == "yes" and event.capacity else ""
        part = f"{label} {len(names)}{total}"
        if names:
            text = _names(names, room)
            room = max(0, room - len(text))
            part += f"\n{text}"
        parts.append(part)
    return "\n".join(parts)


def _about(text: str) -> str:
    lines = [ui.plain(line, 500) for line in text.splitlines() if line.strip()]
    return "\n".join(lines[:15])


# cards ----------------------------------------------------------------------


class EventCard(ui.Card):
    """Without an event it only carries the buttons, for bot.add_view()."""

    def __init__(
        self, meetups: Meetups | None, event: Event | None, guild: discord.Guild | None = None
    ) -> None:
        super().__init__()

        def answer(choice: str) -> Callable:
            async def handler(interaction: discord.Interaction) -> None:
                await meetups.answer(interaction, choice)

            return handler

        async def edit(interaction: discord.Interaction) -> None:
            await meetups.open_edit(interaction)

        async def cancel(interaction: discord.Interaction) -> None:
            await meetups.open_cancel(interaction)

        rows = (
            discord.ui.ActionRow(
                ui.Press("참석", "meetup:yes", answer("yes"), emoji="✅", style=discord.ButtonStyle.success),
                ui.Press("미정", "meetup:maybe", answer("maybe"), emoji="🤔"),
                ui.Press("불참", "meetup:no", answer("no"), emoji="🙅"),
            ),
            discord.ui.ActionRow(
                ui.Press("고치기", "meetup:edit", edit, emoji="✏️"),
                ui.Press("일정 취소", "meetup:cancel", cancel, emoji="🗑️"),
            ),
        )
        if event is None:
            self.fill("일정", rows=rows)
            return
        full = event.capacity is not None and len(event.who("yes")) >= event.capacity
        emoji, note, color = {
            "open": ("📅", "", ui.WARN if full else ui.GOOD),
            "done": ("🏁", "끝난 일정이에요.\n", ui.QUIET),
            "cancelled": ("🚫", "취소된 일정이에요.\n", ui.BAD),
        }[event.state]
        about = _about(event.about)
        footer = f"{ui.who(guild, event.creator_id)} 님이 만들었어요."
        if event.state == "open":
            if full:
                footer += " 자리가 나면 대기 순서대로 알려 드려요."
            footer += " 참석하면 하루 전과 한 시간 전에 알려 드려요."
        self.fill(
            f"{emoji} {ui.plain(event.title, 60)}",
            f"{note}{_full_time(event.starts_at)}\n📍 {ui.plain(event.place)}"
            + (f"\n\n{about}" if about else ""),
            _people(event, guild),
            color=color,
            rows=rows if event.state == "open" else (),
            footer=footer,
        )


class PollCard(ui.Card):
    """Without a poll it only carries the menu and button, for bot.add_view()."""

    def __init__(
        self,
        meetups: Meetups | None,
        poll: Poll | None,
        now: float = 0,
        guild: discord.Guild | None = None,
    ) -> None:
        super().__init__()
        coming = [slot for slot in poll.slots if slot > now] if poll else [0]
        menu: discord.ui.Select = discord.ui.Select(
            custom_id="meetup:vote",
            placeholder="되는 날을 모두 골라 주세요",
            min_values=0,
            max_values=max(1, len(coming)),
            options=[discord.SelectOption(label=slot_label(s), value=str(s)) for s in coming or [0]],
        )

        async def vote(interaction: discord.Interaction) -> None:
            await meetups.vote(interaction, [int(value) for value in menu.values])

        async def confirm(interaction: discord.Interaction) -> None:
            await meetups.open_confirm(interaction)

        menu.callback = vote  # type: ignore[method-assign]
        rows = (
            discord.ui.ActionRow(menu),
            discord.ui.ActionRow(
                ui.Press("확정", "meetup:confirm", confirm, emoji="📌", style=discord.ButtonStyle.primary)
            ),
        )
        if poll is None:
            self.fill("날짜 투표", rows=rows)
            return
        people = len({user_id for user_id, _ in poll.votes})
        if poll.state == "done" and poll.chosen is not None:
            head = f"{_full_time(poll.chosen)}\n이날로 정했어요. [일정 보러 가기]({poll.event_url})"
        elif poll.state == "expired":
            head = "후보 날짜가 모두 지나서 투표를 마쳤어요."
        else:
            head = "아래에서 되는 날을 모두 골라 주세요. 다시 고르면 바뀌어요."
        is_open = poll.state == "open" and bool(coming)
        self.fill(
            f"🗳️ {ui.plain(poll.title, 60)}",
            head,
            self._slots(poll, people, now, guild),
            color=ui.BRAND if is_open else ui.QUIET,
            rows=rows if is_open else (),
            footer=f"{people}명이 골랐어요. {ui.who(guild, poll.creator_id)} 님이 확정하면 일정이 만들어져요."
            if is_open
            else f"{people}명이 골랐어요.",
        )

    @staticmethod
    def _slots(poll: Poll, people: int, now: float, guild: discord.Guild | None) -> str:
        best = poll.chosen or poll.best(now)
        parts = []
        for slot in poll.slots:
            voters = poll.voters(slot)
            mark = "⭐ " if slot == best and voters else ""
            late = " (지난 날짜)" if poll.state == "open" and slot <= now else ""
            part = f"{mark}**{format_dt(datetime.fromtimestamp(slot, KST), 'F')}**{late}"
            part += f"\n{ui.bar(len(voters), people)} {len(voters)}명"
            if voters:
                part += f"\n{_names([ui.who(guild, v) for v in voters], NAMES_LENGTH // len(poll.slots))}"
            parts.append(part)
        return "\n\n".join(parts)


class AskCancelCard(ui.Card):
    """Private question before a meetup is called off."""

    def __init__(self, meetups: Meetups | None, event: Event) -> None:
        super().__init__(timeout=600)

        async def confirm(interaction: discord.Interaction) -> None:
            await meetups.cancel(interaction, event.id)

        self.fill(
            "🗑️ 이 일정을 취소할까요?",
            f"**{ui.plain(event.title, 60)}**\n참석하거나 기다리는 사람에게 취소됐다고 알려요."
            "\n내 참석만 빼려면 카드에서 참석을 한 번 더 눌러 주세요.",
            color=ui.WARN,
            rows=(
                discord.ui.ActionRow(
                    ui.Press(
                        "취소하기", "meetup:cancel-yes", confirm, emoji="🗑️", style=discord.ButtonStyle.danger
                    )
                ),
            ),
        )


class RetryCard(ui.Card):
    """Private answer to a form that could not be read; keeps what was typed."""

    def __init__(self, problem: str, again: Callable[[], ui.Form]) -> None:
        super().__init__(timeout=600)

        async def reopen(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(again())

        self.fill(
            "✏️ 조금만 고쳐 주세요",
            f"{problem}\n적은 내용은 그대로 있어요.",
            color=ui.WARN,
            rows=(
                discord.ui.ActionRow(
                    ui.Press(
                        "다시 쓰기", "meetup:retry", reopen, emoji="✏️", style=discord.ButtonStyle.primary
                    )
                ),
            ),
        )


def notice(text: str, event: Event, url: str, user_ids: list[int]) -> str:
    """A plain message that pings people about an event."""
    people = " ".join(f"<@{user_id}>" for user_id in user_ids)
    return (
        f"{people}\n{text}\n**{ui.plain(event.title, 60)}** · {_full_time(event.starts_at)}"
        f"\n[카드 보기]({url})"
    )


def list_card(events: list[Event], url: Callable[[Event], str]) -> ui.Card:
    if not events:
        return ui.card(
            "📅 다가오는 일정",
            "아직 잡힌 일정이 없어요.\n`/일정 만들기`로 하나 열어 보세요. 날짜가 고민이면 `/일정 투표`가 좋아요.",
            color=ui.QUIET,
        )
    blocks = [
        f"**{ui.plain(event.title, 60)}**\n{_full_time(event.starts_at)}\n"
        f"📍 {ui.plain(event.place, 40)} · 참석 {len(event.who('yes'))}명 · [카드 보기]({url(event)})"
        for event in events[:LIST_SHOWN]
    ]
    more = len(events) - LIST_SHOWN
    return ui.card("📅 다가오는 일정", "\n\n".join(blocks), footer=f"이 뒤로 {more}개가 더 있어요." if more > 0 else None)


# forms ----------------------------------------------------------------------


class RetryForm(ui.Form):
    def again(self) -> ui.Form:
        """A new form holding what was typed."""
        raise NotImplementedError

    def field(self, label: str, value: str, *, hint: str | None = None, **options: object) -> discord.ui.TextInput:
        component: discord.ui.TextInput = discord.ui.TextInput(default=value or None, **options)
        self.add_item(discord.ui.Label(text=label, description=hint, component=component))
        return component

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        if not isinstance(error, BadInput) or interaction.response.is_done():
            await super().on_error(interaction, error)
            return
        await interaction.response.send_message(
            view=RetryCard(str(error), self.again), ephemeral=True, allowed_mentions=ui.NO_MENTIONS
        )


def _needed(value: str, what: str) -> str:
    if not value.strip():
        raise BadInput(f"{what} 적어 주세요.")
    return value.strip()


def _read_time(text: str, now: float) -> float:
    try:
        return parse_when(text, datetime.fromtimestamp(now, KST)).timestamp()
    except ValueError as exc:
        raise BadInput(str(exc)) from exc


def _read_capacity(text: str) -> int | None:
    if not text.strip():
        return None
    match = re.fullmatch(r"(\d{1,2})\s*명?", text.strip())
    if match is None or int(match[1]) == 0:
        raise BadInput("정원은 1부터 99까지 숫자로 적어 주세요. 제한이 없으면 비워 두세요.")
    return int(match[1])


class EventForm(RetryForm):
    def __init__(self, meetups: Meetups, draft: Draft = Draft(), event: Event | None = None) -> None:
        super().__init__(title="일정 고치기" if event else "일정 만들기")
        self.meetups, self.event = meetups, event
        self.name = self.field("제목", draft.title, max_length=60, placeholder="연말 저녁 모임")
        self.when = self.field(
            "언제",
            draft.when,
            hint="오전, 오후를 안 적으면 오후로 볼게요.",
            max_length=40,
            placeholder="토요일 저녁 7시, 12/28 19:00",
        )
        self.place = self.field("어디서", draft.place, max_length=100, placeholder="강남역 11번 출구, 음성방")
        self.capacity = self.field(
            "정원", draft.capacity, hint="비워 두면 제한이 없어요.", max_length=4, required=False, placeholder="6"
        )
        self.about = self.field(
            "설명",
            draft.about,
            max_length=500,
            required=False,
            style=discord.TextStyle.paragraph,
            placeholder="회비, 준비물, 할 게임",
        )

    def draft(self) -> Draft:
        return Draft(
            self.name.value, self.when.value, self.place.value, self.capacity.value, self.about.value
        )

    def again(self) -> EventForm:
        return EventForm(self.meetups, self.draft(), self.event)

    def read(self, now: float) -> Plan:
        draft = self.draft()
        # Untouched, so that details can still be corrected once the meetup has started.
        untouched = self.event is not None and draft.when.strip() == when_text(self.event.starts_at)
        return Plan(
            title=_needed(draft.title, "제목을"),
            starts_at=None if untouched else _read_time(draft.when, now),
            place=_needed(draft.place, "어디서 만날지"),
            capacity=_read_capacity(draft.capacity),
            about=draft.about.strip(),
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        plan = self.read(self.meetups.clock())
        if self.event is None:
            await self.meetups.create(interaction, plan)
        else:
            await self.meetups.change(interaction, self.event.id, plan)


class PollForm(RetryForm):
    def __init__(self, meetups: Meetups, title: str = "", slots: str = "") -> None:
        super().__init__(title="날짜 투표 만들기")
        self.meetups = meetups
        self.name = self.field("제목", title, max_length=60, placeholder="스키장 같이 가요")
        self.slots = self.field(
            "후보 날짜",
            slots,
            hint=f"한 줄에 하나씩, {MAX_SLOTS}개까지 적어 주세요.",
            max_length=400,
            style=discord.TextStyle.paragraph,
            placeholder="토요일 저녁 7시\n일요일 오후 2시\n1/9 19:00",
        )

    def again(self) -> PollForm:
        return PollForm(self.meetups, self.name.value, self.slots.value)

    def read(self, now: float) -> tuple[str, list[int]]:
        title = _needed(self.name.value, "제목을")
        lines = [line.strip().lstrip("-•* ") for line in self.slots.value.splitlines()]
        found = set()
        for line in filter(None, lines):
            try:
                found.add(int(_read_time(line, now)))
            except BadInput as exc:
                raise BadInput(f"“{ui.plain(line, 40)}”: {exc}") from exc
        if not 2 <= len(found) <= MAX_SLOTS:
            raise BadInput(f"서로 다른 후보 날짜를 2개에서 {MAX_SLOTS}개까지 적어 주세요.")
        return title, sorted(found)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        title, slots = self.read(self.meetups.clock())
        await self.meetups.create_poll(interaction, title, slots)


class ConfirmForm(RetryForm):
    def __init__(self, meetups: Meetups, poll: Poll, place: str = "", chosen: int | None = None) -> None:
        super().__init__(title="날짜 확정")
        self.meetups, self.poll = meetups, poll
        now = meetups.clock()
        default = chosen or poll.best(now)
        self.slot: discord.ui.Select = discord.ui.Select(
            options=[
                discord.SelectOption(
                    label=slot_label(slot),
                    value=str(slot),
                    description=f"{len(poll.voters(slot))}명이 된대요",
                    default=slot == default,
                )
                for slot in poll.slots
                if slot > now
            ]
        )
        self.add_item(
            discord.ui.Label(text="날짜", description="가장 많이 고른 날을 골라 뒀어요.", component=self.slot)
        )
        self.place = self.field("어디서", place, max_length=100, placeholder="강남역 11번 출구, 음성방")

    def again(self) -> ConfirmForm:
        return ConfirmForm(self.meetups, self.poll, self.place.value, int(self.slot.values[0]))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        place = _needed(self.place.value, "어디서 만날지")
        await self.meetups.confirm(interaction, self.poll.id, int(self.slot.values[0]), place)


# feature --------------------------------------------------------------------


def _may_manage(interaction: discord.Interaction, creator_id: int, hint: str = "") -> None:
    if interaction.user.id != creator_id and not interaction.permissions.manage_events:
        raise ui.Refusal(f"만든 사람이나 관리자만 할 수 있어요.{hint}")


async def _acknowledge(interaction: discord.Interaction, **options: bool) -> None:
    """Defer after a change was stored. Failing must not keep others from hearing of it."""
    try:
        await interaction.response.defer(**options)
    except discord.HTTPException as exc:
        log.warning("could not acknowledge a press: %s", exc)


def _missing(channel: discord.abc.GuildChannel | discord.Thread, wanted: Iterable[tuple[str, str]]) -> list[str]:
    permissions = channel.permissions_for(channel.guild.me)
    return [label for name, label in wanted if not getattr(permissions, name)]


class Meetups:
    def __init__(self, bot: VoiceBot, clock: Callable[[], float] = time.time) -> None:
        self.bot = bot
        self.store = bot.store
        self.conn = bot.store.conn
        self.clock = clock
        self.conn.executescript(SCHEMA)
        self._redraw_after: dict[int, float] = {}
        self._draw_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self._confirming: set[int] = set()

    def views(self) -> list[discord.ui.LayoutView]:
        return [EventCard(self, None), PollCard(self, None)]

    # stored state -------------------------------------------------------

    def event(self, event_id: int) -> Event | None:
        row = self.conn.execute(
            "SELECT id, channel_id, thread_id, creator_id, title, starts_at, place, capacity,"
            " about, state, day_done, hour_done FROM meetup_events WHERE id = ?",
            (event_id,),
        ).fetchone()
        if row is None:
            return None
        answers = self.conn.execute(
            "SELECT user_id, answer FROM meetup_answers WHERE event_id = ? ORDER BY position",
            (event_id,),
        ).fetchall()
        return Event(*row, answers=tuple(answers))

    def poll(self, poll_id: int) -> Poll | None:
        row = self.conn.execute(
            "SELECT id, channel_id, creator_id, title, slots, state, chosen, event_url"
            " FROM meetup_polls WHERE id = ?",
            (poll_id,),
        ).fetchone()
        if row is None:
            return None
        votes = self.conn.execute(
            "SELECT user_id, slot FROM meetup_votes WHERE poll_id = ? ORDER BY rowid", (poll_id,)
        ).fetchall()
        return Poll(*row[:4], tuple(json.loads(row[4])), *row[5:], votes=tuple(votes))

    def _open_ids(self, table: str) -> list[int]:
        return [row[0] for row in self.conn.execute(f"SELECT id FROM {table} WHERE state = 'open'")]

    def upcoming(self) -> list[Event]:
        events = (self.event(event_id) for event_id in self._open_ids("meetup_events"))
        now = self.clock()
        live = [e for e in events if e is not None and now < e.starts_at + CLOSE_AFTER_SECONDS]
        return sorted(live, key=lambda e: e.starts_at)

    def _open_event(self, event_id: int) -> Event:
        event = self.event(event_id)
        if event is None:
            raise ui.Refusal("이 일정은 더 이상 없어요.")
        if event.state == "cancelled":
            raise ui.Refusal("취소된 일정이에요.")
        if event.state == "done" or self.clock() >= event.starts_at + CLOSE_AFTER_SECONDS:
            raise ui.Refusal("이미 끝난 일정이에요.")
        return event

    def _open_poll(self, poll_id: int) -> Poll:
        poll = self.poll(poll_id)
        if poll is None:
            raise ui.Refusal("이 투표는 더 이상 없어요.")
        if poll.state != "open" or poll.best(self.clock()) is None:
            raise ui.Refusal("이미 끝난 투표예요.")
        if poll_id in self._confirming:
            raise ui.Refusal("지금 날짜를 확정하고 있어요. 곧 일정 카드가 올라와요.")
        return poll

    def _forget(self, record_id: int) -> None:
        with self.store.transaction():
            self.conn.execute("DELETE FROM meetup_events WHERE id = ?", (record_id,))
            self.conn.execute("DELETE FROM meetup_answers WHERE event_id = ?", (record_id,))
            self.conn.execute("DELETE FROM meetup_polls WHERE id = ?", (record_id,))
            self.conn.execute("DELETE FROM meetup_votes WHERE poll_id = ?", (record_id,))
            self.conn.execute("DELETE FROM meetup_stale WHERE id = ?", (record_id,))
        self._redraw_after.pop(record_id, None)

    def _touch(self, record_id: int) -> None:
        """Mark a card as not showing the stored state; belongs in the same transaction."""
        self.conn.execute(
            "INSERT INTO meetup_stale (id, version) VALUES (?, 1)"
            " ON CONFLICT(id) DO UPDATE SET version = version + 1",
            (record_id,),
        )

    def _seat_waiting(self, event_id: int) -> list[int]:
        """Give free seats to those who have waited longest; returns them."""
        event = self.event(event_id)
        if event is None:
            return []
        waiting = event.who("wait")
        if event.capacity is not None:
            waiting = waiting[: max(0, event.capacity - len(event.who("yes")))]
        for user_id in waiting:
            self.conn.execute(
                "UPDATE meetup_answers SET answer = 'yes' WHERE event_id = ? AND user_id = ?",
                (event_id, user_id),
            )
        return waiting

    # drawing and pinging ------------------------------------------------

    def _guild(self) -> discord.Guild | None:
        return self.bot.get_guild(self.bot.cfg.guild_id)

    def url(self, record: Event | Poll) -> str:
        return f"https://discord.com/channels/{self.bot.cfg.guild_id}/{record.channel_id}/{record.id}"

    async def _draw(self, record_id: int) -> bool:
        """Bring a card up to date. False when it was deleted; its record goes too.

        Presses that queue up here share one edit. Raises when Discord is unreachable. The
        card stays marked until an edit succeeds, and tick() tries again."""
        self._touch(record_id)
        lock = self._draw_locks.setdefault(record_id, asyncio.Lock())
        async with lock:
            event = self.event(record_id)
            record = event or self.poll(record_id)
            if record is None:
                self._forget(record_id)
                return False
            stale = self.conn.execute(
                "SELECT version FROM meetup_stale WHERE id = ?", (record_id,)
            ).fetchone()
            if stale is None:
                return True
            card = (
                EventCard(self, event, self._guild())
                if event
                else PollCard(self, record, self.clock(), self._guild())
            )
            message = self.bot.get_partial_messageable(record.channel_id).get_partial_message(record_id)
            try:
                there = await ui.redraw(message, card)
            except Exception as exc:
                if isinstance(exc, discord.HTTPException) and exc.status < 500:
                    log.warning("could not redraw card %s: %s", record_id, exc)
                    self._redraw_after[record_id] = self.clock() + REDRAW_RETRY_SECONDS
                    return True
                raise
            if not there:
                self._forget(record_id)
                return False
            self._redraw_after.pop(record_id, None)
            # A change made during the edit has raised the version and keeps the mark.
            self.conn.execute(
                "DELETE FROM meetup_stale WHERE id = ? AND version = ?", (record_id, stale[0])
            )
            return True

    async def _show(self, record_id: int) -> None:
        """_draw for presses: the answer is stored already, so a failure is not theirs."""
        try:
            await self._draw(record_id)
        except Exception:
            log.warning("card %s will be redrawn later", record_id, exc_info=True)

    async def _ping(self, event_id: int, text: str, user_ids: list[int], state: str = "open") -> bool:
        """Tell people once, in the event's thread, or in its channel when that fails.

        Only those the news still concerns: waiting for Discord gave them time to withdraw.
        False when Discord refused every message, so that nobody heard."""
        event = self.event(event_id)
        if event is None:
            return True
        results = [
            await self._send_notice(event, text, user_ids[start : start + PINGS_PER_MESSAGE], state)
            for start in range(0, len(user_ids), PINGS_PER_MESSAGE)
        ]
        return not results or any(results)

    async def _send_notice(self, expected: Event, text: str, user_ids: list[int], state: str) -> bool:
        """False when it certainly was not posted although somebody should have heard."""
        for channel_id in filter(None, (expected.thread_id, expected.channel_id)):
            # Read again for each attempt: a refused one took time as well.
            event = self.event(expected.id)
            if event is None or event.state != state or event.starts_at != expected.starts_at:
                return True
            concerned = event.who("yes", "wait") if state == "cancelled" else event.who("yes")
            recipients = [user_id for user_id in user_ids if user_id in concerned]
            if not recipients:
                return True
            mentions = discord.AllowedMentions(
                everyone=False, roles=False, users=[discord.Object(id=user_id) for user_id in recipients]
            )
            try:
                channel = self.bot.get_partial_messageable(channel_id)
                await channel.send(
                    notice(text, event, self.url(event), recipients), allowed_mentions=mentions
                )
                return True
            except Exception as exc:
                log.warning("could not ping for meetup %s in %s: %s", event.id, channel_id, exc)
                if not isinstance(exc, discord.HTTPException) or exc.status >= 500:
                    return True  # it may have been posted: no second try
        return False

    async def _ping_seated(self, event_id: int, user_ids: list[int]) -> None:
        text = "🎉 자리가 나서 대기에서 참석으로 옮겼어요. 못 오면 카드에서 바꿔 주세요."
        await self._ping(event_id, text, user_ids)

    # creating -----------------------------------------------------------

    def post_channel(self, interaction: discord.Interaction) -> discord.abc.GuildChannel | discord.Thread:
        raw = self.store.get_setting(CHANNEL_KEY)
        channel = (self.bot.get_channel(int(raw)) if raw else None) or interaction.channel
        wanted = NEEDED_PERMISSIONS
        if isinstance(channel, discord.Thread):
            wanted = (NEEDED_PERMISSIONS[0], THREAD_PERMISSIONS[1])
        missing = _missing(channel, wanted)
        if missing:
            raise ui.Refusal(
                f"{channel.mention}에 글을 올릴 수 없어요. 관리자에게 봇 권한을 부탁해 주세요: {', '.join(missing)}"
            )
        return channel

    async def _post_event(
        self,
        channel: discord.abc.Messageable,
        plan: Plan,
        creator_id: int,
        attending: list[int],
        poll_id: int | None = None,
    ) -> Event:
        """Post and store an event, closing the poll it comes from in the same step."""
        assert plan.starts_at is not None
        now = self.clock()
        day_done, hour_done = (int(now >= plan.starts_at - lead) for _, lead, _ in REMINDERS)
        draft = Event(
            0, channel.id, None, creator_id, plan.title, plan.starts_at, plan.place, plan.capacity,
            plan.about, "open", day_done, hour_done, tuple((user_id, "yes") for user_id in attending),
        )  # fmt: skip
        message = await ui.post(channel, EventCard(self, draft, self._guild()))
        with self.store.transaction():
            self.conn.execute(
                "INSERT INTO meetup_events (id, channel_id, creator_id, title, starts_at, place,"
                " capacity, about, day_done, hour_done) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (message.id, channel.id, creator_id, plan.title, plan.starts_at, plan.place,
                 plan.capacity, plan.about, day_done, hour_done),
            )  # fmt: skip
            self.conn.executemany(
                "INSERT INTO meetup_answers (event_id, user_id, answer) VALUES (?, ?, 'yes')",
                [(message.id, user_id) for user_id in attending],
            )
            event = replace(draft, id=message.id)
            if poll_id is not None:
                self.conn.execute(
                    "UPDATE meetup_polls SET state = 'done', chosen = ?, event_url = ? WHERE id = ?",
                    (int(plan.starts_at), self.url(event), poll_id),
                )
                self._touch(poll_id)
        if not isinstance(channel, discord.Thread):
            try:
                thread = await message.create_thread(
                    name=ui.clip(plan.title, 100), auto_archive_duration=THREAD_ARCHIVE_MINUTES
                )
                self.conn.execute(
                    "UPDATE meetup_events SET thread_id = ? WHERE id = ?", (thread.id, message.id)
                )
            except Exception as exc:
                log.warning("no thread for meetup %s: %s", message.id, exc)
        return event

    async def create(self, interaction: discord.Interaction, plan: Plan) -> None:
        channel = self.post_channel(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        event = await self._post_event(channel, plan, interaction.user.id, [interaction.user.id])
        await ui.reply(interaction, f"일정을 올리고 참석으로 넣어 뒀어요. [카드 보기]({self.url(event)})")

    async def create_poll(self, interaction: discord.Interaction, title: str, slots: list[int]) -> None:
        channel = self.post_channel(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        poll = Poll(0, channel.id, interaction.user.id, title, tuple(slots))
        message = await ui.post(channel, PollCard(self, poll, self.clock(), self._guild()))
        self.conn.execute(
            "INSERT INTO meetup_polls (id, channel_id, creator_id, title, slots, ends_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (message.id, channel.id, interaction.user.id, title, json.dumps(slots), slots[-1]),
        )
        url = self.url(replace(poll, id=message.id))
        await ui.reply(interaction, f"투표를 올렸어요. 되는 날을 골라 주세요. [투표 보기]({url})")

    # event buttons ------------------------------------------------------

    async def answer(self, interaction: discord.Interaction, choice: str) -> None:
        event_id, user_id = interaction.message.id, interaction.user.id
        try:
            event = self._open_event(event_id)
        except ui.Refusal:
            # The card still has buttons, so its last edit was lost.
            await interaction.response.defer()
            await self._show(event_id)
            raise
        before = dict(event.answers).get(user_id)
        note = None
        with self.store.transaction():
            self.conn.execute(
                "DELETE FROM meetup_answers WHERE event_id = ? AND user_id = ?", (event_id, user_id)
            )
            if choice != ("yes" if before == "wait" else before):
                stored = choice
                if choice == "yes" and event.capacity is not None:
                    if len(event.who("yes")) >= event.capacity:
                        stored = "wait"
                        note = f"자리가 다 찼어요. 대기 {len(event.who('wait')) + 1}번째예요. 자리가 나면 알려 드릴게요."
                self.conn.execute(
                    "INSERT INTO meetup_answers (event_id, user_id, answer) VALUES (?, ?, ?)",
                    (event_id, user_id, stored),
                )
            self._touch(event_id)
            seated = self._seat_waiting(event_id)
        await _acknowledge(interaction)
        await self._show(event_id)
        await self._ping_seated(event_id, seated)
        if note:
            await ui.reply(interaction, note)

    async def open_edit(self, interaction: discord.Interaction) -> None:
        event = self._open_event(interaction.message.id)
        _may_manage(interaction, event.creator_id)
        draft = Draft(
            event.title, when_text(event.starts_at), event.place, str(event.capacity or ""), event.about
        )
        await interaction.response.send_modal(EventForm(self, draft, event))

    async def change(self, interaction: discord.Interaction, event_id: int, plan: Plan) -> None:
        event = self._open_event(event_id)
        _may_manage(interaction, event.creator_id)
        attending = event.who("yes")
        if plan.capacity is not None and plan.capacity < len(attending):
            raise BadInput(f"이미 {len(attending)}명이 참석해요. 정원을 {len(attending)}명 이상으로 적어 주세요.")
        starts_at = event.starts_at if plan.starts_at is None else plan.starts_at
        moved = starts_at != event.starts_at
        now = self.clock()
        with self.store.transaction():
            self.conn.execute(
                "UPDATE meetup_events SET title = ?, place = ?, capacity = ?, about = ? WHERE id = ?",
                (plan.title, plan.place, plan.capacity, plan.about, event_id),
            )
            if moved:
                self.conn.execute(
                    "UPDATE meetup_events SET starts_at = ?, day_done = ?, hour_done = ? WHERE id = ?",
                    (starts_at, *(int(now >= starts_at - lead) for _, lead, _ in REMINDERS), event_id),
                )
            self._touch(event_id)
            seated = self._seat_waiting(event_id)
        await _acknowledge(interaction, ephemeral=True, thinking=True)
        await self._show(event_id)
        if moved:
            old = format_dt(datetime.fromtimestamp(event.starts_at, KST), "F")
            await self._ping(event_id, f"🕒 시간이 바뀌었어요. 원래는 {old}였어요.", attending)
        await self._ping_seated(event_id, seated)
        told = " 참석하는 사람에게 바뀐 시간을 알렸어요." if moved and attending else ""
        await ui.reply(interaction, f"일정을 고쳤어요.{told}")

    async def open_cancel(self, interaction: discord.Interaction) -> None:
        event = self._open_event(interaction.message.id)
        _may_manage(interaction, event.creator_id, " 내 참석을 빼려면 참석을 한 번 더 눌러 주세요.")
        await interaction.response.send_message(view=AskCancelCard(self, event), ephemeral=True)

    async def cancel(self, interaction: discord.Interaction, event_id: int) -> None:
        event = self._open_event(event_id)
        _may_manage(interaction, event.creator_id)
        await interaction.response.edit_message(view=ui.card("🚫 일정을 취소했어요", color=ui.QUIET))
        event = self._open_event(event_id)  # answers may have come in meanwhile
        with self.store.transaction():
            self.conn.execute("UPDATE meetup_events SET state = 'cancelled' WHERE id = ?", (event_id,))
            self._touch(event_id)
        await self._show(event_id)
        others = [user_id for user_id in event.who("yes", "wait") if user_id != interaction.user.id]
        await self._ping(event_id, "🚫 일정이 취소됐어요.", others, state="cancelled")

    # poll buttons -------------------------------------------------------

    async def vote(self, interaction: discord.Interaction, slots: list[int]) -> None:
        poll_id, user_id = interaction.message.id, interaction.user.id
        try:
            poll = self._open_poll(poll_id)
        except ui.Refusal:
            await interaction.response.defer()
            if poll_id not in self._confirming:
                await self._show(poll_id)
            raise
        now = self.clock()
        chosen = [slot for slot in poll.slots if slot in slots and slot > now]
        if slots and not chosen:
            await interaction.response.defer()
            await self._show(poll_id)
            raise ui.Refusal("이미 지난 날짜예요. 남은 날짜에서 다시 골라 주세요.")
        with self.store.transaction():
            self.conn.execute(
                "DELETE FROM meetup_votes WHERE poll_id = ? AND user_id = ?", (poll_id, user_id)
            )
            self.conn.executemany(
                "INSERT INTO meetup_votes (poll_id, user_id, slot) VALUES (?, ?, ?)",
                [(poll_id, user_id, slot) for slot in chosen],
            )
            self._touch(poll_id)
        await _acknowledge(interaction)
        await self._show(poll_id)

    async def open_confirm(self, interaction: discord.Interaction) -> None:
        poll = self._open_poll(interaction.message.id)
        _may_manage(interaction, poll.creator_id)
        if not poll.votes:
            raise ui.Refusal("아직 날짜를 고른 사람이 없어요. 한 명이라도 고르면 확정할 수 있어요.")
        await interaction.response.send_modal(ConfirmForm(self, poll))

    async def confirm(self, interaction: discord.Interaction, poll_id: int, slot: int, place: str) -> None:
        poll = self._open_poll(poll_id)
        _may_manage(interaction, poll.creator_id)
        if slot not in poll.slots or slot <= self.clock():
            raise ui.Refusal("이미 지난 날짜예요. 확정을 다시 눌러 다른 날을 골라 주세요.")
        # Votes and a second confirmation are refused until the event is stored.
        self._confirming.add(poll_id)
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            voters = poll.voters(slot)
            plan = Plan(poll.title, slot, place)
            event = await self._post_event(interaction.channel, plan, poll.creator_id, voters, poll_id)
        finally:
            self._confirming.discard(poll_id)
        await self._show(poll_id)
        await self._ping(event.id, "📌 날짜가 정해졌어요. 이날 된다고 해서 참석으로 넣어 뒀어요.", voters)
        await ui.reply(interaction, f"날짜를 확정하고 일정을 올렸어요. [카드 보기]({self.url(event)})")

    # server events ------------------------------------------------------

    def on_message_delete(self, message_id: int) -> None:
        self._forget(message_id)

    def on_channel_delete(self, channel_id: int) -> None:
        if self.store.get_setting(CHANNEL_KEY) == str(channel_id):
            self.store.set_setting(CHANNEL_KEY, "")
        for table in ("meetup_events", "meetup_polls"):
            rows = self.conn.execute(f"SELECT id FROM {table} WHERE channel_id = ?", (channel_id,))
            for (record_id,) in rows.fetchall():
                self._forget(record_id)

    async def on_member_remove(self, user_id: int) -> None:
        """Free the seats and votes of someone who left the server."""
        seated: dict[int, list[int]] = {}
        with self.store.transaction():
            for event_id in self._open_ids("meetup_events"):
                removed = self.conn.execute(
                    "DELETE FROM meetup_answers WHERE event_id = ? AND user_id = ?", (event_id, user_id)
                )
                if removed.rowcount:
                    seated[event_id] = self._seat_waiting(event_id)
            polls = [
                poll_id
                for poll_id in self._open_ids("meetup_polls")
                if self.conn.execute(
                    "DELETE FROM meetup_votes WHERE poll_id = ? AND user_id = ?", (poll_id, user_id)
                ).rowcount
            ]
            for record_id in (*seated, *polls):
                self._touch(record_id)
        for record_id in (*seated, *polls):
            await self._show(record_id)
            await self._ping_seated(record_id, seated.get(record_id, []))

    # background ---------------------------------------------------------

    async def tick(self, guild: discord.Guild) -> None:
        if guild.unavailable:
            return
        try:
            await self._remove_departed(guild)
        except Exception:
            log.exception("looking for departed members failed")
        jobs = [(self._tick_event, i) for i in self._open_ids("meetup_events")]
        jobs += [(self._tick_poll, i) for i in self._open_ids("meetup_polls")]
        for job, record_id in jobs:
            try:
                await job(record_id)
            except Exception:
                log.exception("meetup record %s failed", record_id)
        for (record_id,) in self.conn.execute("SELECT id FROM meetup_stale").fetchall():
            if self.clock() >= self._redraw_after.get(record_id, 0):
                await self._show(record_id)
        old = self.clock() - KEEP_SECONDS
        for table, column in (("meetup_events", "starts_at"), ("meetup_polls", "ends_at")):
            rows = self.conn.execute(
                f"SELECT id FROM {table} WHERE state != 'open' AND {column} < ?", (old,)
            )
            for (record_id,) in rows.fetchall():
                self._forget(record_id)

    async def _remove_departed(self, guild: discord.Guild) -> None:
        """Members who left while the bot was away."""
        if not guild.chunked:
            return
        rows = self.conn.execute(
            "SELECT user_id FROM meetup_answers JOIN meetup_events e ON e.id = event_id"
            " WHERE e.state = 'open' UNION"
            " SELECT user_id FROM meetup_votes JOIN meetup_polls p ON p.id = poll_id"
            " WHERE p.state = 'open'"
        )
        for (user_id,) in rows.fetchall():
            if guild.get_member(user_id) is None:
                try:
                    await guild.fetch_member(user_id)  # the cache alone is not proof
                except discord.NotFound:
                    await self.on_member_remove(user_id)

    async def _tick_event(self, event_id: int) -> None:
        event = self.event(event_id)
        if event is None or event.state != "open":
            return
        now = self.clock()
        if now >= event.starts_at + CLOSE_AFTER_SECONDS:
            with self.store.transaction():
                self.conn.execute("UPDATE meetup_events SET state = 'done' WHERE id = ?", (event_id,))
                self._touch(event_id)
            await self._draw(event_id)
            return
        for column, lead, grace in REMINDERS:
            due = event.starts_at - lead
            if getattr(event, column) or now < due:
                continue
            if now <= due + grace:
                # Also finds out whether the card still exists and Discord can be reached.
                if not await self._draw(event_id):
                    return
                current = self.event(event_id)
                if current is None or current.state != "open" or current.starts_at != event.starts_at:
                    return
            # Marked first: a crash here loses a reminder rather than sending it twice.
            self.conn.execute(f"UPDATE meetup_events SET {column} = 1 WHERE id = ?", (event_id,))
            if now <= due + grace:
                text = "⏰ 곧 시작해요." if column == "hour_done" else "📅 하루 앞으로 다가왔어요."
                if not await self._ping(event_id, text, current.who("yes")):
                    # Try again until the grace is over, unless the time was changed meanwhile.
                    self.conn.execute(
                        f"UPDATE meetup_events SET {column} = 0 WHERE id = ? AND starts_at = ?",
                        (event_id, event.starts_at),
                    )

    async def _tick_poll(self, poll_id: int) -> None:
        poll = self.poll(poll_id)
        if poll is None or poll.state != "open" or poll_id in self._confirming:
            return
        passed = sum(slot <= self.clock() for slot in poll.slots)
        with self.store.transaction():
            changed = self.conn.execute(
                "UPDATE meetup_polls SET passed = ?, state = ? WHERE id = ? AND passed != ?",
                (passed, "expired" if passed == len(poll.slots) else "open", poll_id, passed),
            ).rowcount
            if changed:
                self._touch(poll_id)
        if changed:
            await self._draw(poll_id)

    # commands -----------------------------------------------------------

    def commands(self) -> list[app_commands.Command | app_commands.Group]:
        return [_member_group(self), _admin_group(self)]


async def _may_see(
    channel: discord.abc.GuildChannel | discord.Thread | None, member: discord.Member
) -> bool:
    if channel is None or (isinstance(channel, discord.Thread) and channel.parent is None):
        return False
    permissions = channel.permissions_for(member)
    if not permissions.view_channel:
        return False
    if not isinstance(channel, discord.Thread) or not channel.is_private() or permissions.manage_threads:
        return True
    # permissions_for only looks at the parent channel, and the member cache has gaps.
    try:
        await channel.fetch_member(member.id)
    except discord.HTTPException:
        return False
    return True


async def _visible_channels(bot: VoiceBot, channel_ids: list[int], member: discord.Member) -> set[int]:
    """The channels this member can see. Anything not confirmed in time counts as hidden."""

    async def check(channel_id: int) -> bool:
        # Archived threads are not cached.
        channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
        return await _may_see(channel, member)

    async def confirmed(channel_id: int) -> bool:
        try:
            return await ui.within(LIST_WAIT_SECONDS, check(channel_id))
        except Exception as exc:
            log.warning("could not check channel %s for the list: %r", channel_id, exc)
            return False

    seen = await asyncio.gather(*map(confirmed, channel_ids))
    return {channel_id for channel_id, visible in zip(channel_ids, seen) if visible}


def _member_group(meetups: Meetups) -> app_commands.Group:
    group = app_commands.Group(name="일정", description="모임 일정 잡기", guild_only=True)

    @group.error
    async def on_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        await ui.report(interaction, error)

    @group.command(name="만들기", description="모임 일정을 만들고 참석할 사람 모으기")
    async def create_command(interaction: discord.Interaction) -> None:
        meetups.post_channel(interaction)  # refuse before anything is typed
        await interaction.response.send_modal(EventForm(meetups))

    @group.command(name="투표", description="모두가 되는 날짜 찾기")
    async def poll_command(interaction: discord.Interaction) -> None:
        meetups.post_channel(interaction)
        await interaction.response.send_modal(PollForm(meetups))

    @group.command(name="목록", description="다가오는 일정 보기")
    async def list_command(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        upcoming = meetups.upcoming()
        # Not the titles of meetups in channels this member cannot see.
        channel_ids = list(dict.fromkeys(e.channel_id for e in upcoming))[:LIST_CHANNELS]
        visible = await _visible_channels(meetups.bot, channel_ids, interaction.user)
        events = [e for e in upcoming if e.channel_id in visible]
        await interaction.followup.send(
            view=list_card(events, meetups.url), ephemeral=True, allowed_mentions=ui.NO_MENTIONS
        )

    return group


def _admin_group(meetups: Meetups) -> app_commands.Group:
    group = app_commands.Group(
        name="일정설정",
        description="일정 카드 설정",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @group.error
    async def on_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        await ui.report(interaction, error)

    @group.command(name="채널", description="일정 카드를 올릴 채널 정하기 (비우면 명령을 쓴 채널)")
    @app_commands.rename(channel="채널")
    async def channel_command(
        interaction: discord.Interaction, channel: discord.TextChannel | None = None
    ) -> None:
        if channel is None:
            meetups.store.set_setting(CHANNEL_KEY, "")
            await ui.reply(interaction, "이제 일정 카드는 명령을 쓴 채널에 올라가요.")
            return
        missing = _missing(channel, NEEDED_PERMISSIONS)
        if missing:
            raise ui.Refusal(f"{channel.mention}에서 봇 권한이 부족해요: {', '.join(missing)}")
        meetups.store.set_setting(CHANNEL_KEY, str(channel.id))
        text = f"이제 일정 카드는 {channel.mention}에 올라가요."
        no_thread = _missing(channel, THREAD_PERMISSIONS)
        if no_thread:
            text += f"\n카드마다 스레드도 열려면 권한이 더 필요해요: {', '.join(no_thread)}"
        await ui.reply(interaction, text)

    return group


# previews -------------------------------------------------------------------


PREVIEW_NAMES = (
    "휘핑이", "감자도리", "새벽감성", "민트초코단", "두부한모", "치즈냥", "겜잘알", "붕어빵장수", "달토끼", "라면먹고갈래",
)  # fmt: skip


def previews() -> dict[str, ui.Card]:
    """Every card in every state, with made-up people."""
    now = time.time()
    start = now + 4 * 86400
    names = {n: PREVIEW_NAMES[n % 10] + (str(n) if n >= 10 else "") for n in range(44)}
    guild = types.SimpleNamespace(get_member=lambda n: types.SimpleNamespace(display_name=names[n]))
    url = "https://discord.com/channels/1/2/3"
    dinner = Event(
        3, 2, None, 0, "연말 저녁 모임", start, "강남역 11번 출구 앞", 6,
        "1차는 고깃집, 2차는 보드게임 카페예요.\n회비는 3만 원이고 현장에서 나눠 내요.",
    )  # fmt: skip
    ordinary = replace(dinner, answers=tuple(enumerate(["yes", "yes", "yes", "maybe", "no"])))
    full = replace(dinner, answers=tuple(enumerate(["yes"] * 6 + ["wait"] * 2 + ["maybe", "no"])))
    longest = Event(
        3, 2, None, 0, "아주 긴 제목 " * 8, start, "아주 먼 곳에 있는 " * 10, 30, "설명이 아주 길어요. " * 40,
        answers=tuple(enumerate(["yes"] * 30 + ["wait"] * 6 + ["maybe"] * 4 + ["no"] * 4)),
    )  # fmt: skip
    game = replace(ordinary, title="신작 같이 달리기", place="음성방")
    slots = tuple(int(start) + day * 86400 for day in range(3))
    votes = tuple(enumerate((*slots, slots[1], slots[1])))
    poll = Poll(3, 2, 0, "스키장 같이 가요", slots, votes=votes)
    many = tuple(int(start) + day * 86400 for day in range(MAX_SLOTS))
    packed = Poll(3, 2, 0, "아주 긴 제목 " * 8, many, votes=tuple((n, s) for s in many for n in names))
    done = replace(poll, state="done", chosen=slots[1], event_url=url)
    return {
        "event_empty": EventCard(None, replace(dinner, capacity=None, about=""), guild),
        "event": EventCard(None, ordinary, guild),
        "event_full": EventCard(None, full, guild),
        "event_done": EventCard(None, replace(ordinary, state="done", starts_at=now - 14400), guild),
        "event_cancelled": EventCard(None, replace(ordinary, state="cancelled"), guild),
        "event_longest": EventCard(None, longest, guild),
        "ask_cancel": AskCancelCard(None, ordinary),
        "retry": RetryCard("이미 지난 시간이에요. 날짜와 오전, 오후를 확인해 주세요.", lambda: ui.Form(title="일정")),
        "list_empty": list_card([], lambda _: url),
        "list": list_card([ordinary, game], lambda _: url),
        "list_longest": list_card([longest] * 12, lambda _: url),
        "poll_empty": PollCard(None, replace(poll, votes=()), now, guild),
        "poll": PollCard(None, poll, now, guild),
        "poll_longest": PollCard(None, packed, now, guild),
        "poll_done": PollCard(None, done, now, guild),
        "poll_expired": PollCard(None, replace(poll, state="expired"), now + 30 * 86400, guild),
    }
