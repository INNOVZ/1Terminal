"""Versioned, paired Base-v3 15-minute entry experiment."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from algotrader.domain.models import Candle

LEGACY_POLICY = "st2-base-v3-confirm15-v1"
POLICY = "st2-base-v3-confirm15-v2"
BAR = timedelta(minutes=15)
WINDOW = timedelta(hours=1)
MAX_DELAY = timedelta(minutes=2)
D = Decimal
FLOORS_50BPS = {LEGACY_POLICY: D("1.20"), POLICY: D("1.00")}


@dataclass(frozen=True)
class EntryBook:
    bid: Decimal
    ask: Decimal
    observed_at: datetime


def first_check(signal_at: datetime) -> datetime:
    floor = signal_at.replace(minute=signal_at.minute // 15 * 15, second=0, microsecond=0)
    return floor + BAR * (1 if floor == signal_at else 2)


def confirmation(
    bars: Sequence[Candle], *, signal_at: datetime, boundary: datetime,
    level: Decimal, stop: Decimal, target: Decimal,
) -> str:
    """Evaluate the exact scheduled closed bar, with the initial partial bar guarded."""
    start = signal_at.replace(minute=signal_at.minute // 15 * 15, second=0, microsecond=0)
    relevant = [b for b in bars if start <= b.opened_at < boundary]
    by_open = {b.opened_at: b for b in relevant}
    if len(by_open) != len(relevant):
        return "unknown_candle_coverage"
    at = start
    while at < boundary:
        candle = by_open.get(at)
        if (
            candle is None or not candle.closed
            or not at + BAR - timedelta(seconds=1) <= candle.closed_at <= at + BAR
            or not all(p.is_finite() and p > 0 for p in (candle.open, candle.high, candle.low, candle.close))
            or not candle.low <= min(candle.open, candle.close) <= max(candle.open, candle.close) <= candle.high
        ):
            return "unknown_candle_coverage"
        if candle.low <= stop or candle.high >= target:
            if at < signal_at:
                return "unknown_signal_bar_touch"
            return "no_fill_stop_breached" if candle.low <= stop else "no_fill_target_already_reached"
        at += BAR
    if by_open[boundary - BAR].close >= level:
        # A still-open bar may already have touched a barrier as of collection.
        # It cannot confirm an entry, but a touch in its observed range vetoes it.
        for bar in bars:
            if bar.opened_at == boundary and not bar.closed:
                if not bar.low.is_finite() or not bar.high.is_finite() or not 0 < bar.low <= bar.high:
                    return "unknown_candle_coverage"
                if bar.low <= stop:
                    return "no_fill_stop_breached"
                if bar.high >= target:
                    return "no_fill_target_already_reached"
        return "confirmed"
    return "waiting" if boundary + BAR <= signal_at + WINDOW else "no_fill_no_confirmation"


def remaining_rr_50bps(ask: Decimal, stop: Decimal, target: Decimal) -> Decimal:
    cost = ask * D("0.005")
    return (target - ask - cost) / (ask - stop + cost)


def entry_status(
    book: EntryBook | None, *, after: datetime, received_at: datetime, deadline: datetime,
    stop: Decimal, target: Decimal, policy: str = POLICY,
) -> str:
    if received_at > deadline or book is None:
        return "unknown_book"
    if book.observed_at.tzinfo is None or not after <= book.observed_at <= received_at:
        return "unknown_book"
    if received_at - book.observed_at > timedelta(seconds=10):
        return "unknown_book"
    if not book.bid.is_finite() or not book.ask.is_finite() or not 0 < book.bid <= book.ask:
        return "unknown_book"
    if book.bid <= stop:
        return "no_fill_stop_breached"
    if book.ask >= target:
        return "no_fill_target_already_reached"
    if (book.ask - book.bid) / ((book.ask + book.bid) / 2) > D("0.0025"):
        return "no_fill_spread"
    if remaining_rr_50bps(book.ask, stop, target) < FLOORS_50BPS[policy]:
        return "no_fill_remaining_rr"
    return "filled"
