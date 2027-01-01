"""Conservative, archive-only ST2 paths over closed hourly candles."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from algotrader.domain.models import Candle

D = Decimal
HOUR = timedelta(hours=1)
PathKind = Literal["plus30", "fixed_15r", "split_trail12"]


@dataclass(frozen=True)
class PathGrade:
    status: str
    observed_at: datetime | None = None
    net_r_24bps: Decimal | None = None
    net_r_50bps: Decimal | None = None


def grade_st2_path(
    bars: list[Candle],
    *,
    entered_at: datetime,
    as_of: datetime,
    entry: Decimal,
    stop: Decimal,
    kind: PathKind,
    frozen_target: Decimal | None = None,
    horizon_from: datetime | None = None,
) -> PathGrade:
    """Grade each path independently. Ambiguous ordering never earns +30% credit.

    The first and last hours may straddle the decision or horizon. Use those
    bars only to rule out touches. Expiry uses the last available whole-bar
    close inside the horizon. The runner's trailing changes start next bar.
    """
    risk = entry - stop
    if not D(0) < stop < entry:
        raise ValueError("ST2 requires a positive entry and a lower positive stop")
    target = entry * D("1.30") if kind == "plus30" else (frozen_target or entry + D("1.5") * risk)
    anchor = horizon_from or entered_at
    first_horizon = anchor + 24 * HOUR
    max_horizon = anchor + (36 if kind == "split_trail12" else 24) * HOUR
    current_stop = stop
    partial = False
    last_close: Decimal | None = None
    day_end = first_horizon
    slot = entered_at.replace(minute=0, second=0, microsecond=0)
    by_open = {
        bar.opened_at: bar for bar in bars
        if bar.closed and bar.opened_at.tzinfo is not None and bar.closed_at.tzinfo is not None
        and bar.opened_at >= slot and bar.closed_at <= as_of
        and HOUR - timedelta(seconds=1) <= bar.closed_at - bar.opened_at <= HOUR
        and all(p.is_finite() and p > 0 for p in (bar.open, bar.high, bar.low, bar.close))
        and bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
    }

    def exit_grade(status: str, price: Decimal, at: datetime) -> PathGrade:
        if kind == "plus30":
            return PathGrade(status, at)
        gross_r = (price - entry) / risk
        if partial:
            gross_r = ((target - entry) / risk + gross_r) / 2
        return PathGrade(
            status, at,
            round(gross_r - D("0.0024") * entry / risk, 4),
            round(gross_r - D("0.005") * entry / risk, 4),
        )

    while slot < day_end:
        bar = by_open.get(slot)
        if bar is None:
            # Give later selected scans a bounded chance to supply missing closed history.
            return PathGrade("unknown_missing_coverage" if as_of >= max_horizon + 6 * HOUR else "pending")
        slot_end = slot + HOUR
        target_touched = not partial and bar.high >= target
        stop_touched = bar.low <= current_stop
        if slot < entered_at or slot_end > day_end:
            if stop_touched or target_touched:
                return PathGrade("unknown_boundary_touch", bar.closed_at)
        else:
            if bar.open <= current_stop:
                return exit_grade("stop_first", bar.open, bar.opened_at)
            if not partial and bar.open >= target:
                if kind != "split_trail12":
                    return exit_grade("target_first", target, bar.opened_at)
                partial = True
                day_end = max_horizon
                if stop_touched:
                    return exit_grade("stop_first", current_stop, bar.closed_at)
            if stop_touched and target_touched and kind == "plus30":
                return PathGrade("unknown_barrier_order", bar.closed_at)
            if stop_touched:
                return exit_grade("stop_first", current_stop, bar.closed_at)
            if not partial and target_touched:
                if kind != "split_trail12":
                    return exit_grade("target_first", target, bar.closed_at)
                partial = True
                day_end = max_horizon
            if partial:
                current_stop = max(entry, current_stop, bar.high * D("0.88"))
            last_close = bar.close
        slot = slot_end

    if last_close is None:
        return PathGrade("unknown_missing_coverage")
    return exit_grade("expired", last_close, day_end)
