"""Closed-minute boundary evidence for PBU shadow outcomes."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from algotrader.domain.models import Candle

MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
MINUTE_OUTCOME_VERSION = "pbu-closed-minute-boundaries-v1"


def minute_floor(at: datetime) -> datetime:
    return at.replace(second=0, microsecond=0)


def hour_floor(at: datetime) -> datetime:
    return at.replace(minute=0, second=0, microsecond=0)


@dataclass(frozen=True)
class PbuOutcomeMinutes:
    entry: Sequence[Candle] = ()
    expiry: Sequence[Candle] = ()


def closed_minute_window(
    bars: Sequence[Candle], start: datetime, end: datetime, now: datetime,
) -> tuple[Candle, ...]:
    """Require one valid closed minute per slot in an aligned window of at most one hour."""
    count = (end - start) // MINUTE
    if (
        not 0 < count <= 60 or len(bars) != count or end > now
        or start != minute_floor(start) or end != minute_floor(end)
    ):
        return ()
    if any(bar.opened_at.utcoffset() is None or bar.closed_at.utcoffset() is None for bar in bars):
        return ()
    ordered = tuple(sorted(bars, key=lambda bar: bar.opened_at))
    for index, bar in enumerate(ordered):
        if (
            not bar.closed or bar.opened_at != start + index * MINUTE
            or not timedelta(0) <= bar.opened_at + MINUTE - bar.closed_at <= timedelta(milliseconds=1)
            or bar.closed_at > now
            or not all(value.is_finite() for value in (bar.low, bar.open, bar.close, bar.high))
            or not 0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
        ):
            return ()
    return ordered
