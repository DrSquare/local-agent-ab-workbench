"""A run clock that adapters can advance, so simulated work has realistic span timings."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta


class RunClock:
    """Wall-clock time plus a simulated offset.

    Real adapters never call :meth:`advance`, so their spans carry true timestamps. The mock
    adapter advances the clock instead of sleeping, which keeps tests fast while the trace
    waterfall still shows plausible durations.
    """

    def __init__(self) -> None:
        self._offset = timedelta()

    def now(self) -> datetime:
        return datetime.now(UTC) + self._offset

    def advance(self, milliseconds: float) -> None:
        if milliseconds < 0:
            raise ValueError("clock can only move forward")
        self._offset += timedelta(milliseconds=milliseconds)
