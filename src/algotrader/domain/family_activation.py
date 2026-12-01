"""Versioned family activation hypotheses; not fitted probabilities or execution signals."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from algotrader.domain.crypto_screener_models import CryptoOpportunity, SetupLabel
from algotrader.domain.indicators import ema
from algotrader.domain.models import Candle, DerivativesSnapshot, Direction, Quote

D = Decimal
POLICY = "family-activation-v3-phase-aware"
COILS = frozenset(
    (
        SetupLabel.COIL_SPRING_LONG,
        SetupLabel.VCP_COMPRESSION_LONG,
        SetupLabel.SHORT_SQUEEZE_ABSORPTION_LONG,
        SetupLabel.FUNDING_SQUEEZE_SPRING_LONG,
        SetupLabel.OI_ACCUMULATION_LONG,
        SetupLabel.STEALTH_OI_ACCUMULATION,
        SetupLabel.RANGE_BOTTOM_ACCUMULATION_LONG,
    )
)
CONTINUATIONS = frozenset((SetupLabel.BREAKOUT_LONG, SetupLabel.CONTINUATION_LONG))


def assess_family_activation(
    opp: CryptoOpportunity,
    quote: Quote,
    bars: Sequence[Candle],
    derivatives: DerivativesSnapshot | None,
    *,
    now: datetime,
    relative_strength_6h_pp: Decimal | None,
    prior_lane: str,
    btc_cascade: bool = False,
    spot_coil_verified: bool = False,
) -> dict[str, Any]:
    family = (
        "coil_base"
        if opp.setup_label in COILS
        else "emerging_rs"
        if opp.setup_label is SetupLabel.MOMENTUM_EMERGING_LONG
        else "recovery_reclaim"
        if opp.setup_label is SetupLabel.RECOVERY_RECLAIM_LONG
        else "continuation"
        if opp.setup_label in CONTINUATIONS
        else "unsupported"
    )
    result: dict[str, Any] = {
        "policy": POLICY,
        "family": family,
        "prior_lane": prior_lane,
        "lane": "WATCHLIST_COIL",
        "available": False,
        "checks": {},
        "reason": "inputs_unavailable",
        "observed_at": now.isoformat(),
        "semantics": "Activation hypothesis; no calibrated probability, trigger fill or trade execution",
    }
    if opp.direction is Direction.SHORT:
        result.update(lane=prior_lane, available=True, reason="short_policy_unchanged")
        return result
    if (
        now.tzinfo is None
        or not quote.is_valid_book
        or not quote.is_fresh_at(now, max_age_seconds=60, max_future_seconds=5)
        or derivatives is None
        or not derivatives.is_fresh_at(now)
        or len(bars) < 24
    ):
        return result
    closed = list(bars[-24:])
    if (
        any(
            not b.closed
            or b.closed_at.tzinfo is None
            or b.opened_at.tzinfo is None
            or b.closed_at > now
            or abs((b.closed_at - b.opened_at).total_seconds() - 3600) > 0.01
            for b in closed
        )
        or not 0 <= (now - closed[-1].closed_at).total_seconds() <= 3900
        or any(
            abs((b.opened_at - a.opened_at).total_seconds() - 3600) > 0.01
            for a, b in zip(closed, closed[1:], strict=False)
        )
    ):
        return result
    for b in closed:
        if (
            not all(x.is_finite() and x > 0 for x in (b.open, b.high, b.low, b.close))
            or not b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high
            or not b.quote_volume.is_finite()
            or b.quote_volume < 0
        ):
            return result
    oi1, oi4, taker = (
        derivatives.open_interest_change_1h,
        derivatives.open_interest_change_4h,
        derivatives.taker_buy_sell_ratio,
    )
    if (
        any(x is None or not x.is_finite() for x in (oi1, oi4, taker, derivatives.funding_rate))
        or not derivatives.open_interest.is_finite()
        or derivatives.open_interest <= 0
    ):
        return result
    assert oi1 is not None and oi4 is not None and taker is not None
    prior = sum((b.quote_volume for b in closed[:-6]), D(0)) / 18
    if prior <= 0 or not opp.atr14.is_finite() or opp.atr14 <= 0:
        return result
    va = (sum((b.quote_volume for b in closed[-6:]), D(0)) / 6) / prior
    last = closed[-1]
    span = last.high - last.low
    breakout = last.close > max(b.high for b in closed[-6:-1])
    # Continuations need not print a second new high after an established break.
    # Every reference is fixed from earlier closed bars, not a future pivot.
    prior_range_high = max(b.high for b in closed[-12:-6])
    recent_break = any(b.close > prior_range_high for b in closed[-6:-1])
    ema_history = list(bars)
    ema_history_valid = (
        len(ema_history) >= 80
        and all(
            b.close.is_finite()
            and b.close > 0
            and b.closed
            and b.closed_at.tzinfo is not None
            and b.opened_at.tzinfo is not None
            and b.closed_at <= now
            and abs((b.closed_at - b.opened_at).total_seconds() - 3600) <= 0.01
            for b in ema_history
        )
        and all(
            abs((b.opened_at - a.opened_at).total_seconds() - 3600) < 0.01
            for a, b in zip(ema_history, ema_history[1:], strict=False)
        )
    )
    ema20 = ema([b.close for b in ema_history], 20)[-1] if ema_history_valid else last.close
    continuation_holding = (
        ema_history_valid
        and recent_break
        and last.close >= max(prior_range_high, ema20)
        and min(b.low for b in closed[-3:]) >= min(b.low for b in closed[-6:-3])
        and quote.mid >= max(prior_range_high, ema20)
    )
    close_quality = (
        span > 0
        and (last.close - last.low) / span >= D(".65")
        and (last.high - max(last.open, last.close)) / span <= D(".25")
    )
    price = quote.mid
    stop = opp.suggested_stop
    targets = opp.suggested_targets
    valid_numbers = all(
        x.is_finite() and x > 0 for x in (price, stop, opp.suggested_entry, *targets)
    )
    risk = price - stop
    friction = price * D(".002")
    payoff = (
        (targets[1] - price - friction) / (risk + friction)
        if valid_numbers and risk > 0 and len(targets) > 1
        else None
    )
    common = {
        "reachable_plan_trigger": opp.breakout_trigger is not None
        and opp.breakout_trigger.is_finite()
        and opp.breakout_trigger > 0
        and abs(opp.breakout_trigger - price) / price <= D(".03"),
        "five_current_selection_gates": len(opp.checklist) == 5
        and all(c[1] is True for c in opp.checklist),
        "no_btc_cascade": not btc_cascade,
        "uncrowded_funding": derivatives.funding_rate is not None
        and derivatives.funding_rate.is_finite()
        and derivatives.funding_rate < D(".00015"),
        "live_plan_geometry": valid_numbers
        and risk > 0
        and len(targets) > 1
        and price < targets[0]
        and all(a < b for a, b in zip(targets, targets[1:], strict=False)),
        "limited_live_extension": valid_numbers
        and abs(price - opp.suggested_entry)
        <= min(opp.suggested_entry * D(".02"), opp.atr14 * D(".5")),
        "remaining_net_t2_rr": payoff is not None and payoff >= D("1.5"),
    }
    # Spot confirmation is an optional, already-validated alternate path only for
    # coils. A futures-only symbol can qualify through closed-hour confirmation.
    verified_spot_coil = family == "coil_base" and spot_coil_verified
    if family == "coil_base":
        checks = {
            "closed_local_break_or_verified_spot": (breakout and close_quality)
            or verified_spot_coil,
            "volume_activation": va >= D("1.35") or verified_spot_coil,
            "buyer_positioning": oi1 >= 0 and oi4 >= 0 and taker >= D("1.08"),
        }
    elif family == "emerging_rs":
        checks = {
            "relative_strength": relative_strength_6h_pp is not None
            and relative_strength_6h_pp.is_finite()
            and relative_strength_6h_pp >= D("3"),
            "closed_local_break": breakout and close_quality,
            "volume_activation": va >= D("1.35"),
            "buyer_positioning": oi1 > 0 and oi4 >= 0 and taker >= D("1.08"),
        }
    elif family == "recovery_reclaim":
        checks = {
            "closed_pivot_reclaim": opp.breakout_trigger is not None
            and opp.breakout_trigger.is_finite()
            and last.close >= opp.breakout_trigger
            and close_quality,
            "volume_activation": va >= D("1.5"),
            "buyer_positioning": oi1 > D(".005") and oi4 >= D(".01") and taker >= D("1.12"),
        }
    elif family == "continuation":
        checks = {
            "phase_price_confirmation": (breakout and close_quality) or continuation_holding,
            "volume_activation": va >= D("1.35"),
            "buyer_positioning": oi1 > 0 and oi4 >= D(".005") and taker >= D("1.12"),
        }
    else:
        checks = {"supported_family": False}
    combined = {**common, **checks}
    passed = all(combined.values())
    result.update(
        available=True,
        checks=combined,
        lane="ON_RADAR" if passed else "WATCHLIST_COIL",
        reason="family_activation_confirmed" if passed else "family_activation_wait",
        features={
            "va6": str(va),
            "oi1": str(oi1),
            "oi4": str(oi4),
            "taker1": str(taker),
            "net_t2_r": str(payoff) if payoff is not None else None,
            "phase": "established_break_holding_support"
            if family == "continuation" and continuation_holding
            else "fresh_breakout",
            "prior_range_high": str(prior_range_high),
            "ema20_1h": str(ema20),
        },
        failed_checks=[k for k, v in combined.items() if not v],
    )
    return result
