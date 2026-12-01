"""Bounded graduation of previously qualified coils using closed 15m evidence.

A newly issued plan uses the observed quote; an earlier trigger crossing is never a fill.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from algotrader.domain.crypto_screener_models import CryptoOpportunity, SetupLabel
from algotrader.domain.models import Candle, Direction, Quote
from algotrader.domain.scoring import classify_opportunity_grade, compute_3tier_ev_r
from algotrader.domain.spot_lead import SpotLeadEvidence

D = Decimal
COIL_FAMILIES = frozenset(
    (
        SetupLabel.COIL_SPRING_LONG,
        SetupLabel.VCP_COMPRESSION_LONG,
        SetupLabel.SHORT_SQUEEZE_ABSORPTION_LONG,
    )
)


def confirmed_coil_cross(bars: Sequence[Candle], trigger: Decimal, *, now: datetime) -> bool:
    if now.tzinfo is None or not trigger.is_finite() or trigger <= 0:
        return False
    if any(b.closed and (b.closed_at.tzinfo is None or b.closed_at > now) for b in bars):
        return False
    closed = sorted((b for b in bars if b.closed), key=lambda b: b.opened_at)[-2:]
    if len(closed) != 2 or not 0 <= (now - closed[-1].closed_at).total_seconds() <= 1200:
        return False
    prev, last = closed
    if abs((last.opened_at - prev.opened_at).total_seconds() - 900) > 0.01:
        return False
    if not all(v.is_finite() and v > 0 for b in closed for v in (b.open, b.high, b.low, b.close)):
        return False
    if any(not b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high for b in closed):
        return False
    span = last.high - last.low
    if span <= 0 or not prev.close < trigger <= last.close or last.close / trigger > D("1.02"):
        return False
    if (last.close - last.low) / span < D(".65") or (
        last.high - max(last.open, last.close)
    ) / span > D(".25"):
        return False
    q, b = last.quote_volume, last.taker_buy_quote_volume
    return bool(
        q.is_finite() and b.is_finite() and q > 0 and 0 < b < q and b / (q - b) >= D("1.12")
    )


def graduate_coil(
    opp: CryptoOpportunity,
    quote: Quote,
    bars: Sequence[Candle],
    evidence: SpotLeadEvidence,
    *,
    frozen_trigger: Decimal,
    now: datetime,
) -> CryptoOpportunity | None:
    if (
        opp.direction is not Direction.LONG
        or opp.setup_label not in COIL_FAMILIES
        or len(opp.checklist) != 5
        or not all(c[1] is True for c in opp.checklist)
        or not evidence.supportive
        or evidence.window_end is None
        or not 0 <= (now - evidence.window_end).total_seconds() <= 1200
        or not bars
        or evidence.window_end != max((b.closed_at for b in bars if b.closed), default=None)
        or evidence.observed_at > now
        or (now - evidence.observed_at).total_seconds() > 300
        or not quote.is_valid_book
        or not quote.is_fresh_at(now, max_age_seconds=60, max_future_seconds=5)
        or opp.breakout_trigger is None
        or abs(opp.breakout_trigger - frozen_trigger) > opp.instrument.price_tick
        or not confirmed_coil_cross(bars, frozen_trigger, now=now)
    ):
        return None
    entry = quote.mid
    stop = opp.breakout_stop or opp.suggested_stop
    targets = opp.suggested_targets
    if (
        not frozen_trigger <= entry <= frozen_trigger * D("1.02")
        or len(targets) < 2
        or not stop < entry < targets[0]
        or not all(a < b for a, b in zip(targets, targets[1:], strict=False))
    ):
        return None
    friction = entry * D(".002")
    if (targets[1] - entry - friction) / (entry - stop + friction) < D("1.50"):
        return None
    risk = entry - stop
    r1, r2, r3 = ((targets[min(i, len(targets) - 1)] - entry) / risk for i in range(3))
    ev = compute_3tier_ev_r(
        p_win=opp.estimated_win_rate_pct / D(100),
        r_t1=r1,
        r_t2=r2,
        r_t3=r3,
        spaced_t1_calibration=True,
    )
    grade = classify_opportunity_grade(
        ev_r=ev,
        conviction=opp.conviction or opp.score,
        asymmetric_rr=r2,
        checklist_passed=opp.checklist_verification.passed_count
        if opp.checklist_verification
        else None,
    )
    return replace(
        opp,
        current_price=entry,
        suggested_entry=entry,
        suggested_stop=stop,
        retest_stop=stop,
        breakout_stop=stop,
        publication_lane="ON_RADAR",
        execution_mode="EXECUTABLE",
        breakout_readiness_status="KINETIC_READY",
        risk_reward_ratio=((targets[1] - entry) / (entry - stop)).quantize(D(".01")),
        expected_value_r=ev,
        grade=grade.value,
        kinetic_reason="confirmed_15m_coil_cross_with_aligned_spot_flow",
    )
