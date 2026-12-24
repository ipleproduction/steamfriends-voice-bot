"""SQLite persistence.

Times are UNIX epoch seconds (float). Discord IDs are stored as INTEGER
(snowflakes fit in a signed 64-bit integer) and rendered as strings at the edges.

Tables:
  observations   periods during which the bot was connected and receiving voice events
  segments       one row per (member, constant voice state) interval; ended_at NULL while open
  names          last display name seen per member
  settings       key/value (announce channel)
  excluded_channels
  announcements  one row per announced month (idempotency of the monthly post)
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Generator, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY,
    started_at REAL NOT NULL,
    ended_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS segments (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL,
    self_mute INTEGER NOT NULL,
    self_deaf INTEGER NOT NULL,
    server_mute INTEGER NOT NULL,
    server_deaf INTEGER NOT NULL,
    alone INTEGER NOT NULL,
    afk INTEGER NOT NULL,
    excluded INTEGER NOT NULL,
    close_reason TEXT
);
CREATE INDEX IF NOT EXISTS segments_open ON segments(user_id) WHERE ended_at IS NULL;
CREATE INDEX IF NOT EXISTS segments_start ON segments(started_at);
CREATE INDEX IF NOT EXISTS segments_end ON segments(ended_at);
CREATE TABLE IF NOT EXISTS names (
    user_id INTEGER PRIMARY KEY,
    display_name TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS excluded_channels (
    channel_id INTEGER PRIMARY KEY,
    added_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS announcements (
    month TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('posting', 'posted', 'skipped')),
    channel_id INTEGER,
    message_id INTEGER,
    updated_at REAL NOT NULL
);
"""


@dataclass(frozen=True)
class VoiceState:
    """What the bot records about one member in voice. Equality decides segment splits."""

    user_id: int
    channel_id: int
    self_mute: bool
    self_deaf: bool
    server_mute: bool
    server_deaf: bool
    alone: bool
    afk: bool
    excluded: bool


@dataclass(frozen=True)
class Segment:
    id: int
    state: VoiceState
    started_at: float
    ended_at: float | None

    @property
    def user_id(self) -> int:
        return self.state.user_id


@dataclass(frozen=True)
class Observation:
    id: int
    started_at: float
    ended_at: float


@dataclass(frozen=True)
class Announcement:
    month: str
    state: str
    channel_id: int | None
    message_id: int | None


_SEGMENT_COLUMNS = (
    "id, user_id, channel_id, started_at, ended_at, self_mute, self_deaf,"
    " server_mute, server_deaf, alone, afk, excluded"
)


def _segment(row: tuple) -> Segment:
    (sid, uid, cid, start, end, smute, sdeaf, mute, deaf, alone, afk, excluded) = row
    state = VoiceState(
        user_id=uid,
        channel_id=cid,
        self_mute=bool(smute),
        self_deaf=bool(sdeaf),
        server_mute=bool(mute),
        server_deaf=bool(deaf),
        alone=bool(alone),
        afk=bool(afk),
        excluded=bool(excluded),
    )
    return Segment(id=sid, state=state, started_at=start, ended_at=end)


class Store:
    def __init__(self, path: str) -> None:
        # Autocommit; multi-statement changes use transaction().
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self) -> Generator[None]:
        """Group writes atomically. Nested use joins the outer transaction."""
        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        try:
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

    # observations -------------------------------------------------------

    def open_observation(self, at: float) -> int:
        cur = self.conn.execute(
            "INSERT INTO observations (started_at, ended_at) VALUES (?, ?)", (at, at)
        )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def extend_observation(self, obs_id: int, at: float) -> None:
        self.conn.execute(
            "UPDATE observations SET ended_at = MAX(ended_at, ?) WHERE id = ?", (at, obs_id)
        )

    def last_observation_end(self) -> float | None:
        row = self.conn.execute("SELECT MAX(ended_at) FROM observations").fetchone()
        return row[0]

    def latest_observation_end(self) -> float | None:
        row = self.conn.execute(
            "SELECT ended_at FROM observations ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return row[0] if row else None

    def first_observation_start(self) -> float | None:
        row = self.conn.execute("SELECT MIN(started_at) FROM observations").fetchone()
        return row[0]

    def observations_overlapping(self, start: float, end: float) -> list[Observation]:
        rows = self.conn.execute(
            "SELECT id, started_at, ended_at FROM observations"
            " WHERE started_at < ? AND ended_at > ? ORDER BY started_at",
            (end, start),
        ).fetchall()
        return [Observation(*row) for row in rows]

    # segments -----------------------------------------------------------

    def open_segments(self) -> list[Segment]:
        rows = self.conn.execute(
            f"SELECT {_SEGMENT_COLUMNS} FROM segments WHERE ended_at IS NULL ORDER BY id"
        ).fetchall()
        return [_segment(row) for row in rows]

    def insert_segment(self, state: VoiceState, at: float) -> int:
        cur = self.conn.execute(
            "INSERT INTO segments (user_id, channel_id, started_at, ended_at, self_mute,"
            " self_deaf, server_mute, server_deaf, alone, afk, excluded)"
            " VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)",
            (
                state.user_id,
                state.channel_id,
                at,
                int(state.self_mute),
                int(state.self_deaf),
                int(state.server_mute),
                int(state.server_deaf),
                int(state.alone),
                int(state.afk),
                int(state.excluded),
            ),
        )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def close_segment(self, seg_id: int, at: float, reason: str) -> None:
        self.conn.execute(
            "UPDATE segments SET ended_at = MAX(started_at, ?), close_reason = ?"
            " WHERE id = ? AND ended_at IS NULL",
            (at, reason, seg_id),
        )

    def segments_overlapping(self, start: float, end: float) -> list[Segment]:
        rows = self.conn.execute(
            f"SELECT {_SEGMENT_COLUMNS} FROM segments"
            " WHERE started_at < ? AND (ended_at IS NULL OR ended_at > ?) ORDER BY id",
            (end, start),
        ).fetchall()
        return [_segment(row) for row in rows]

    # names --------------------------------------------------------------

    def upsert_name(self, user_id: int, display_name: str, at: float) -> None:
        self.conn.execute(
            "INSERT INTO names (user_id, display_name, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(user_id) DO UPDATE SET display_name = excluded.display_name,"
            " updated_at = excluded.updated_at",
            (user_id, display_name, at),
        )

    def names(self, user_ids: Iterable[int]) -> dict[int, str]:
        ids = list(user_ids)
        out: dict[int, str] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            marks = ",".join("?" for _ in chunk)
            for uid, name in self.conn.execute(
                f"SELECT user_id, display_name FROM names WHERE user_id IN ({marks})", chunk
            ):
                out[uid] = name
        return out

    # settings -----------------------------------------------------------

    def get_setting(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def excluded_channels(self) -> set[int]:
        return {row[0] for row in self.conn.execute("SELECT channel_id FROM excluded_channels")}

    def add_excluded_channel(self, channel_id: int, at: float) -> bool:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO excluded_channels (channel_id, added_at) VALUES (?, ?)",
            (channel_id, at),
        )
        return cur.rowcount > 0

    def remove_excluded_channel(self, channel_id: int) -> bool:
        cur = self.conn.execute(
            "DELETE FROM excluded_channels WHERE channel_id = ?", (channel_id,)
        )
        return cur.rowcount > 0

    # announcements ------------------------------------------------------

    def get_announcement(self, month: str) -> Announcement | None:
        row = self.conn.execute(
            "SELECT month, state, channel_id, message_id FROM announcements WHERE month = ?",
            (month,),
        ).fetchone()
        return Announcement(*row) if row else None

    def delete_announcement(self, month: str) -> None:
        self.conn.execute("DELETE FROM announcements WHERE month = ?", (month,))

    def set_announcement(
        self,
        month: str,
        state: str,
        at: float,
        channel_id: int | None = None,
        message_id: int | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO announcements (month, state, channel_id, message_id, updated_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(month) DO UPDATE SET state = excluded.state,"
            " channel_id = excluded.channel_id, message_id = excluded.message_id,"
            " updated_at = excluded.updated_at",
            (month, state, channel_id, message_id, at),
        )
