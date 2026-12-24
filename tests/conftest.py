from __future__ import annotations

from datetime import datetime
from typing import Iterator

import pytest

from bot.config import KST
from bot.store import Store


def kst(*args: int) -> float:
    """Epoch seconds of a KST wall-clock time: kst(2026, 11, 30, 23, 0)."""
    return datetime(*args, tzinfo=KST).timestamp()


class Clock:
    def __init__(self, start: float) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def set(self, ts: float) -> None:
        self.now = ts

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def store(tmp_path) -> Iterator[Store]:
    s = Store(str(tmp_path / "voice.db"))
    yield s
    s.close()
