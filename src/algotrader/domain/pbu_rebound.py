"""Frozen enrollment evidence for the PBU rebound comparison."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from algotrader.domain.models import Candle
from algotrader.domain.pbu_outcome_minutes import HOUR, hour_floor

REBOUND_VERSION = "pbu-rebound-rs6-taker-v1"
RS_REBOUND_PP = Decimal("3")
TAKER_BUY_SELL_FLOOR = Decimal("1.05")


def rebound_decision(relative_pp: Decimal | None, bar: Candle | None) -> tuple[str, Decimal | None]:
    ratio = None
    if bar is not None:
        buy, total = bar.taker_buy_quote_volume, bar.quote_volume
        if buy.is_finite() and total.is_finite() and 0 < buy < total:
            ratio = buy / (total - buy)
    return classify_rebound(relative_pp, ratio), ratio


def classify_rebound(relative_pp: Decimal | None, ratio: Decimal | None) -> str:
    if (relative_pp is None or not relative_pp.is_finite()
            or ratio is None or not ratio.is_finite() or ratio <= 0):
        return "rebound_inputs_unknown"
    if relative_pp >= RS_REBOUND_PP and ratio >= TAKER_BUY_SELL_FLOOR:
        return "rebound_withheld"
    return "entered"


@dataclass(frozen=True)
class PbuReboundEvidence:
    version: str
    relative_pp: Decimal | None
    taker_buy_sell_ratio: Decimal | None
    signal_bar_closed_at: datetime | None

    @property
    def decision(self) -> str:
        return classify_rebound(self.relative_pp, self.taker_buy_sell_ratio)


def _aligned_closed_hours(bars: Sequence[Candle], boundary: datetime) -> tuple[Candle, ...]:
    slots = sorted(
        (bar for bar in bars
         if bar.opened_at.utcoffset() is not None and bar.closed_at.utcoffset() is not None
         and boundary - 7 * HOUR <= bar.opened_at < boundary),
        key=lambda bar: bar.opened_at,
    )
    if len(slots) != 7 or any(
        not bar.closed or bar.opened_at != boundary - (7 - index) * HOUR
        or not timedelta(0) <= bar.opened_at + HOUR - bar.closed_at <= timedelta(milliseconds=1)
        or not bar.close.is_finite() or bar.close <= 0
        for index, bar in enumerate(slots)
    ):
        return ()
    return tuple(slots)


def capture_rebound_evidence(
    relative_pp: Decimal | None, bars: Sequence[Candle], btc_bars: Sequence[Candle], now: datetime,
) -> PbuReboundEvidence:
    """Use the same closed hour for both legs and retain the replay's two-decimal RS6 input."""
    boundary = hour_floor(now)
    aligned = _aligned_closed_hours(bars, boundary)
    benchmark = _aligned_closed_hours(btc_bars, boundary)
    signal = aligned[-1] if aligned else None
    relative = (
        Decimal(str(round(float(relative_pp), 2)))
        if aligned and benchmark and relative_pp is not None and relative_pp.is_finite() else None
    )
    _, ratio = rebound_decision(relative, signal)
    return PbuReboundEvidence(REBOUND_VERSION, relative, ratio, signal.closed_at if signal else None)
