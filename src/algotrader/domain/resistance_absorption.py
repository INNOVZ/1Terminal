from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

EPSILON = Decimal("1e-8")


@dataclass(frozen=True, slots=True)
class ResistanceAbsorptionSnapshot:
    """Inputs for evaluating the 5 institutional breakout confirmation pillars."""

    cvd_zscore_24h: float | Decimal
    taker_buy_ratio_4h: float | Decimal | None
    oi_delta_7d: float | Decimal | None
    oi_delta_4h: float | Decimal | None
    funding_bps: float | Decimal | None
    low_4h: Decimal
    low_4h_prev: Decimal
    low_4h_prev2: Decimal
    close: Decimal
    ema20_1h: Decimal
    atr14_1h: Decimal
    ret_24h: Decimal
    vpvr_bins: Sequence[Any]
    vah_30d: Decimal
    high_30d: Decimal
    poc_bin_volume: Decimal


def compute_resistance_absorption(
    snapshot: ResistanceAbsorptionSnapshot | None = None,
    *,
    cvd_zscore_24h: float | Decimal = 0.0,
    taker_buy_ratio_4h: float | Decimal | None = None,
    oi_delta_7d: float | Decimal | None = None,
    oi_delta_4h: float | Decimal | None = None,
    funding_bps: float | Decimal | None = None,
    low_4h: Decimal = Decimal("0"),
    low_4h_prev: Decimal = Decimal("0"),
    low_4h_prev2: Decimal = Decimal("0"),
    close: Decimal = Decimal("0"),
    ema20_1h: Decimal = Decimal("0"),
    atr14_1h: Decimal = Decimal("0"),
    ret_24h: Decimal = Decimal("0"),
    vpvr_bins: Sequence[Any] = (),
    vah_30d: Decimal = Decimal("0"),
    high_30d: Decimal = Decimal("0"),
    poc_bin_volume: Decimal = Decimal("0"),
) -> tuple[float, str, dict[str, bool]]:
    """Evaluates 5 institutional breakout confirmation pillars on a 0.0 to 100.0 scale.

    Returns:
        (resistance_absorption_score, breakout_readiness_status, confirmation_flags)
    """
    if snapshot is not None:
        cvd_zscore_24h = snapshot.cvd_zscore_24h
        taker_buy_ratio_4h = snapshot.taker_buy_ratio_4h
        oi_delta_7d = snapshot.oi_delta_7d
        oi_delta_4h = snapshot.oi_delta_4h
        funding_bps = snapshot.funding_bps
        low_4h = snapshot.low_4h
        low_4h_prev = snapshot.low_4h_prev
        low_4h_prev2 = snapshot.low_4h_prev2
        close = snapshot.close
        ema20_1h = snapshot.ema20_1h
        atr14_1h = snapshot.atr14_1h
        ret_24h = snapshot.ret_24h
        vpvr_bins = snapshot.vpvr_bins
        vah_30d = snapshot.vah_30d
        high_30d = snapshot.high_30d
        poc_bin_volume = snapshot.poc_bin_volume

    # 1. Pillar 1: CVD Order-Flow Absorption (25 Points Max)
    cvd_z = float(cvd_zscore_24h)
    # The public feature is buy/sell (neutral 1.00); these legacy thresholds
    # describe buyer share (neutral 0.50), so convert once at this boundary.
    taker_ratio = float(taker_buy_ratio_4h) if taker_buy_ratio_4h is not None else None
    taker_share = taker_ratio / (1.0 + taker_ratio) if taker_ratio is not None and taker_ratio >= 0 else None
    if cvd_z >= 0.50 and taker_share is not None and taker_share >= 0.53:
        pts_cvd = 25.0
    elif cvd_z >= 0.0 and taker_share is not None and taker_share >= 0.51:
        pts_cvd = 18.0
    elif cvd_z >= -0.20:
        pts_cvd = 8.0
    else:
        pts_cvd = 0.0

    # 2. Pillar 2: Open Interest Expansion Fuel (25 Points Max)
    oi_7d = float(oi_delta_7d) if oi_delta_7d is not None else None
    oi_4h = float(oi_delta_4h) if oi_delta_4h is not None else None
    if oi_7d is not None and oi_7d >= 0.05 and oi_4h is not None and oi_4h >= 0.015:
        pts_oi = 25.0
    elif (oi_7d is not None and oi_7d >= 0.03 and oi_4h is not None and oi_4h >= 0.0) or (oi_4h is not None and oi_4h >= 0.015):
        pts_oi = 18.0
    elif (oi_7d is not None and oi_7d >= 0.0) or (oi_4h is not None and oi_4h >= 0.005):
        pts_oi = 10.0
    elif oi_7d is not None and oi_7d >= -0.03 and oi_4h is not None and oi_4h >= 0.0:
        pts_oi = 5.0
    else:
        pts_oi = 0.0

    # 3. Pillar 3: Trapped Shorts / Funding Squeeze Fuel (20 Points Max)
    f_bps = float(funding_bps) if funding_bps is not None else None
    # If passed as decimal funding rate (e.g. -0.0007), convert to basis points (-7.0)
    if f_bps is not None and abs(f_bps) <= 0.005 and f_bps != 0.0:
        f_bps = f_bps * 10000.0

    if f_bps is None:
        pts_funding = 0.0
    elif f_bps <= -1.0:
        pts_funding = 20.0
    elif -1.0 < f_bps <= 1.01:
        pts_funding = 15.0
    elif 1.01 < f_bps <= 2.50:
        pts_funding = 6.0
    else:
        pts_funding = 0.0

    # 4. Pillar 4: Ceiling Approach Geometry — Ascending Shelf vs. V-Spike (15 Points Max)
    higher_lows_4h = (low_4h >= low_4h_prev) and (low_4h_prev >= low_4h_prev2 * Decimal("0.995"))
    tight_1h_coil = ((close - ema20_1h) / max(atr14_1h, EPSILON)) <= Decimal("1.25")
    not_v_spike = abs(ret_24h) <= Decimal("0.12")

    if higher_lows_4h and tight_1h_coil and not_v_spike:
        pts_geometry = 15.0
    elif tight_1h_coil and not_v_spike:
        pts_geometry = 10.0
    else:
        pts_geometry = 0.0

    # 5. Pillar 5: VPVR Overhead Liquidity Vacuum / LVN Check (15 Points Max)
    # Missing overhead bins or zero POC volume must NOT earn LVN vacuum points;
    # treat unmeasured overhead liquidity as UNKNOWN (0 points).
    v_30d = Decimal(str(vah_30d))
    h_30d = Decimal(str(high_30d))
    poc_vol = Decimal(str(poc_bin_volume))
    overhead_bins = [
        Decimal(str(getattr(b, "volume", b[1] if isinstance(b, tuple | list) else 0)))
        for b in vpvr_bins
        if v_30d < Decimal(str(getattr(b, "price", b[0] if isinstance(b, tuple | list) else 0))) <= h_30d
    ]
    vpvr_overhead_known = bool(overhead_bins) and poc_vol > Decimal("0")
    if vpvr_overhead_known:
        overhead_avg_bin_vol = sum(overhead_bins) / Decimal(len(overhead_bins))
        overhead_density_ratio = float(overhead_avg_bin_vol / max(poc_vol, EPSILON))
        if overhead_density_ratio <= 0.35:
            pts_vpvr = 15.0
        elif overhead_density_ratio <= 0.55:
            pts_vpvr = 9.0
        else:
            pts_vpvr = 0.0
    else:
        pts_vpvr = 0.0

    # Composite Score
    score = min(100.0, max(0.0, round(pts_cvd + pts_oi + pts_funding + pts_geometry + pts_vpvr, 1)))

    # Universal Invariant 4 Status Mapping:
    # 1. "BREAKOUT_CONFIRMED" (Green): score >= 60.0 and non-bleeding OI with healthy taker/cvd flow
    # 2. "HIGH_REJECTION_RISK" (Red): score < 45.0 or severe OI bleeding (<-0.08) or (cvd_z <= -1.0 and dist_to_vah <= 0.03)
    # 3. "RETEST_ONLY_WAIT_FOR_DIP" (Amber): All other valid candidates
    dist_to_vah = float((Decimal(str(vah_30d)) - Decimal(str(close))) / max(Decimal(str(close)), EPSILON))

    # ALFA v3.7 (P0-1): Calibrated for exact live Binance contract-quantity OI (`sumOpenInterest`),
    # where net contract expansion is price-neutral (+1.0% 4h contracts + taker >= 1.08, or
    # non-declining +0.1% 4h contracts with aggressive taker >= 1.17 / share >= 0.54).
    has_fresh_oi_inflection = (
        oi_4h is not None
        and taker_share is not None
        and (
            (oi_4h >= 0.010 and taker_share >= 0.52)
            or (oi_4h >= 0.001 and taker_share >= 0.54)
        )
    )
    is_severe_oi_drain = (
        oi_7d is not None
        and not has_fresh_oi_inflection
        and (oi_7d < -0.08 or (oi_7d < -0.03 and oi_4h is not None and oi_4h < -0.01))
    )
    is_tape_dump_at_vah = (cvd_z <= -1.0 and dist_to_vah <= 0.03)

    if is_severe_oi_drain or is_tape_dump_at_vah or score < 35.0:
        status = "HIGH_REJECTION_RISK"
        score = min(score, 34.0)
    elif score >= 55.0 and (
        (oi_7d is not None and oi_7d >= 0.0)
        or (oi_4h is not None and oi_4h >= 0.005)
        or (taker_share is not None and taker_share >= 0.515)
    ) and cvd_z > -0.25:
        status = "BREAKOUT_CONFIRMED"
    else:
        status = "RETEST_ONLY_WAIT_FOR_DIP"

    flags = {
        "pillar1_cvd_absorption": pts_cvd >= 18.0,
        "pillar2_oi_expansion": pts_oi >= 10.0,
        "pillar3_funding_squeeze": pts_funding >= 15.0,
        "pillar4_ascending_geometry": pts_geometry >= 10.0,
        "pillar5_lvn_vacuum": vpvr_overhead_known and pts_vpvr >= 9.0,
        "pillar5_vpvr_known": vpvr_overhead_known,
    }

    return score, status, flags


LIMITED_ROOM_THRESHOLD_PCT = Decimal("2.00")


@dataclass(frozen=True, slots=True)
class ResistanceContext:
    """Explicit local-trigger, overhead-shelf, VPVR-known, and 4-state resistance diagnostics."""

    trigger_distance_pct: Decimal | None
    next_overhead_resistance: Decimal | None
    room_to_next_resistance_pct: Decimal | None
    room_limited: bool
    overhead_vpvr_status: str
    resistance_state: str


def assess_overhead_vpvr_status(
    *,
    vpvr_bins: Sequence[Any],
    vah_30d: Decimal,
    high_30d: Decimal,
    poc_bin_volume: Decimal,
) -> str:
    """Return explicit overhead VPVR density status without treating missing bins as LVN vacuum."""
    v_30d = Decimal(str(vah_30d))
    h_30d = Decimal(str(high_30d))
    poc_vol = Decimal(str(poc_bin_volume))
    overhead_bins = [
        Decimal(str(getattr(b, "volume", b[1] if isinstance(b, tuple | list) else 0)))
        for b in vpvr_bins
        if v_30d < Decimal(str(getattr(b, "price", b[0] if isinstance(b, tuple | list) else 0))) <= h_30d
    ]
    if not overhead_bins or poc_vol <= Decimal("0"):
        return "UNKNOWN"
    overhead_avg = sum(overhead_bins) / Decimal(len(overhead_bins))
    ratio = float(overhead_avg / max(poc_vol, EPSILON))
    if ratio <= 0.35:
        return "LOW_VOLUME_VACUUM"
    if ratio <= 0.55:
        return "MODERATE_OVERHEAD"
    return "HEAVY_OVERHEAD"


def assess_long_resistance_context(
    *,
    close: Decimal,
    breakout_trigger: Decimal | None,
    closed_1h: Sequence[Any],
    overhead_shelves: Sequence[Decimal] = (),
    vah_30d: Decimal = Decimal("0"),
    high_30d: Decimal = Decimal("0"),
    vpvr_bins: Sequence[Any] = (),
    poc_bin_volume: Decimal = Decimal("0"),
) -> ResistanceContext:
    """Classify price behavior at resistance and measure trigger reachability vs next shelf."""
    vpvr_status = assess_overhead_vpvr_status(
        vpvr_bins=vpvr_bins,
        vah_30d=vah_30d,
        high_30d=high_30d,
        poc_bin_volume=poc_bin_volume,
    )
    if breakout_trigger is None or breakout_trigger <= Decimal("0") or close <= Decimal("0"):
        return ResistanceContext(
            trigger_distance_pct=None,
            next_overhead_resistance=None,
            room_to_next_resistance_pct=None,
            room_limited=False,
            overhead_vpvr_status=vpvr_status,
            resistance_state="APPROACHING_RESISTANCE",
        )

    trig_dist = ((breakout_trigger - close) / close * Decimal("100")).quantize(Decimal("0.01"))
    # Include every structural overhead shelf strictly above the local trigger;
    # do NOT skip nearby shelves inside 0.5% — a shelf immediately above trigger is limited room.
    shelf_candidates = sorted(
        {
            Decimal(str(lvl))
            for lvl in (*overhead_shelves, vah_30d, high_30d)
            if Decimal(str(lvl)) > breakout_trigger
        }
    )
    next_shelf = shelf_candidates[0] if shelf_candidates else None
    room_pct = (
        ((next_shelf - breakout_trigger) / breakout_trigger * Decimal("100")).quantize(Decimal("0.01"))
        if next_shelf is not None
        else None
    )
    room_limited = room_pct is not None and room_pct < LIMITED_ROOM_THRESHOLD_PCT

    # 4-state resistance transition classification from closed 1H bars
    state = "APPROACHING_RESISTANCE"
    if close > breakout_trigger * Decimal("1.02") or room_limited:
        state = "EXTENDED_OR_LIMITED_ROOM"
    elif closed_1h:
        last = closed_1h[-1]
        prev = closed_1h[-2] if len(closed_1h) >= 2 else None
        recent = closed_1h[-3:]
        if prev is not None and prev.close >= breakout_trigger and last.close >= breakout_trigger:
            state = "HOLDING_ABOVE_RESISTANCE"
        elif last.close >= breakout_trigger:
            state = "BREAK_OBSERVED"
        else:
            recent_peak = max((b.high for b in recent), default=last.high)
            rng = last.high - last.low
            cpos = (last.close - last.low) / rng if rng > Decimal("0") else Decimal("0.5")
            tested_zone = recent_peak >= breakout_trigger * Decimal("0.992")
            if tested_zone and (
                cpos < Decimal("0.35") or last.close <= recent_peak * Decimal("0.975")
            ):
                state = "REJECTED_AT_RESISTANCE"

    return ResistanceContext(
        trigger_distance_pct=trig_dist,
        next_overhead_resistance=next_shelf,
        room_to_next_resistance_pct=room_pct,
        room_limited=room_limited,
        overhead_vpvr_status=vpvr_status,
        resistance_state=state,
    )
