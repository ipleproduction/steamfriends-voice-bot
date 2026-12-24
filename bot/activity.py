"""Activity streaks, rankings and notices about quiet members.

A member is active on a KST day with one message or five minutes in voice. Voice time is
read from the segments the tracker records; messages are only counted, never stored.

Which days count:
  - Streaks begin on the day this module first ran, because messages were not counted
    before it. Longer histories come in through a carried-over streak.
  - A day on which the bot missed more than MAX_MISSED_SECONDS is neutral, and so is the
    first day: being active still counts, being absent neither breaks a streak nor adds
    to the days of inactivity.
  - The current day never breaks a streak.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Iterable, Mapping

import discord
from discord import app_commands

from . import ui
from .config import KST
from .entrance import role_problem
from .report import format_duration
from .stats import _merge, month_bounds, month_of

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.activity")

SCHEMA = """
CREATE TABLE IF NOT EXISTS activity_messages (
    user_id INTEGER NOT NULL,
    day INTEGER NOT NULL,
    count INTEGER NOT NULL,
    last_at REAL NOT NULL,
    PRIMARY KEY (user_id, day)
);
-- Voice totals of finished days, taken from segments. last_at is when the member left.
CREATE TABLE IF NOT EXISTS activity_voice (
    user_id INTEGER NOT NULL,
    day INTEGER NOT NULL,
    seconds REAL NOT NULL,
    last_at REAL NOT NULL,
    PRIMARY KEY (user_id, day)
);
CREATE TABLE IF NOT EXISTS activity_carry (
    user_id INTEGER PRIMARY KEY,
    day INTEGER NOT NULL,
    days INTEGER NOT NULL,
    best INTEGER NOT NULL
);
-- One row per quiet member, deleted when they are active again. The *_told columns hold
-- the day the staff heard about it. problem is why the last role change failed.
CREATE TABLE IF NOT EXISTS activity_quiet (
    user_id INTEGER PRIMARY KEY,
    since INTEGER NOT NULL,
    warned_told INTEGER,
    role_id INTEGER,
    role_told INTEGER,
    problem TEXT,
    problem_told INTEGER
);
"""

STARTED_KEY = "activity_started_at"
CHANNEL_KEY = "activity_channel_id"
QUIET_KEY = "activity_quiet"  # JSON of QuietRule
WEEKLY_KEY = "activity_weekly_day"
DIGEST_KEY = "activity_digest_day"
QUIET_RUN_KEY = "activity_quiet_run_day"
VOICE_KEY = "activity_voice_until"  # first day not yet in activity_voice
REMOVAL_KEY = "activity_removal_day"
QUIET_CARD_KEY = "activity_quiet_card_day"

DAY = 86400
KST_OFFSET = 9 * 3600
ACTIVE_VOICE_SECONDS = 300
MAX_MISSED_SECONDS = 600
MILESTONES = (7, 14, 30, 50)  # then every 50 days
TOP_N = 10
NEWS_LIMIT = 20
QUIET_LINES = 10
GAUGE_DAYS = 14
DAILY_HOUR = 12
WEEKLY_HOUR = 21
RETRY_SECONDS = 600
SHARE_COOLDOWN_SECONDS = 60
REASON = "미활동 역할"
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}
ACTIVE_RULE = "채팅을 하나라도 쓰거나 5분 이상 통화한 날을 활동한 날로 세요."


def day_of(ts: float) -> int:
    """Number of the KST calendar day."""
    return int((ts + KST_OFFSET) // DAY)


def day_start(day: int) -> float:
    return day * DAY - KST_OFFSET


def is_milestone(days: int) -> bool:
    return days in MILESTONES or (days > 0 and days % 50 == 0)


# streaks ----------------------------------------------------------------


@dataclass(frozen=True)
class Carry:
    """A streak as of the end of `day`, entered by an admin."""

    day: int
    days: int
    best: int


@dataclass
class Streak:
    current: int = 0
    best: int = 0
    personal: bool = False  # the last day set a new personal best
    record: bool = False  # the last day broke the server record
    record_run: bool = False  # this run already broke it, so it is no longer news


def compute_streaks(
    active: Mapping[int, set[int]],
    neutral: set[int],
    carries: Mapping[int, Carry],
    first: int,
    last: int,
) -> dict[int, Streak]:
    """Streaks at the end of `last`, a day on which nobody's streak breaks yet."""
    out = {uid: Streak() for uid in active.keys() | carries.keys()}
    top = 0
    for day in range(min([first, *(c.day for c in carries.values())]), last + 1):
        for uid, s in out.items():
            s.personal = s.record = False
            if day in active.get(uid, ()):
                s.current += 1
                if s.current > s.best:
                    s.best, s.personal = s.current, True
                if s.current > top and s.current >= MILESTONES[0] and not s.record_run:
                    s.record = s.record_run = True
            elif day != last and day not in neutral:
                s.current, s.record_run = 0, False
        today = {uid: c for uid, c in carries.items() if c.day == day}
        for uid, c in today.items():
            out[uid] = Streak(c.days, c.best)
        top = max((s.best for s in out.values()), default=0)
        for uid, c in today.items():
            out[uid].record_run = c.days >= top
    return out


def ranked(values: Mapping[int, int]) -> list[tuple[int, int, int]]:
    """(rank, user id, value), highest first; equal values share a rank."""
    rows: list[tuple[int, int, int]] = []
    for uid, value in sorted(values.items(), key=lambda item: (-item[1], item[0])):
        if value <= 0:
            break
        rank = rows[-1][0] if rows and rows[-1][2] == value else len(rows) + 1
        rows.append((rank, uid, value))
    return rows


# cards ------------------------------------------------------------------


@dataclass(frozen=True)
class Profile:
    name: str
    avatar: str | None
    streak: int
    best: int
    active_today: bool
    voice_seconds: int
    voice_rank: int | None
    messages: int
    marks: str  # one mark per day, oldest first
    last_seen: float | None


@dataclass(frozen=True)
class Board:
    rows: tuple[tuple[int, str, str], ...] = ()  # rank, name from ui.who, value
    tied: int = 0  # more members share the last rank shown
    note: str = ""


@dataclass(frozen=True)
class QuietLine:
    name: str  # from ui.who
    days: int
    last_seen: float | None


@dataclass(frozen=True)
class QuietReport:
    warned: tuple[QuietLine, ...] = ()
    given: tuple[QuietLine, ...] = ()
    not_given: tuple[tuple[str, str], ...] = ()  # name, reason
    not_removed: tuple[tuple[str, str], ...] = ()


TABS = {
    "streak": ("연속 기록", "🔥", "지금 이어지는 연속 기록이 없어요."),
    "voice": ("이번 달 통화", "🎧", "이번 달에는 아직 통화 기록이 없어요."),
    "chat": ("이번 달 채팅", "💬", "이번 달에는 아직 채팅 기록이 없어요."),
}


def board_text(board: Board, empty: str) -> str:
    if not board.rows:
        return empty
    lines = [
        f"{MEDALS.get(rank, f'**{rank}.**')} {name} · {value}"
        for rank, name, value in board.rows
    ]
    if board.tied:
        lines.append(f"-# 같은 순위가 {board.tied}명 더 있어요.")
    return "\n".join(lines)


class ProfileCard(ui.Card):
    """One member's activity. Only the owner's private copy has the share button, which
    therefore always means the person who presses it."""

    def __init__(
        self, activity: Activity | None, profile: Profile | None = None, *, share: bool = True
    ) -> None:
        super().__init__()
        self.activity = activity
        row: discord.ui.ActionRow = discord.ui.ActionRow(
            ui.Press("자랑하기", "activity:share", self.share, emoji="📣", style=discord.ButtonStyle.primary)
        )
        rows = (row,) if share else ()
        if profile is None:  # the copy that is only registered
            self.fill("내 활동", rows=rows)
            return
        p = profile
        if p.streak:
            head = f"## {p.streak}일 연속\n최고 기록은 {p.best}일이에요."
            if not p.active_today:
                head += " 오늘 활동하면 하루 더 늘어요."
        else:
            head = "지금은 이어지는 기록이 없어요. 활동하면 다시 1일부터 시작해요."
            if p.best:
                head += f"\n최고 기록은 {p.best}일이에요."
        voice = format_duration(p.voice_seconds) + (f" ({p.voice_rank}위)" if p.voice_rank else "")
        seen = (
            f"{discord.utils.format_dt(datetime.fromtimestamp(p.last_seen, KST), 'R')}"
            if p.last_seen
            else "아직 기록이 없어요"
        )
        half = GAUGE_DAYS // 2
        self.fill(
            f"🔥 {ui.plain(p.name, 32)}님의 활동",
            head,
            ui.facts(
                ("이번 달 통화", voice), ("이번 달 채팅", f"{p.messages:,}개"), ("마지막 활동", seen)
            )
            + f"\n\n**최근 2주**\n{p.marks[:half]}\n{p.marks[half:]}\n-# 🟩 활동  ⬜ 쉼  ➖ 세지 않은 날 · 맨 끝이 오늘",
            color=ui.GOOD if p.active_today else ui.BRAND if p.streak else ui.QUIET,
            thumbnail=p.avatar,
            rows=rows,
            footer=ACTIVE_RULE,
        )

    async def share(self, interaction: discord.Interaction) -> None:
        await self.activity.share(interaction)


class RankCard(ui.Card):
    def __init__(self, activity: Activity | None, tab: str = "streak", board: Board = Board()) -> None:
        super().__init__()
        self.activity = activity
        tabs: discord.ui.ActionRow = discord.ui.ActionRow()
        for key, (label, emoji, _) in TABS.items():
            style = discord.ButtonStyle.primary if key == tab else discord.ButtonStyle.secondary
            tabs.add_item(ui.Press(label, f"activity:tab:{key}", self._switch(key), emoji=emoji, style=style))
        me: discord.ui.ActionRow = discord.ui.ActionRow(
            ui.Press("내 활동", "activity:me", self.me, emoji="🙋")
        )
        label, emoji, empty = TABS[tab]
        self.fill(
            f"{emoji} {label} 순위",
            board_text(board, empty),
            color=ui.BRAND if board.rows else ui.QUIET,
            rows=(tabs, me),
            footer=board.note or None,
        )

    def _switch(self, tab: str) -> Any:
        async def switch(interaction: discord.Interaction) -> None:
            await interaction.response.defer()
            view = RankCard(self.activity, tab, self.activity.board(interaction.guild, tab))
            try:
                await interaction.edit_original_response(view=view, allowed_mentions=ui.NO_MENTIONS)
            finally:
                view.stop()

        return switch

    async def me(self, interaction: discord.Interaction) -> None:
        await self.activity.show(interaction, interaction.user)


class NewsCard(ui.Card):
    """A post in the activity channel: the weekly ranking or the new records of a day."""

    def __init__(self, activity: Activity | None, title: str = "활동 소식", *blocks: str, footer: str = "") -> None:
        super().__init__()
        self.activity = activity
        me: discord.ui.ActionRow = discord.ui.ActionRow(
            ui.Press("내 활동", "activity:me", self.me, emoji="🙋")
        )
        self.fill(title, *blocks, color=ui.GOOD, rows=(me,), footer=footer or None)

    async def me(self, interaction: discord.Interaction) -> None:
        await self.activity.show(interaction, interaction.user)


def weekly_card(activity: Activity | None, board: Board) -> NewsCard:
    return NewsCard(
        activity,
        "🏆 이번 주 연속 기록 순위",
        board_text(board, TABS["streak"][2]),
        footer=ACTIVE_RULE,
    )


def digest_card(activity: Activity | None, news: Iterable[tuple[str, int, bool]]) -> NewsCard:
    """news: (name, days, broke the server record)."""
    rows = sorted(news, key=lambda row: (not row[2], -row[1], row[0]))
    lines = [
        f"{'👑' if record else '🔥'} {name} · {days}일 연속"
        + (" · 서버 최고 기록" if record else "")
        for name, days, record in rows[:NEWS_LIMIT]
    ]
    if len(rows) > NEWS_LIMIT:
        lines.append(f"-# 그리고 {len(rows) - NEWS_LIMIT}명 더 있어요.")
    return NewsCard(activity, "🎉 어제 나온 새 기록", "\n".join(lines), footer=ACTIVE_RULE)


def quiet_card(report: QuietReport) -> ui.Card:
    def people(title: str, lines: tuple[QuietLine, ...]) -> str:
        out = [f"**{title}** ({len(lines)}명)"]
        for line in lines[:QUIET_LINES]:
            seen = (
                "마지막 활동 " + discord.utils.format_dt(datetime.fromtimestamp(line.last_seen, KST), "R")
                if line.last_seen
                else "활동 기록 없음"
            )
            out.append(f"- {line.name} · {line.days}일째 · {seen}")
        if len(lines) > QUIET_LINES:
            out.append(f"-# 그리고 {len(lines) - QUIET_LINES}명 더 있어요.")
        return "\n".join(out)

    def problems(title: str, rows: tuple[tuple[str, str], ...]) -> str:
        reasons: dict[str, list[str]] = {}
        for name, reason in rows:
            reasons.setdefault(reason, []).append(name)
        out = [f"⚠️ **{title}** ({len(rows)}명)"]
        for reason, names in reasons.items():
            shown = ", ".join(names[:QUIET_LINES])
            more = f" 외 {len(names) - QUIET_LINES}명" if len(names) > QUIET_LINES else ""
            out.append(f"{shown}{more}\n{reason}")
        return "\n".join(out)

    blocks = []
    if report.warned:
        blocks.append(people("한동안 활동이 없어요", report.warned))
    if report.given:
        blocks.append(people("미활동 역할을 줬어요", report.given))
    if report.not_given:
        blocks.append(problems("역할을 주지 못했어요", report.not_given))
    if report.not_removed:
        blocks.append(problems("다시 활동하는데 역할을 빼지 못했어요", report.not_removed))
    return ui.card(
        "🌙 조용한 회원 소식",
        "\n\n".join(blocks),
        color=ui.WARN,
        footer="본인에게는 알리지 않았어요. 다시 활동하면 역할은 저절로 빠져요.",
    )


# feature ----------------------------------------------------------------


@dataclass(frozen=True)
class QuietRule:
    warn_days: int
    role_days: int
    role_id: int
    channel_id: int


@dataclass(frozen=True)
class QuietRow:
    user_id: int
    since: int  # the member's last active day when they went quiet
    warned_told: int | None
    role_id: int | None
    role_told: int | None
    problem: str | None
    problem_told: int | None


OpenVoice = dict[tuple[int, int], tuple[float, float]]


class Activity:
    def __init__(self, bot: VoiceBot) -> None:
        self.bot = bot
        self.store = bot.store
        self.conn = bot.store.conn
        self.clock = bot.service.clock
        self.conn.executescript(SCHEMA)
        if self.store.get_setting(STARTED_KEY) is None:
            self.store.set_setting(STARTED_KEY, str(self.clock()))
        self.first_day = day_of(float(self.store.get_setting(STARTED_KEY)))
        # Role changes of quiet members, one at a time: a message can arrive while the
        # daily run is giving its author the role.
        self._lock = asyncio.Lock()
        self._retry_at: dict[str, float] = {}
        self._shared_at: dict[int, float] = {}

    def views(self) -> list[discord.ui.LayoutView]:
        return [ProfileCard(self), RankCard(self), NewsCard(self)]

    def commands(self) -> list[app_commands.Command | app_commands.Group]:
        return build_commands(self)

    # recorded activity --------------------------------------------------

    async def on_message(self, message: discord.Message) -> None:
        # Discord writes poll results and join notices in a member's name.
        if (
            message.guild is None
            or message.author.bot
            or message.webhook_id is not None
            or message.is_system()
            or message.type is discord.MessageType.poll_result
            or self._private(message.channel)
        ):
            return
        # The message's own time: after a reconnect Discord delivers older ones.
        at = message.created_at.timestamp()
        self.conn.execute(
            "INSERT INTO activity_messages (user_id, day, count, last_at) VALUES (?, ?, 1, ?)"
            " ON CONFLICT(user_id, day) DO UPDATE SET count = count + 1,"
            " last_at = MAX(last_at, excluded.last_at)",
            (message.author.id, day_of(at), at),
        )
        row = self._quiet_row(message.author.id)
        if row is not None and not (row.role_id and row.problem):
            await self._restore(message.guild, message.author.id)

    def _private(self, channel: Any) -> bool:
        """Inquiries must not show in anybody's activity. A thread has an id of its own."""
        tickets = self.bot.tickets.all()
        return channel.id in tickets or getattr(channel, "parent_id", None) in tickets

    def _open_voice(self) -> OpenVoice:
        """Voice of the days that are not finished, usually today: {(user, day): (seconds,
        last moment)}. Days that have finished move to activity_voice on the way."""
        as_of = self.bot.service.as_of()
        raw = self.store.get_setting(VOICE_KEY)
        if raw is None:
            first = self.conn.execute("SELECT MIN(started_at) FROM segments").fetchone()[0]
            until = self.first_day if first is None else min(self.first_day, day_of(first))
        else:
            until = int(raw)
        low = day_start(until)
        found: OpenVoice = {}
        # Two queries, because each can use an index; see segments_end in the store.
        rows = self.conn.execute(
            "SELECT user_id, started_at, ended_at FROM segments"
            " WHERE ended_at > ? AND NOT afk AND NOT excluded"
            " UNION ALL SELECT user_id, started_at, ? FROM segments"
            " WHERE ended_at IS NULL AND NOT afk AND NOT excluded",
            (low, as_of),
        )
        for uid, start, end in rows:
            start, end = max(start, low), min(end, as_of)
            while start < end:
                day = day_of(start)
                stop = min(end, day_start(day + 1))
                seconds, last = found.get((uid, day), (0.0, stop))
                found[uid, day] = (seconds + stop - start, max(last, stop))
                start = stop
        # A day is finished once the bot vouches for a moment after it.
        current = day_of(as_of)
        if current <= until and raw is not None:
            return found
        with self.store.transaction():
            self.conn.executemany(
                "INSERT OR REPLACE INTO activity_voice (user_id, day, seconds, last_at)"
                " VALUES (?, ?, ?, ?)",
                [(uid, day, *value) for (uid, day), value in found.items() if day < current],
            )
            self.store.set_setting(VOICE_KEY, str(max(current, until)))
        return {key: value for key, value in found.items() if key[1] >= current}

    def active_days(self, voice: OpenVoice | None = None) -> dict[int, set[int]]:
        voice = self._open_voice() if voice is None else voice
        active: dict[int, set[int]] = {}
        for uid, day in self.conn.execute(
            "SELECT user_id, day FROM activity_messages WHERE day >= ?"
            " UNION SELECT user_id, day FROM activity_voice WHERE day >= ? AND seconds >= ?",
            (self.first_day, self.first_day, ACTIVE_VOICE_SECONDS),
        ):
            active.setdefault(uid, set()).add(day)
        for (uid, day), (seconds, _) in voice.items():
            if day >= self.first_day and seconds >= ACTIVE_VOICE_SECONDS:
                active.setdefault(uid, set()).add(day)
        return active

    def neutral_days(self) -> set[int]:
        """Finished days that cannot count against anybody; see the module docstring."""
        today = day_of(self.clock())
        seen: dict[int, float] = {}
        rows = self.store.observations_overlapping(day_start(self.first_day), day_start(today))
        for start, end in _merge([(o.started_at, o.ended_at) for o in rows]):
            start, end = max(start, day_start(self.first_day)), min(end, day_start(today))
            while start < end:
                day = day_of(start)
                stop = min(end, day_start(day + 1))
                seen[day] = seen.get(day, 0.0) + stop - start
                start = stop
        missed = {d for d in range(self.first_day, today) if DAY - seen.get(d, 0.0) > MAX_MISSED_SECONDS}
        return missed | {self.first_day}

    def carries(self) -> dict[int, Carry]:
        rows = self.conn.execute("SELECT user_id, day, days, best FROM activity_carry")
        return {uid: Carry(day, days, best) for uid, day, days, best in rows}

    def carry_over(self, user_id: int, days: int, best: int) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO activity_carry (user_id, day, days, best) VALUES (?, ?, ?, ?)",
            (user_id, day_of(self.clock()) - 1, days, best),
        )

    def streaks(self, last: int | None = None) -> dict[int, Streak]:
        last = day_of(self.clock()) if last is None else last
        return compute_streaks(
            self.active_days(), self.neutral_days(), self.carries(), self.first_day, last
        )

    def _month_days(self) -> tuple[int, int]:
        start, end = month_bounds(month_of(self.clock()))
        return day_of(start), day_of(end)

    def _month_voice(self, guild: discord.Guild, voice: OpenVoice) -> dict[int, int]:
        """Whole minutes, so that members who look equal share a rank."""
        low, high = self._month_days()
        totals: dict[int, float] = dict(
            self.conn.execute(
                "SELECT user_id, SUM(seconds) FROM activity_voice WHERE day >= ? AND day < ?"
                " GROUP BY user_id",
                (low, high),
            )
        )
        for (uid, day), (seconds, _) in voice.items():
            if low <= day < high:
                totals[uid] = totals.get(uid, 0.0) + seconds
        return {uid: round(sec) // 60 for uid, sec in totals.items() if _member(guild, uid)}

    def _month_messages(self) -> dict[int, int]:
        return dict(
            self.conn.execute(
                "SELECT user_id, SUM(count) FROM activity_messages WHERE day >= ? AND day < ?"
                " GROUP BY user_id",
                self._month_days(),
            )
        )

    def last_seen(self, user_id: int, voice: OpenVoice) -> float | None:
        times = [last for (uid, _), (_, last) in voice.items() if uid == user_id]
        for table in ("activity_voice", "activity_messages"):
            times += self.conn.execute(
                f"SELECT MAX(last_at) FROM {table} WHERE user_id = ?", (user_id,)
            ).fetchone()
        return max((t for t in times if t is not None), default=None)

    # what members see ---------------------------------------------------

    def profile(self, member: discord.Member) -> Profile:
        today = day_of(self.clock())
        open_voice = self._open_voice()
        active, neutral = self.active_days(open_voice), self.neutral_days()
        carries = self.carries()
        streak = compute_streaks(active, neutral, carries, self.first_day, today).get(member.id, Streak())
        mine, carry = active.get(member.id, set()), carries.get(member.id)
        counted_from = self.first_day
        if member.joined_at is not None:
            counted_from = max(counted_from, day_of(member.joined_at.timestamp()))

        def mark(day: int) -> str:
            carried = carry is not None and carry.day - carry.days < day <= carry.day
            if day in mine or carried:
                return "🟩"
            return "➖" if day in neutral or day < counted_from else "⬜"

        voice = self._month_voice(member.guild, open_voice)
        return Profile(
            name=member.display_name,
            avatar=member.display_avatar.url,
            streak=streak.current,
            best=streak.best,
            active_today=today in mine,
            voice_seconds=voice.get(member.id, 0) * 60,
            voice_rank=next((rank for rank, uid, _ in ranked(voice) if uid == member.id), None),
            messages=self._month_messages().get(member.id, 0),
            marks="".join(mark(day) for day in range(today - GAUGE_DAYS + 1, today + 1)),
            last_seen=self.last_seen(member.id, open_voice),
        )

    def board(self, guild: discord.Guild, tab: str, last: int | None = None) -> Board:
        note = ACTIVE_RULE
        if tab == "streak":
            values = {uid: s.current for uid, s in self.streaks(last).items()}
        elif tab == "voice":
            values = self._month_voice(guild, self._open_voice())
            note = "이번 달 1일부터 지금까지예요."
        else:
            values = self._month_messages()
            started = day_start(self.first_day)
            note = "이번 달 1일부터 지금까지예요."
            if month_of(started) == month_of(self.clock()):
                date = datetime.fromtimestamp(started, KST)
                note = f"{date.month}월 {date.day}일부터 센 기록이에요."
        rows = ranked({uid: value for uid, value in values.items() if _member(guild, uid)})
        shown, rest = rows[:TOP_N], rows[TOP_N:]
        text = {
            "streak": lambda v: f"{v}일",
            "voice": lambda v: format_duration(v * 60),
            "chat": lambda v: f"{v:,}개",
        }[tab]
        return Board(
            rows=tuple((rank, ui.who(guild, uid), text(v)) for rank, uid, v in shown),
            tied=sum(1 for rank, _, _ in rest if rank == shown[-1][0]),
            note=note,
        )

    async def show(self, interaction: discord.Interaction, member: discord.Member) -> None:
        if member.bot:
            raise ui.Refusal("봇의 활동은 세지 않아요.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        view = ProfileCard(self, self.profile(member), share=member.id == interaction.user.id)
        try:
            await interaction.followup.send(
                view=view, ephemeral=True, allowed_mentions=ui.NO_MENTIONS
            )
        finally:
            view.stop()

    async def share(self, interaction: discord.Interaction) -> None:
        member, now = interaction.user, self.clock()
        if now - self._shared_at.get(member.id, 0.0) < SHARE_COOLDOWN_SECONDS:
            raise ui.Refusal("방금 자랑했어요. 1분 뒤에 다시 할 수 있어요.")
        self._shared_at[member.id] = now
        try:
            await interaction.response.defer(thinking=True)
            card = ProfileCard(self, self.profile(member), share=False)
            await ui.post(interaction.followup, card)
        except BaseException:
            self._shared_at.pop(member.id, None)
            raise

    # background ---------------------------------------------------------

    def on_channel_delete(self, channel_id: int) -> None:
        if self.store.get_setting(CHANNEL_KEY) == str(channel_id):
            self.store.set_setting(CHANNEL_KEY, "")
        rule = self.quiet_rule()
        if rule is not None and rule.channel_id == channel_id:
            self.store.set_setting(QUIET_KEY, json.dumps({**vars(rule), "channel_id": 0}))

    async def tick(self, guild: discord.Guild) -> None:
        for name, job in (
            ("weekly", self._weekly),
            ("digest", self._digest),
            ("restore", self._restore_active),
            ("quiet", self._quiet_run),
        ):
            # Checked every time: a job may have waited while the connection dropped.
            if guild.unavailable or not guild.chunked or not self.bot.tracker.connected:
                return
            if self.clock() < self._retry_at.get(name, 0.0):
                continue
            try:
                await job(guild)
            except Exception:
                self._retry_at[name] = self.clock() + RETRY_SECONDS
                log.exception("activity job %s failed", name)

    async def _announce(
        self, channel: discord.abc.Messageable, key: str, day: int, card: ui.Card
    ) -> None:
        """Post at most once per `day`. Claimed first: after a crash in between, a missing
        post is better than a second one."""
        before = self.store.get_setting(key) or ""
        self.store.set_setting(key, str(day))
        try:
            await ui.post(channel, card)
        except Exception:
            self.store.set_setting(key, before)
            raise

    def _news_channel(self, guild: discord.Guild) -> discord.abc.Messageable | None:
        return guild.get_channel(int(self.store.get_setting(CHANNEL_KEY) or 0))

    async def _weekly(self, guild: discord.Guild) -> None:
        now = datetime.fromtimestamp(self.clock(), KST)
        today = day_of(self.clock())
        if now.weekday() == 6 and now.hour >= WEEKLY_HOUR:
            sunday = today
        elif now.weekday() == 0 and now.hour < DAILY_HOUR:  # the bot was down on Sunday night
            sunday = today - 1
        else:
            return
        channel = self._news_channel(guild)
        if channel is None or sunday < self.first_day or self.store.get_setting(WEEKLY_KEY) == str(sunday):
            return
        board = self.board(guild, "streak", sunday)
        if board.rows:
            await self._announce(channel, WEEKLY_KEY, sunday, weekly_card(self, board))

    async def _digest(self, guild: discord.Guild) -> None:
        """New records of yesterday, whose activity is final."""
        yesterday = day_of(self.clock()) - 1
        channel = self._news_channel(guild)
        if (
            datetime.fromtimestamp(self.clock(), KST).hour < DAILY_HOUR
            or channel is None
            or yesterday < self.first_day
            or self.store.get_setting(DIGEST_KEY) == str(yesterday)
        ):
            return
        news = [
            (ui.who(guild, uid), s.current, s.record)
            for uid, s in self.streaks(yesterday).items()
            if (s.record or (s.personal and is_milestone(s.current)))
            and _member(guild, uid) is not None
        ]
        if news:
            await self._announce(channel, DIGEST_KEY, yesterday, digest_card(self, news))
        else:
            self.store.set_setting(DIGEST_KEY, str(yesterday))

    # quiet members ------------------------------------------------------

    def quiet_rule(self) -> QuietRule | None:
        raw = self.store.get_setting(QUIET_KEY)
        return QuietRule(**json.loads(raw)) if raw else None

    def _quiet_rows(self) -> list[QuietRow]:
        return [
            QuietRow(*row)
            for row in self.conn.execute(
                "SELECT user_id, since, warned_told, role_id, role_told, problem, problem_told"
                " FROM activity_quiet"
            )
        ]

    def _quiet_row(self, user_id: int) -> QuietRow | None:
        return next((row for row in self._quiet_rows() if row.user_id == user_id), None)

    def _forget(self, user_id: int) -> None:
        self.conn.execute("DELETE FROM activity_quiet WHERE user_id = ?", (user_id,))

    def _set_problem(self, user_id: int, problem: str) -> None:
        self.conn.execute(
            "UPDATE activity_quiet SET problem = ? WHERE user_id = ?", (problem, user_id)
        )

    def _last_active_days(self, guild: discord.Guild, voice: OpenVoice) -> dict[int, int]:
        """The day each member's inactivity is counted from."""
        latest: dict[int, int] = dict(
            self.conn.execute(
                "SELECT user_id, MAX(day) FROM (SELECT user_id, day FROM activity_messages"
                " UNION ALL SELECT user_id, day FROM activity_voice WHERE seconds >= ?)"
                " GROUP BY user_id",
                (ACTIVE_VOICE_SECONDS,),
            )
        )
        for (uid, day), (seconds, _) in voice.items():
            if seconds >= ACTIVE_VOICE_SECONDS:
                latest[uid] = max(latest.get(uid, day), day)
        carries = self.carries()
        out: dict[int, int] = {}
        for member in guild.members:
            if member.bot:
                continue
            days = [self.first_day, latest.get(member.id, 0)]
            if member.joined_at is not None:
                days.append(day_of(member.joined_at.timestamp()))
            if member.id in carries and carries[member.id].days:
                days.append(carries[member.id].day)
            out[member.id] = max(days)
        return out

    async def _restore(self, guild: discord.Guild, user_id: int) -> None:
        """Take the role back from a member who is active again."""
        async with self._lock:
            row, member = self._quiet_row(user_id), guild.get_member(user_id)
            # Rows of members who left are cleaned up in _restore_active, which knows that
            # the member list is complete.
            if row is None or member is None or guild.unavailable:
                return
            role = guild.get_role(row.role_id) if row.role_id else None
            # Not member.roles: Discord may not have told us yet about the role we just gave.
            if role is not None:
                problem = cannot_change(guild, role)
                if problem is None:
                    try:
                        await member.remove_roles(role, reason=REASON)
                    except discord.NotFound:
                        pass  # the member or the role is gone
                    except discord.HTTPException as exc:
                        log.warning("could not take role %s from %s: %s", role.id, user_id, exc)
                        problem = "디스코드가 거절했어요. 봇 역할의 순서와 권한을 확인해 주세요."
                if problem is not None:
                    self._set_problem(user_id, problem)
                    return
            self._forget(user_id)

    async def _restore_active(self, guild: discord.Guild) -> None:
        """Voice activity has no event of its own, so look for it here. Failed removals are
        tried again once a day, also while the inactivity rule is off."""
        today = day_of(self.clock())
        retry = (
            datetime.fromtimestamp(self.clock(), KST).hour >= DAILY_HOUR
            and self.store.get_setting(REMOVAL_KEY) != str(today)
        )
        if retry:
            self.store.set_setting(REMOVAL_KEY, str(today))
        rows = self._quiet_rows()
        if not rows:
            return
        last = self._last_active_days(guild, self._open_voice())
        for row in rows:
            if row.user_id not in last:
                self._forget(row.user_id)  # left the server
            elif last[row.user_id] > row.since and (retry or not (row.role_id and row.problem)):
                await self._restore(guild, row.user_id)

    async def _give(self, guild: discord.Guild, user_id: int, role_id: int) -> None:
        async with self._lock:
            row, member = self._quiet_row(user_id), guild.get_member(user_id)
            # They may have written something while earlier members were handled.
            if row is None or row.role_id or member is None:
                return
            role = guild.get_role(role_id)
            if role is None:
                problem = "정해 둔 역할이 지워졌어요. `/활동설정 미활동`에서 다시 정해 주세요."
            else:
                problem = cannot_change(guild, role)
            if problem is None:
                # Recorded first: after a crash in between, the role is still taken back.
                self.conn.execute(
                    "UPDATE activity_quiet SET role_id = ?, problem = NULL WHERE user_id = ?",
                    (role_id, user_id),
                )
                try:
                    await member.add_roles(role, reason=REASON)
                except discord.HTTPException as exc:
                    log.warning("could not give role %s to %s: %s", role_id, user_id, exc)
                    problem = "디스코드가 거절했어요. 봇 역할의 순서와 권한을 확인해 주세요."
            if problem is not None:
                self.conn.execute(
                    "UPDATE activity_quiet SET role_id = NULL, problem = ? WHERE user_id = ?",
                    (problem, user_id),
                )
            else:  # a later failure to take it back is news again
                self.conn.execute(
                    "UPDATE activity_quiet SET problem_told = NULL WHERE user_id = ?", (user_id,)
                )

    async def _quiet_run(self, guild: discord.Guild) -> None:
        rule, today = self.quiet_rule(), day_of(self.clock())
        if rule is None or datetime.fromtimestamp(self.clock(), KST).hour < DAILY_HOUR:
            return
        if self.store.get_setting(QUIET_RUN_KEY) != str(today):
            # Claimed first, so that a role that cannot be given is tried once a day.
            self.store.set_setting(QUIET_RUN_KEY, str(today))
            last = self._last_active_days(guild, self._open_voice())
            quiet = self._quiet_days(last)
            # All rows before the first request: whoever writes something while others get
            # their role has a row to lose, and is skipped.
            for uid, days in quiet.items():
                if days >= rule.warn_days:
                    self.conn.execute(
                        "INSERT OR IGNORE INTO activity_quiet (user_id, since) VALUES (?, ?)",
                        (uid, last[uid]),
                    )
            for uid, days in quiet.items():
                if days >= rule.role_days:
                    if guild.unavailable:
                        return
                    try:
                        await self._give(guild, uid, rule.role_id)
                    except Exception:  # the others still get their turn
                        log.exception("could not give the quiet role to %s", uid)
        channel = guild.get_channel(rule.channel_id)
        if channel is not None and self.store.get_setting(QUIET_CARD_KEY) != str(today):
            await self._post_quiet(guild, channel, today)

    def _quiet_days(self, last_active: Mapping[int, int]) -> dict[int, int]:
        """Finished days without activity per member, leaving out neutral days."""
        today, neutral = day_of(self.clock()), self.neutral_days()
        return {
            uid: sum(1 for day in range(last + 1, today) if day not in neutral)
            for uid, last in last_active.items()
        }

    async def _post_quiet(
        self, guild: discord.Guild, channel: discord.abc.Messageable, today: int
    ) -> None:
        rows = [
            row
            for row in self._quiet_rows()
            if row.warned_told is None
            or (row.role_id and row.role_told is None)
            or (row.problem and row.problem_told is None)
        ]
        if not rows:
            return
        voice = self._open_voice()
        days = self._quiet_days(self._last_active_days(guild, voice))
        warned, given, not_given, not_removed = [], [], [], []
        told: list[int] = []
        for row in rows:
            if row.user_id not in days:
                continue
            name = ui.who(guild, row.user_id)
            line = QuietLine(name, days[row.user_id], self.last_seen(row.user_id, voice))
            new_problem = row.problem is not None and row.problem_told is None
            if row.role_id and row.role_told is None and row.problem is None:
                given.append(line)
            elif row.warned_told is None and row.role_id is None:
                warned.append(line)
            elif not new_problem:
                continue
            if new_problem:
                (not_removed if row.role_id else not_given).append((name, row.problem))
            told.append(row.user_id)
        if not told:
            return
        card = quiet_card(
            QuietReport(tuple(warned), tuple(given), tuple(not_given), tuple(not_removed))
        )
        with self.store.transaction():
            for uid in told:
                self.conn.execute(
                    "UPDATE activity_quiet SET warned_told = COALESCE(warned_told, :day),"
                    " role_told = CASE WHEN role_id IS NULL THEN NULL ELSE COALESCE(role_told, :day) END,"
                    " problem_told = CASE WHEN problem IS NULL THEN NULL"
                    " ELSE COALESCE(problem_told, :day) END WHERE user_id = :uid",
                    {"day": today, "uid": uid},
                )
        try:
            await self._announce(channel, QUIET_CARD_KEY, today, card)
        except Exception:
            # One card a day, so everything marked today was on this one.
            with self.store.transaction():
                for column in ("warned_told", "role_told", "problem_told"):
                    self.conn.execute(
                        f"UPDATE activity_quiet SET {column} = NULL WHERE {column} = ?", (today,)
                    )
            raise


def cannot_change(guild: discord.Guild, role: discord.Role) -> str | None:
    """Why the bot cannot give or take this role now; None when it can."""
    if not guild.me.guild_permissions.manage_roles:
        return "봇 역할에 \"역할 관리\" 권한이 필요해요."
    if role >= guild.me.top_role:
        return "서버 설정에서 봇 역할을 이 역할보다 위로 옮겨 주세요."
    return None


def _member(guild: discord.Guild, user_id: int) -> discord.Member | None:
    member = guild.get_member(user_id)
    return None if member is None or member.bot else member


# commands ---------------------------------------------------------------


def check_channel(channel: discord.TextChannel) -> None:
    access = channel.permissions_for(channel.guild.me)
    missing = [
        label
        for label, ok in (("채널 보기", access.view_channel), ("메시지 보내기", access.send_messages))
        if not ok
    ]
    if missing:
        raise ui.Refusal(f"{channel.mention}에서 봇에게 권한이 필요해요: {', '.join(missing)}")


def build_commands(activity: Activity) -> list[app_commands.Command | app_commands.Group]:
    store = activity.store

    @app_commands.command(name="내활동", description="연속 기록과 이번 달 활동 보기")
    @app_commands.guild_only()
    @app_commands.rename(member="회원")
    @app_commands.describe(member="비우면 내 활동을 보여줘요")
    async def me_command(
        interaction: discord.Interaction, member: discord.Member | None = None
    ) -> None:
        await activity.show(interaction, member or interaction.user)

    @app_commands.command(name="활동순위", description="연속 기록, 통화, 채팅 순위 보기")
    @app_commands.guild_only()
    async def rank_command(interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        card = RankCard(activity, "streak", activity.board(interaction.guild, "streak"))
        await ui.post(interaction.followup, card)

    group = app_commands.Group(
        name="활동설정",
        description="활동 소식과 미활동 알림 설정",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @group.command(name="채널", description="주간 순위와 새 기록을 올릴 채널 (비우면 꺼요)")
    @app_commands.rename(channel="채널")
    async def channel_command(
        interaction: discord.Interaction, channel: discord.TextChannel | None = None
    ) -> None:
        if channel is None:
            store.set_setting(CHANNEL_KEY, "")
            await ui.reply(interaction, "활동 소식을 껐어요.")
            return
        check_channel(channel)
        store.set_setting(CHANNEL_KEY, str(channel.id))
        await ui.reply(
            interaction,
            f"{channel.mention}에 일요일 밤 9시마다 주간 순위를 올려요. "
            "새 기록이 나오면 다음 날 낮 12시에 모아서 한 번 알려요.",
        )

    @group.command(name="미활동", description="활동이 없는 회원 알림과 역할 (모두 비우면 꺼요)")
    @app_commands.rename(warn_days="경고일수", role_days="역할일수", role="역할", channel="알림채널")
    @app_commands.describe(
        warn_days="이만큼 활동이 없으면 알림채널에 알려요",
        role_days="이만큼 활동이 없으면 역할을 줘요",
        channel="운영진만 보는 채널",
    )
    async def quiet_command(
        interaction: discord.Interaction,
        warn_days: app_commands.Range[int, 1, 365] | None = None,
        role_days: app_commands.Range[int, 1, 365] | None = None,
        role: discord.Role | None = None,
        channel: discord.TextChannel | None = None,
    ) -> None:
        given = (warn_days, role_days, role, channel)
        if all(value is None for value in given):
            store.set_setting(QUIET_KEY, "")
            await ui.reply(interaction, "미활동 알림을 껐어요. 이미 준 역할은 다시 활동하면 빠져요.")
            return
        if any(value is None for value in given):
            raise ui.Refusal("경고일수, 역할일수, 역할, 알림채널을 모두 골라 주세요.")
        if role_days < warn_days:
            raise ui.Refusal("역할일수는 경고일수와 같거나 더 길어야 해요.")
        problem = role_problem(interaction.guild, role, interaction.user)
        if problem is not None:
            raise ui.Refusal(problem)
        check_channel(channel)
        rule = QuietRule(warn_days, role_days, role.id, channel.id)
        store.set_setting(QUIET_KEY, json.dumps(vars(rule)))
        await ui.reply(
            interaction,
            f"{warn_days}일 동안 활동이 없으면 {channel.mention}에 알리고, "
            f"{role_days}일이 되면 {role.mention} 역할을 줘요. 하루 한 번 낮 12시에 확인해요.",
        )

    @group.command(name="연속기록", description="전에 쓰던 봇의 연속 기록 이어받기 (어제까지 기준)")
    @app_commands.rename(member="회원", days="일수", best="최고")
    @app_commands.describe(days="어제까지 이어진 날수", best="지금까지 가장 길었던 날수")
    async def carry_command(
        interaction: discord.Interaction,
        member: discord.Member,
        days: app_commands.Range[int, 0, 9999],
        best: app_commands.Range[int, 0, 9999],
    ) -> None:
        if member.bot:
            raise ui.Refusal("봇의 활동은 세지 않아요.")
        if best < days:
            raise ui.Refusal("최고 기록은 일수와 같거나 더 커야 해요.")
        activity.carry_over(member.id, days, best)
        now = activity.streaks()[member.id]
        await ui.reply(
            interaction,
            f"{ui.plain(member.display_name, 32)}님의 기록을 어제까지 {days}일로 맞췄어요. "
            f"지금 {now.current}일 연속, 최고 {now.best}일이에요.",
        )

    commands: list[app_commands.Command | app_commands.Group] = [me_command, rank_command, group]
    for command in commands:

        @command.error
        async def failed(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
            await ui.report(interaction, error)

    return commands


# previews ---------------------------------------------------------------


def previews() -> dict[str, ui.Card]:
    def bold(name: str) -> str:  # what ui.who gives
        return f"**{ui.plain(name, 32)}**"

    now = datetime.now(KST).timestamp()
    avatar = "https://cdn.discordapp.com/embed/avatars/0.png"
    names = ["민수", "휘핑이좋아", "새벽감성", "딸기라떼", "론노", "겨울밤", "고기만두", "도토리", "하늘색", "라면왕"]
    long_name = "*이름이_아주_긴_스팀_친구_서른두_글자를_꽉_채운_회원*"
    longest_who = bold(long_name)
    full = Profile("민수", avatar, 45, 60, True, 153_000, 1, 1284, "⬜🟩🟩🟩🟩➖🟩🟩🟩🟩🟩🟩🟩🟩", now - 300)
    waiting = Profile("딸기라떼", avatar, 6, 12, False, 9_300, 8, 42, "⬜⬜🟩🟩⬜⬜⬜🟩🟩🟩🟩🟩🟩⬜", now - 70_000)
    stopped = Profile("겨울밤", avatar, 0, 21, False, 0, None, 0, "⬜" * GAUGE_DAYS, now - 20 * DAY)
    new = Profile("처음온사람", avatar, 0, 0, False, 0, None, 0, "➖" * (GAUGE_DAYS - 1) + "⬜", None)
    long = Profile(long_name, avatar, 1250, 1250, True, 2_600_000, 1, 123_456, "🟩" * GAUGE_DAYS, now)

    def board(values: list[str], note: str, tied: int = 0) -> Board:
        ranks = (1, 2, 2, 4, 5, 6, 7, 8, 9, 10)
        return Board(tuple(zip(ranks, map(bold, names), values)), tied, note)

    days = board([f"{d}일" for d in (45, 30, 30, 21, 14, 12, 9, 7, 5, 3)], ACTIVE_RULE, 2)
    voice = board(
        [format_duration(m * 60) for m in (2550, 1820, 1820, 1500, 960, 720, 410, 155, 90, 12)],
        "이번 달 1일부터 지금까지예요.",
    )
    chat = board(
        [f"{n:,}개" for n in (1284, 960, 960, 512, 300, 122, 80, 42, 10, 3)], "12월 24일부터 센 기록이에요."
    )
    longest = Board(tuple((i, longest_who, "1250일") for i in range(1, 11)), 34, ACTIVE_RULE)
    warned = (QuietLine(bold("겨울밤"), 21, now - 21 * DAY), QuietLine(bold("고기만두"), 20, None))
    given = (QuietLine(bold("도토리"), 30, now - 30 * DAY),)
    reason = "서버 설정에서 봇 역할을 이 역할보다 위로 옮겨 주세요."
    many = tuple(QuietLine(longest_who, 365, now - 365 * DAY) for _ in range(44))
    failing = tuple((longest_who, reason) for _ in range(44))
    return {
        "내 활동": ProfileCard(None, full),
        "내 활동, 오늘은 아직": ProfileCard(None, waiting),
        "내 활동, 기록 끊김": ProfileCard(None, stopped),
        "내 활동, 처음": ProfileCard(None, new),
        "내 활동, 가장 긴 글": ProfileCard(None, long),
        "자랑한 카드": ProfileCard(None, full, share=False),
        "연속 기록 순위": RankCard(None, "streak", days),
        "통화 순위": RankCard(None, "voice", voice),
        "채팅 순위": RankCard(None, "chat", chat),
        "순위, 비어 있음": RankCard(None, "streak", Board(note=ACTIVE_RULE)),
        "순위, 가장 긴 글": RankCard(None, "streak", longest),
        "주간 순위": weekly_card(None, days),
        "새 기록": digest_card(None, [(bold("민수"), 61, True), (bold("휘핑이좋아"), 30, False), (bold("론노"), 7, False)]),
        "새 기록, 가장 긴 글": digest_card(None, [(longest_who, 1250, True)] * 44),
        "조용한 회원": quiet_card(QuietReport(warned, given)),
        "조용한 회원, 권한 문제": quiet_card(QuietReport((), (), ((bold("도토리"), reason),), ((bold("론노"), reason),))),
        "조용한 회원, 가장 긴 글": quiet_card(QuietReport(many, many, failing, failing)),
    }
