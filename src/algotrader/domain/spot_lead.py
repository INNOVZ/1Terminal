"""Aligned Binance spot/perpetual aggressor-flow evidence, never inferred from funding.

These features describe one venue. They do not identify traders or establish causality.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from algotrader.domain.models import Candle

D = Decimal


@dataclass(frozen=True, slots=True)
class SpotLeadEvidence:
    available: bool
    reason: str
    observed_at: datetime
    window_end: datetime | None = None
    spot_va6: Decimal | None = None
    spot_taker_ratio_1h: Decimal | None = None
    spot_quote_share_6h: Decimal | None = None
    spot_aggressor_balance_6h: Decimal | None = None
    perp_aggressor_balance_6h: Decimal | None = None

    @property
    def supportive(self) -> bool:
        return bool(
            self.available
            and self.spot_va6 is not None
            and self.spot_va6 >= D("1.35")
            and self.spot_taker_ratio_1h is not None
            and self.spot_taker_ratio_1h >= D("1.12")
            and self.spot_aggressor_balance_6h is not None
            and self.spot_aggressor_balance_6h > 0
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "policy_version": "binance-spot-flow-v1",
            "available": self.available,
            "reason": self.reason,
            "observed_at": self.observed_at.isoformat(),
            "window_end": self.window_end.isoformat() if self.window_end else None,
            "supportive": self.supportive,
            **{
                k: str(getattr(self, k)) if getattr(self, k) is not None else None
                for k in (
                    "spot_va6",
                    "spot_taker_ratio_1h",
                    "spot_quote_share_6h",
                    "spot_aggressor_balance_6h",
                    "perp_aggressor_balance_6h",
                )
            },
        }


def assess_spot_lead(
    spot: Sequence[Candle], perp: Sequence[Candle], *, now: datetime
) -> SpotLeadEvidence:
    def unavailable(reason: str) -> SpotLeadEvidence:
        return SpotLeadEvidence(False, reason, now)

    if now.tzinfo is None:
        return unavailable("naive_reference")
    windows = []
    for series in (spot, perp):
        # A future closed bar or duplicate cannot be silently dropped into a valid window.
        if any(b.closed and (b.closed_at.tzinfo is None or b.closed_at > now) for b in series):
            return unavailable("future_or_naive_bar")
        bars = sorted([b for b in series if b.closed], key=lambda b: b.closed_at)[-96:]
        if len(bars) != 96 or not 0 <= (now - bars[-1].closed_at).total_seconds() <= 1200:
            return unavailable("incomplete_or_stale_window")
        if any(
            abs((b.opened_at - a.opened_at).total_seconds() - 900) > 0.01
            for a, b in zip(bars, bars[1:], strict=False)
        ):
            return unavailable("noncontiguous_window")
        for b in bars:
            if (
                abs((b.closed_at - b.opened_at).total_seconds() - 900) > 0.01
                or not all(v.is_finite() and v > 0 for v in (b.open, b.high, b.low, b.close))
                or not b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high
            ):
                return unavailable("invalid_candle_geometry")
            if (
                not all(x.is_finite() for x in (b.quote_volume, b.taker_buy_quote_volume))
                or b.quote_volume < 0
                or not 0 <= b.taker_buy_quote_volume <= b.quote_volume
            ):
                return unavailable("invalid_aggressor_volume")
        windows.append(bars)
    s, p = windows
    if any(
        a.opened_at != b.opened_at or a.closed_at != b.closed_at for a, b in zip(s, p, strict=True)
    ):
        return unavailable("spot_perp_window_mismatch")
    sq = sum((b.quote_volume for b in s[-24:]), D(0))
    pq = sum((b.quote_volume for b in p[-24:]), D(0))
    prev = sum((b.quote_volume for b in s[-96:-24]), D(0)) / D(72)
    buy = sum((b.taker_buy_quote_volume for b in s[-4:]), D(0))
    total = sum((b.quote_volume for b in s[-4:]), D(0))
    if sq <= 0 or pq <= 0 or prev <= 0 or total - buy <= 0:
        return unavailable("no_observed_sell_denominator")
    return SpotLeadEvidence(
        True,
        "aligned_public_15m_klines",
        now,
        s[-1].closed_at,
        (sq / D(24)) / prev,
        buy / (total - buy),
        sq / (sq + pq),
        sum((2 * b.taker_buy_quote_volume - b.quote_volume for b in s[-24:]), D(0)) / sq,
        sum((2 * b.taker_buy_quote_volume - b.quote_volume for b in p[-24:]), D(0)) / pq,
    )
