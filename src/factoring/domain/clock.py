from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Protocol


class Clock(Protocol):
    def today(self) -> date: ...

    def now(self) -> datetime: ...


class SimulationClock:
    """Deterministic virtual clock so aging, expiry, and 90-day PUG are testable."""

    def __init__(self, initial_date: date) -> None:
        self._current_date: date = initial_date

    def today(self) -> date:
        return self._current_date

    def now(self) -> datetime:
        return datetime.combine(self._current_date, time(12, 0), tzinfo=timezone.utc)

    def advance_days(self, days: int) -> date:
        if days < 0:
            raise ValueError("Cannot move simulation clock backwards")
        self._current_date = self._current_date + timedelta(days=days)
        return self._current_date

    def set_date(self, new_date: date) -> date:
        self._current_date = new_date
        return self._current_date
