"""Bounded graduation of previously qualified coils using closed 15m evidence.

A newly issued plan uses the observed quote; an earlier trigger crossing is never a fill.
A tighter breakout stop MUST sit beyond a real structural invalidation shelf; if no real
shelf sits inside the allowed risk band, promotion is withheld rather than clamped.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import Literal

from algotrader.domain.auto_watchlist import AutoWatchEpisode, AutoWatchStatus
from algotrader.domain.crypto_screener_models import (
    CoilGraduationEvidence,
    CryptoOpportunity,
    SetupLabel,
)
from algotrader.domain.models import Candle, DerivativesSnapshot, Direction, Quote
from algotrader.domain.precision import floor_to_increment
from algotrader.domain.scoring import classify_opportunity_grade, compute_3tier_ev_r
from algotrader.domain.spot_lead import SpotLeadEvidence

D = Decimal
MIN_G2_QUOTE_VOLUME = D("500000")
MAX_G2_SPREAD_BPS = D("25")
MAX_HOLD_EXTENSION_RATIO = D("1.025")
MAX_ARMED_WATCH_EXTENSION_RATIO = D("1.060")
MIN_BREAKOUT_RISK_PCT = D("0.020")
MAX_BREAKOUT_RISK_PCT = D("0.065")
SHELF_STOP_BUFFER_PCT = D("0.005")
MIN_GRADUATION_NET_RR_T1 = D("1.00")
MIN_GRADUATION_NET_RR_T2 = D("1.50")
GRADUATION_FRICTION_RATIO = D("0.002")
MIN_G2_TRIGGER_TO_T1_ROOM_PCT = (
    MIN_GRADUATION_NET_RR_T1 * (MIN_BREAKOUT_RISK_PCT + GRADUATION_FRICTION_RATIO)
    + GRADUATION_FRICTION_RATIO
)  # Decimal("0.024") == 2.40%
MIN_G2_TRIGGER_TO_T2_ROOM_PCT = (
    MIN_GRADUATION_NET_RR_T2 * (MIN_BREAKOUT_RISK_PCT + GRADUATION_FRICTION_RATIO)
    + GRADUATION_FRICTION_RATIO
)  # Decimal("0.035") == 3.50%


def has_graduatable_trigger_room(
    trigger_price: Decimal | None,
    target_1: Decimal | None,
    target_2: Decimal | None = None,
    *,
    require_target_2: bool = True,
) -> bool:
    """Return True iff targets sit far enough above `trigger_price` to ever pass G2's net R:R floors at MIN_BREAKOUT_RISK_PCT."""
    if (
        trigger_price is None
        or target_1 is None
        or not trigger_price.is_finite()
        or not target_1.is_finite()
        or trigger_price <= 0
    ):
        return False
    if (target_1 - trigger_price) / trigger_price < MIN_G2_TRIGGER_TO_T1_ROOM_PCT:
        return False
    if require_target_2:
        if (
            target_2 is None
            or not target_2.is_finite()
            or (target_2 - trigger_price) / trigger_price < MIN_G2_TRIGGER_TO_T2_ROOM_PCT
        ):
            return False
    elif target_2 is not None and target_2.is_finite():
        if (target_2 - trigger_price) / trigger_price < MIN_G2_TRIGGER_TO_T2_ROOM_PCT:
            return False
    return True

COIL_FAMILIES = frozenset(
    (
        SetupLabel.COIL_SPRING_LONG,
        SetupLabel.VCP_COMPRESSION_LONG,
        SetupLabel.SHORT_SQUEEZE_ABSORPTION_LONG,
    )
)
EXTENDED_COIL_FAMILIES = COIL_FAMILIES | frozenset(
    (
        SetupLabel.RANGE_BOTTOM_ACCUMULATION_LONG,
        SetupLabel.OI_ACCUMULATION_LONG,
    )
)
RECOVERY_GRADUATION_FAMILIES = EXTENDED_COIL_FAMILIES | frozenset(
    (SetupLabel.RECOVERY_RECLAIM_LONG,)
)
GRADUATION_COMPATIBLE_BREAKOUT_LABELS = EXTENDED_COIL_FAMILIES | frozenset(
    (
        SetupLabel.BREAKOUT_LONG,
        SetupLabel.MOMENTUM_EMERGING_LONG,
    )
)
_EXTENDED_COIL_FAMILY_NAMES = frozenset(f.value for f in EXTENDED_COIL_FAMILIES)


def is_graduation_label_compatible(staged_label: str, current_label: SetupLabel) -> bool:
    """Return True iff `current_label` is a valid breakout continuation of `staged_label`.

    - `RECOVERY_RECLAIM_LONG` requires an exact match so its dedicated recovery_evidence
      and 5-gate recovery checks are never bypassed.
    - Standard staged coil families (`EXTENDED_COIL_FAMILIES`) may reclassify into another
      standard coil or breakout/emerging long archetype on the breakout candle while
      retaining full 5/5 current gates and frozen staging geometry.
    - Non-coil families (e.g. `MOMENTUM_EMERGING_LONG` in shadow) require exact match.
    """
    if staged_label == SetupLabel.RECOVERY_RECLAIM_LONG.value:
        return current_label is SetupLabel.RECOVERY_RECLAIM_LONG
    if staged_label in _EXTENDED_COIL_FAMILY_NAMES:
        return current_label in GRADUATION_COMPATIBLE_BREAKOUT_LABELS
    return current_label.value == staged_label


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


def resolve_breakout_shelf_stop(
    bars: Sequence[Candle],
    *,
    entry: Decimal,
    tick_size: Decimal,
    fallback_stop: Decimal,
    require_hold: bool = True,
    min_risk_pct: Decimal = MIN_BREAKOUT_RISK_PCT,
    max_risk_pct: Decimal = MAX_BREAKOUT_RISK_PCT,
) -> tuple[Decimal, Literal["15m_breakout_shelf", "frozen_breakout_stop"], Decimal] | None:
    """Resolve an honest invalidation stop strictly beyond a real structural shelf.

    Never clamps a stop up through a real invalidation shelf: if a real shelf sits
    wider than `max_risk_pct`, promotion is withheld (`None`).
    """
    if not entry.is_finite() or entry <= 0 or not tick_size.is_finite() or tick_size <= 0:
        return None
    closed = sorted((b for b in bars if b.closed), key=lambda b: b.opened_at)
    shelf_bars = closed[:-1] if require_hold else closed
    if len(shelf_bars) < 2:
        return None

    prev_bar, cross_bar = shelf_bars[-2:]
    immediate_shelf = min(prev_bar.low, cross_bar.low)
    if not immediate_shelf.is_finite() or immediate_shelf <= 0:
        return None

    def _buffered(low: Decimal) -> Decimal:
        buf = max(tick_size, low * SHELF_STOP_BUFFER_PCT)
        stop_px = floor_to_increment(low - buf, tick_size)
        if stop_px >= low:
            stop_px = floor_to_increment(low - tick_size, tick_size)
        return stop_px

    def _in_band(stop_px: Decimal) -> bool:
        if not stop_px.is_finite() or stop_px <= 0 or stop_px >= entry:
            return False
        risk_pct = (entry - stop_px) / entry
        return min_risk_pct <= risk_pct <= max_risk_pct

    # 1. Immediate 15m cross-sequence shelf (prev_bar / cross_bar low minus buffer)
    imm_stop = _buffered(immediate_shelf)
    if imm_stop < entry:
        imm_risk_pct = (entry - imm_stop) / entry
        if imm_risk_pct > max_risk_pct:
            # Real shelf exceeds allowed risk budget -> withhold rather than clamp through shelf.
            return None
        if imm_risk_pct >= min_risk_pct:
            return imm_stop, "15m_breakout_shelf", immediate_shelf

    # 2. If immediate shelf is ultra-tight (< min_risk_pct), inspect deeper 6-bar 15m swing shelf
    lookback_6 = shelf_bars[-5:]
    if lookback_6:
        shelf_6 = min(b.low for b in lookback_6)
        if shelf_6.is_finite() and shelf_6 > 0:
            stop_6 = _buffered(shelf_6)
            if _in_band(stop_6):
                return stop_6, "15m_breakout_shelf", shelf_6

    # 3. Fallback to frozen plan stop ONLY if it honestly sits inside [min_risk_pct, max_risk_pct]
    #    Checked before deeper 12/16-bar lookbacks so an already-valid frozen stop is never widened.
    if _in_band(fallback_stop):
        return fallback_stop, "frozen_breakout_stop", fallback_stop

    # 4. Strictly additive fallback when immediate, 6-bar, and frozen stops all miss [min_risk_pct, max_risk_pct]:
    #    inspect 12- and 16-bar 15m swing shelves (3h / 4h) without clamping wide shelves.
    for lookback in (12, 16):
        lookback_bars = shelf_bars[-(lookback - 1):]
        if not lookback_bars:
            continue
        deeper_shelf = min(b.low for b in lookback_bars)
        if deeper_shelf.is_finite() and deeper_shelf > 0:
            deeper_stop = _buffered(deeper_shelf)
            if _in_band(deeper_stop):
                return deeper_stop, "15m_breakout_shelf", deeper_shelf

    return None


def has_verified_coil_graduation(opportunity: CryptoOpportunity) -> bool:
    """Return True iff `opportunity` carries structurally valid, typed 15m graduation proof."""
    ev = opportunity.coil_graduation_evidence
    if ev is None or not isinstance(ev, CoilGraduationEvidence) or ev.verified is not True:
        return False
    if opportunity.direction is not Direction.LONG or opportunity.publication_lane != "ON_RADAR":
        return False
    if (
        not ev.net_rr_t2.is_finite()
        or ev.net_rr_t2 < MIN_GRADUATION_NET_RR_T2
        or not ev.gross_rr_t2.is_finite()
        or ev.gross_rr_t2 <= 0
    ):
        return False
    if (
        len(opportunity.suggested_targets) < 2
        or opportunity.suggested_entry != ev.entry_price
        or opportunity.suggested_stop != ev.breakout_stop
        or opportunity.suggested_targets[0] != ev.target_1
        or opportunity.suggested_targets[1] != ev.target_2
    ):
        return False
    if not (ev.breakout_stop < ev.entry_price < ev.target_1 < ev.target_2):
        return False
    friction = ev.entry_price * GRADUATION_FRICTION_RATIO
    recomputed_net_t1 = (ev.target_1 - ev.entry_price - friction) / (
        ev.entry_price - ev.breakout_stop + friction
    )
    recomputed_net = (ev.target_2 - ev.entry_price - friction) / (
        ev.entry_price - ev.breakout_stop + friction
    )
    return recomputed_net_t1 >= MIN_GRADUATION_NET_RR_T1 and recomputed_net >= MIN_GRADUATION_NET_RR_T2


def graduate_coil(
    opp: CryptoOpportunity,
    quote: Quote,
    bars: Sequence[Candle],
    evidence: SpotLeadEvidence,
    *,
    frozen_trigger: Decimal,
    now: datetime,
    staging_episode_id: str | None = None,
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
    friction = entry * GRADUATION_FRICTION_RATIO
    net_rr_t1 = ((targets[0] - entry - friction) / (entry - stop + friction)).quantize(D(".01"))
    net_rr_t2 = ((targets[1] - entry - friction) / (entry - stop + friction)).quantize(D(".01"))
    if net_rr_t1 < MIN_GRADUATION_NET_RR_T1 or net_rr_t2 < MIN_GRADUATION_NET_RR_T2:
        return None
    risk = entry - stop
    gross_rr_t2 = ((targets[1] - entry) / risk).quantize(D(".01"))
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
    closed_bars = sorted((b for b in bars if b.closed), key=lambda b: b.opened_at)
    grad_evidence = CoilGraduationEvidence(
        verified=True,
        mode="spot_cross",
        require_hold=False,
        frozen_trigger=frozen_trigger,
        entry_price=entry,
        breakout_stop=stop,
        stop_anchor="frozen_breakout_stop",
        shelf_low=stop,
        target_1=targets[0],
        target_2=targets[1],
        net_rr_t2=net_rr_t2,
        gross_rr_t2=gross_rr_t2,
        spot_aligned=True,
        confirmed_at=closed_bars[-1].closed_at,
        staging_episode_id=staging_episode_id,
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
        risk_reward_ratio=gross_rr_t2,
        expected_value_r=ev,
        grade=grade.value,
        kinetic_reason="confirmed_15m_coil_cross_with_aligned_spot_flow",
        coil_graduation_evidence=grad_evidence,
    )


def confirmed_coil_cross_and_hold(
    bars: Sequence[Candle],
    trigger: Decimal,
    *,
    now: datetime,
    max_extension_ratio: Decimal = MAX_HOLD_EXTENSION_RATIO,
) -> bool:
    """Verify a qualifying 15m cross of `trigger` followed by a second closed bar holding above it."""
    if now.tzinfo is None or not trigger.is_finite() or trigger <= 0:
        return False
    if any(b.closed and (b.closed_at.tzinfo is None or b.closed_at > now) for b in bars):
        return False
    closed = sorted((b for b in bars if b.closed), key=lambda b: b.opened_at)[-3:]
    if len(closed) != 3 or not 0 <= (now - closed[-1].closed_at).total_seconds() <= 1200:
        return False
    prev, cross_bar, hold_bar = closed
    if (
        abs((cross_bar.opened_at - prev.opened_at).total_seconds() - 900) > 0.01
        or abs((hold_bar.opened_at - cross_bar.opened_at).total_seconds() - 900) > 0.01
    ):
        return False
    if not confirmed_coil_cross((prev, cross_bar), trigger, now=cross_bar.closed_at):
        return False
    if not all(
        v.is_finite() and v > 0
        for v in (hold_bar.open, hold_bar.high, hold_bar.low, hold_bar.close)
    ):
        return False
    if not hold_bar.low <= min(hold_bar.open, hold_bar.close) <= max(hold_bar.open, hold_bar.close) <= hold_bar.high:
        return False
    return bool(trigger <= hold_bar.close <= trigger * max_extension_ratio)


def graduate_coil_futures(
    opp: CryptoOpportunity,
    quote: Quote,
    bars: Sequence[Candle],
    *,
    frozen_trigger: Decimal,
    now: datetime,
    evidence: SpotLeadEvidence | None = None,
    require_hold: bool = True,
    use_ask: bool = False,
    use_breakout_shelf_stop: bool = False,
    include_recovery_family: bool = False,
    staging_episode_id: str | None = None,
    allowed_families_override: frozenset[SetupLabel] | None = None,
) -> CryptoOpportunity | None:
    """Futures-native bounded 15m coil graduation with optional Spot corroboration."""
    allowed_families = (
        allowed_families_override
        if allowed_families_override is not None
        else (RECOVERY_GRADUATION_FAMILIES if include_recovery_family else EXTENDED_COIL_FAMILIES)
    )
    if (
        opp.direction is not Direction.LONG
        or opp.setup_label not in allowed_families
        or len(opp.checklist) != 5
        or not all(c[1] is True for c in opp.checklist)
        or not bars
        or not quote.is_valid_book
        or not quote.is_fresh_at(now, max_age_seconds=60, max_future_seconds=5)
        or opp.breakout_trigger is None
        or abs(opp.breakout_trigger - frozen_trigger) > opp.instrument.price_tick
    ):
        return None
    cross_ok = (
        confirmed_coil_cross_and_hold(bars, frozen_trigger, now=now)
        if require_hold
        else confirmed_coil_cross(bars, frozen_trigger, now=now)
    )
    if not cross_ok:
        return None
    spot_aligned = bool(
        evidence is not None
        and evidence.supportive
        and evidence.window_end is not None
        and 0 <= (now - evidence.window_end).total_seconds() <= 1200
        and evidence.observed_at <= now
        and (now - evidence.observed_at).total_seconds() <= 300
    )
    entry = quote.ask if use_ask else quote.mid
    fallback_stop = opp.breakout_stop or opp.suggested_stop
    stop_anchor: Literal["15m_breakout_shelf", "frozen_breakout_stop"] = "frozen_breakout_stop"
    shelf_low = fallback_stop
    if use_breakout_shelf_stop:
        resolved = resolve_breakout_shelf_stop(
            bars,
            entry=entry,
            tick_size=opp.instrument.price_tick,
            fallback_stop=fallback_stop,
            require_hold=require_hold,
        )
        if resolved is None:
            return None
        stop, stop_anchor, shelf_low = resolved
    else:
        stop = fallback_stop

    targets = opp.suggested_targets
    if (
        not frozen_trigger <= entry <= frozen_trigger * MAX_HOLD_EXTENSION_RATIO
        or len(targets) < 2
        or not stop < entry < targets[0]
        or not all(a < b for a, b in zip(targets, targets[1:], strict=False))
    ):
        return None
    friction = entry * GRADUATION_FRICTION_RATIO
    net_rr_t1 = ((targets[0] - entry - friction) / (entry - stop + friction)).quantize(D(".01"))
    net_rr_t2 = ((targets[1] - entry - friction) / (entry - stop + friction)).quantize(D(".01"))
    if net_rr_t1 < MIN_GRADUATION_NET_RR_T1 or net_rr_t2 < MIN_GRADUATION_NET_RR_T2:
        return None
    risk = entry - stop
    gross_rr_t2 = ((targets[1] - entry) / risk).quantize(D(".01"))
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
    reason = (
        "confirmed_15m_hold_with_spot"
        if require_hold and spot_aligned
        else "confirmed_15m_hold_futures"
        if require_hold
        else "confirmed_15m_cross_futures"
    )
    closed_bars = sorted((b for b in bars if b.closed), key=lambda b: b.opened_at)
    grad_evidence = CoilGraduationEvidence(
        verified=True,
        mode="futures_hold",
        require_hold=require_hold,
        frozen_trigger=frozen_trigger,
        entry_price=entry,
        breakout_stop=stop,
        stop_anchor=stop_anchor,
        shelf_low=shelf_low,
        target_1=targets[0],
        target_2=targets[1],
        net_rr_t2=net_rr_t2,
        gross_rr_t2=gross_rr_t2,
        spot_aligned=spot_aligned,
        confirmed_at=closed_bars[-1].closed_at,
        staging_episode_id=staging_episode_id,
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
        resistance_state="HOLDING_ABOVE_RESISTANCE" if require_hold else "BREAK_OBSERVED",
        risk_reward_ratio=gross_rr_t2,
        expected_value_r=ev,
        grade=grade.value,
        kinetic_reason=reason,
        coil_graduation_evidence=grad_evidence,
    )


def graduate_staged_episode_futures(
    episode: AutoWatchEpisode,
    current: CryptoOpportunity,
    quote: Quote,
    bars: Sequence[Candle],
    derivatives: DerivativesSnapshot | None,
    *,
    now: datetime,
    evidence: SpotLeadEvidence | None = None,
    top_gainer_symbols: frozenset[str] = frozenset(),
    use_breakout_shelf_stop: bool = True,
    require_hold: bool = True,
    use_ask: bool = False,
    include_recovery_family: bool = False,
    allowed_families_override: frozenset[SetupLabel] | None = None,
) -> CryptoOpportunity | None:
    """Fresh, fail-closed breakout qualification of a frozen WATCHLIST episode.

    Preserves `episode` and its original bracket completely untouched for audit.
    Rejects expired episodes, breached stops, T1 already touched prior to or at
    confirmation, stale/degraded derivatives, crowded funding, acute OI flushes,
    or breakout shelves outside the honest risk band.
    """
    if (
        now.tzinfo is None
        or current.evaluated_at.tzinfo is None
        or not 0 <= (now - current.evaluated_at).total_seconds() <= 60
        or current.instrument.id != quote.instrument_id
        or current.instrument.id.symbol != episode.symbol
        or current.direction is not Direction.LONG
        or not is_graduation_label_compatible(episode.setup_label, current.setup_label)
        or current.publication_lane != "WATCHLIST_COIL"
        or len(current.checklist) != 5
        or not all(item[1] is True for item in current.checklist)
        or episode.status is not AutoWatchStatus.WATCHLIST
        or episode.graduation_count >= 1
        or episode.direction != "long"
        or episode.expires_at <= now
        or len(episode.checklist) != 5
        or not all(
            item.get("passed") is True and item.get("status") == "passed"
            for item in episode.checklist
        )
    ):
        return None
    if episode.symbol in top_gainer_symbols:
        return None
    allowed_families = (
        allowed_families_override
        if allowed_families_override is not None
        else (RECOVERY_GRADUATION_FAMILIES if include_recovery_family else EXTENDED_COIL_FAMILIES)
    )
    try:
        staged_setup_label = SetupLabel(episode.setup_label)
    except ValueError:
        return None
    if staged_setup_label not in allowed_families:
        return None

    trig = episode.trigger_price
    orig_stop = episode.stop_price
    t1 = episode.target_1
    t2 = episode.target_2
    t3 = episode.target_3
    if (
        trig is None
        or orig_stop is None
        or t1 is None
        or t2 is None
        or not all(v.is_finite() and v > 0 for v in (trig, orig_stop, t1, t2))
        or not (orig_stop < trig < t1 < t2)
    ):
        return None

    # Require fresh valid quote and fresh non-degraded derivatives
    if (
        not quote.is_valid_book
        or not quote.is_fresh_at(now, max_age_seconds=60, max_future_seconds=5)
        or quote.quote_volume_24h < MIN_G2_QUOTE_VOLUME
        or quote.spread_bps > MAX_G2_SPREAD_BPS
        or quote.last <= orig_stop
        or quote.mid >= t1
    ):
        return None
    if (
        derivatives is None
        or derivatives.degraded_telemetry
        or derivatives.observed_at.tzinfo is None
        or not -5.0 <= (now - derivatives.observed_at).total_seconds() <= 300.0
    ):
        return None
    # Require component-level freshness when component timestamps are reported (reject stale components)
    comp_ts = derivatives.component_observed_at
    if comp_ts:
        for req_key in ("premium", "open_interest"):
            if req_key not in comp_ts:
                return None
        for ts in comp_ts.values():
            if ts is None or ts.tzinfo is None or not -5.0 <= (now - ts).total_seconds() <= 300.0:
                return None
    # Fail closed on missing/unknown 1h OI or funding rate (never treat None as safe!)
    if (
        derivatives.open_interest_change_1h is None
        or not derivatives.open_interest_change_1h.is_finite()
        or derivatives.open_interest_change_1h < D("-0.025")
    ):
        return None
    if (
        derivatives.funding_rate is None
        or not derivatives.funding_rate.is_finite()
        or derivatives.funding_rate > D("0.00025")
    ):
        return None
    if (
        derivatives.bid_depth_notional is None
        or not derivatives.bid_depth_notional.is_finite()
        or derivatives.bid_depth_notional < D("10000")
    ) or (
        derivatives.ask_depth_notional is None
        or not derivatives.ask_depth_notional.is_finite()
        or derivatives.ask_depth_notional < D("10000")
    ):
        return None

    # Require strict contiguous 15m bar coverage from episode.published_at through confirmation!
    # Reject missing barrier history AND reject any cross-and-hold completed before staging.
    closed_all = sorted((b for b in bars if b.closed and b.closed_at <= now), key=lambda b: b.opened_at)
    if len(closed_all) < (3 if require_hold else 2):
        return None
    cross_bar = closed_all[-2 if require_hold else -1]
    confirmation_bar = closed_all[-1]
    if cross_bar.opened_at < episode.published_at:
        return None

    post_pub_bars = [b for b in closed_all if b.closed_at > episode.published_at]
    if not post_pub_bars:
        return None
    # Coverage must reach back to episode.published_at without gaps (first post-pub bar opens <= published_at + 15m)
    if (post_pub_bars[0].opened_at - episode.published_at).total_seconds() > 900.0:
        return None
    if any(
        abs((b.opened_at - a.opened_at).total_seconds() - 900.0) > 1.0
        for a, b in zip(post_pub_bars, post_pub_bars[1:], strict=False)
    ):
        return None
    if post_pub_bars[-1].closed_at != confirmation_bar.closed_at:
        return None

    # Audit every contiguous closed 15m bar after publication: stop must NOT have breached
    # and T1 must NOT have been touched prior to or during confirmation!
    if any(b.low <= orig_stop or b.high >= t1 for b in post_pub_bars):
        return None

    confirm = confirmed_coil_cross_and_hold if require_hold else confirmed_coil_cross
    if not confirm(closed_all, trig, now=now):
        return None

    targets: tuple[Decimal, ...] = (t1, t2, t3) if (t3 is not None and t3 > t2) else (t1, t2)
    # Freeze the staged geometry and staged family while carrying current 5/5 gates and score into publication.
    base_opp = replace(
        current,
        setup_label=staged_setup_label,
        suggested_entry=episode.entry_price,
        pullback_entry=episode.entry_price,
        breakout_trigger=trig,
        suggested_stop=orig_stop,
        retest_stop=orig_stop,
        breakout_stop=orig_stop,
        suggested_targets=targets,
        risk_reward_target_index=2,
    )
    return graduate_coil_futures(
        base_opp,
        quote,
        bars,
        frozen_trigger=trig,
        now=now,
        evidence=evidence,
        require_hold=require_hold,
        use_ask=use_ask,
        use_breakout_shelf_stop=use_breakout_shelf_stop,
        include_recovery_family=include_recovery_family,
        staging_episode_id=episode.episode_id,
        allowed_families_override=allowed_families_override,
    )
