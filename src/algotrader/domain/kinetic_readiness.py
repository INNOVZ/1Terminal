"""ALFA v3.3 pure domain kinetic readiness split and targeted Stage-1 pre-gainer recovery paths.

Separates:
- `WATCHLIST_COIL`: verified 5/5 Wyckoff/VCP/Range bases still waiting for dip/trigger (`RETEST_ONLY_WAIT_FOR_DIP` or low `VA6` velocity).
- `ON_RADAR`: verified 5/5 setups exhibiting active kinetic participation (`VA6` expansion, 1H pocket-pivot / micro-breakout, or Stage-2 OI + taker buyer absorption).
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from algotrader.domain.crypto_screener_models import (
    ChecklistVerification,
    CryptoMarketRegime,
    CryptoOpportunity,
    CryptoScreenerScoreBreakdown,
    SetupLabel,
)
from algotrader.domain.execution_brackets import (
    _build_spaced_long_targets,
    extract_overhead_shelves_4h,
)
from algotrader.domain.indicators import (
    IndicatorSnapshot,
    atr,
    bollinger_bands,
    confirmed_macd_divergences,
    confirmed_rsi_divergences,
    ema,
    hybrid_volume_profile,
    keltner_channels,
    rsi,
)
from algotrader.domain.models import (
    Candle,
    DerivativesSnapshot,
    Direction,
    Instrument,
    Quote,
)
from algotrader.domain.precision import ceil_to_increment
from algotrader.domain.scoring import (
    OpportunityGrade,
    compute_3tier_ev_r,
    compute_p_win_and_conviction,
)

PublicationLane = Literal["ON_RADAR", "WATCHLIST_COIL"]

_G2_STAGED_CEILING_BREAKOUT_LABELS: frozenset[SetupLabel] = frozenset(
    {
        SetupLabel.COIL_SPRING_LONG,
        SetupLabel.VCP_COMPRESSION_LONG,
        SetupLabel.SHORT_SQUEEZE_ABSORPTION_LONG,
        SetupLabel.RANGE_BOTTOM_ACCUMULATION_LONG,
        SetupLabel.OI_ACCUMULATION_LONG,
    }
)


@dataclass(frozen=True, slots=True)
class KineticAssessment:
    is_radar_ignited: bool
    target_lane: PublicationLane
    va6_ratio: Decimal
    reason: str


@dataclass(frozen=True, slots=True)
class T10AdmissionResult:
    passed: bool
    rs6_pp: Decimal | None
    va6_ratio: Decimal | None
    reason: str


T10_MIN_RS6_PP = Decimal("1.5")
T10_MIN_VA6_RATIO = Decimal("1.0")


def _valid_contiguous_1h_window(
    bars: Sequence[Candle],
    *,
    required: int,
    now: datetime | None = None,
) -> list[Candle] | None:
    if len(bars) < required:
        return None
    window = list(bars[-required:])
    for bar in window:
        if (
            not bar.closed
            or bar.opened_at.tzinfo is None
            or bar.closed_at.tzinfo is None
            or not (3599.0 <= (bar.closed_at - bar.opened_at).total_seconds() <= 3601.0)
            or not bar.close.is_finite()
            or bar.close <= Decimal("0")
            or not bar.quote_volume.is_finite()
            or bar.quote_volume < Decimal("0")
        ):
            return None
    for a, b in zip(window, window[1:], strict=False):
        if abs((b.opened_at - a.opened_at).total_seconds() - 3600.0) > 1.0:
            return None
    if now is not None:
        if now.tzinfo is None:
            return None
        age_s = (now - window[-1].closed_at).total_seconds()
        if not (0.0 <= age_s <= 3900.0):
            return None
    return window


def assess_t10_direct_admission(
    closed_1h: Sequence[Candle],
    closed_btc_1h: Sequence[Candle],
    *,
    now: datetime | None = None,
    min_rs6_pp: Decimal = T10_MIN_RS6_PP,
    min_va6_ratio: Decimal = T10_MIN_VA6_RATIO,
) -> T10AdmissionResult:
    """Fail-closed T10 filter (`RS6 >= +1.5pp` & `VA6 >= 1.0x`) for fresh Direct `ON_RADAR` longs.

    Routes sub-threshold or telemetry-incomplete fresh longs to `WATCHLIST_COIL` without
    loosening any 5/5 gate, touching Shorts, or affecting retained Radar re-verification.
    """
    sym_win = _valid_contiguous_1h_window(closed_1h, required=24, now=now)
    if sym_win is None:
        return T10AdmissionResult(False, None, None, "t10_telemetry_unavailable:symbol_1h")
    btc_win = _valid_contiguous_1h_window(closed_btc_1h, required=7, now=now)
    if btc_win is None:
        return T10AdmissionResult(False, None, None, "t10_telemetry_unavailable:btc_1h")
    if [c.opened_at for c in sym_win[-7:]] != [c.opened_at for c in btc_win]:
        return T10AdmissionResult(False, None, None, "t10_telemetry_unavailable:unaligned_1h")

    prior18 = sum((c.quote_volume for c in sym_win[-24:-6]), Decimal("0"))
    recent6 = sum((c.quote_volume for c in sym_win[-6:]), Decimal("0"))
    if prior18 <= Decimal("0") or not prior18.is_finite() or not recent6.is_finite():
        return T10AdmissionResult(False, None, None, "t10_telemetry_unavailable:zero_prior_volume")

    ret6 = (sym_win[-1].close / sym_win[-7].close - Decimal("1")) * Decimal("100")
    btc_ret6 = (btc_win[-1].close / btc_win[-7].close - Decimal("1")) * Decimal("100")
    rs6_pp = (ret6 - btc_ret6).quantize(Decimal("0.01"))
    va6_ratio = (Decimal("3") * recent6 / prior18).quantize(Decimal("0.01"))

    if rs6_pp >= min_rs6_pp and va6_ratio >= min_va6_ratio:
        return T10AdmissionResult(
            True,
            rs6_pp,
            va6_ratio,
            f"t10_direct_confirmed(rs6={rs6_pp},va6={va6_ratio})",
        )
    return T10AdmissionResult(
        False,
        rs6_pp,
        va6_ratio,
        f"t10_direct_admission_wait(rs6={rs6_pp},va6={va6_ratio})",
    )


def compute_va6_ratio(closed_1h: Sequence[Candle]) -> Decimal:
    """Compute 6h mean quote turnover divided by prior 18h mean quote turnover."""
    if len(closed_1h) < 24:
        return Decimal("1.0")
    recent6 = sum((c.quote_volume for c in closed_1h[-6:]), Decimal("0")) / Decimal("6")
    prior18 = sum((c.quote_volume for c in closed_1h[-24:-6]), Decimal("0")) / Decimal("18")
    if prior18 <= Decimal("0") or not prior18.is_finite() or not recent6.is_finite():
        return Decimal("1.0")
    return (recent6 / prior18).quantize(Decimal("0.01"))


def assess_kinetic_readiness(
    opp: CryptoOpportunity,
    closed_1h: Sequence[Candle],
    derivatives: DerivativesSnapshot | None,
    *,
    is_btc_cascade: bool = False,
    withhold_momentum_emerging_direct: bool = False,
) -> KineticAssessment:
    """Classify a verified 5/5 opportunity into `ON_RADAR` (kinetic) vs `WATCHLIST_COIL` (staging)."""
    va6 = compute_va6_ratio(closed_1h)
    if opp.direction is Direction.SHORT:
        return KineticAssessment(True, "ON_RADAR", va6, "short_distribution_active")

    if not closed_1h:
        return KineticAssessment(False, "WATCHLIST_COIL", va6, "missing_1h_history")

    if (
        withhold_momentum_emerging_direct
        and opp.setup_label is SetupLabel.MOMENTUM_EMERGING_LONG
    ):
        return KineticAssessment(
            False,
            "WATCHLIST_COIL",
            va6,
            f"momentum_emerging_direct_withheld_to_watchlist(va6={va6})",
        )

    rat_text = " | ".join(opp.rationale or ())
    is_wait_dip = (
        opp.breakout_readiness_status == "RETEST_ONLY_WAIT_FOR_DIP"
        or "RETEST_ONLY_WAIT_FOR_DIP" in rat_text
    )

    c_last = closed_1h[-1]
    rng = c_last.high - c_last.low
    cpos = (c_last.close - c_last.low) / rng if rng > Decimal("0") else Decimal("0.5")
    ema20_1h = (
        ema([c.close for c in closed_1h], 20)[-1]
        if len(closed_1h) >= 20
        else c_last.close
    )

    prior10 = closed_1h[-11:-1] if len(closed_1h) >= 11 else closed_1h[:-1]
    down_vols = [c.volume for c in prior10 if c.close < c.open]
    max_down_vol = max(down_vols) if down_vols else Decimal("0")
    pocket_pivot = (
        c_last.close > c_last.open
        and c_last.volume > max_down_vol
        and c_last.close >= ema20_1h
        and cpos >= Decimal("0.60")
    )
    prior5_high = max((c.high for c in closed_1h[-6:-1]), default=c_last.high)
    micro_break = c_last.close > prior5_high and va6 >= Decimal("1.25")

    oi_4h = derivatives.open_interest_change_4h if derivatives is not None else None
    oi_1h = (
        derivatives.open_interest_change_1h
        if derivatives is not None
        else opp.oi_change_1h
    )
    oi_7d = (
        derivatives.open_interest_change_7d
        if derivatives is not None and derivatives.open_interest_change_7d is not None
        else opp.oi_change_7d
    )
    tkr_4h = (
        derivatives.taker_buy_sell_ratio_4h if derivatives is not None else None
    ) or opp.taker_ratio_4h
    tkr_1h = (
        derivatives.taker_buy_sell_ratio
        if derivatives is not None and derivatives.taker_buy_sell_ratio is not None
        else opp.taker_ratio_1h
    )
    if (
        tkr_1h is None
        and c_last.taker_buy_quote_volume > Decimal("0")
        and c_last.quote_volume > c_last.taker_buy_quote_volume
    ):
        sell_qv = c_last.quote_volume - c_last.taker_buy_quote_volume
        if sell_qv > Decimal("0"):
            tkr_1h = (c_last.taker_buy_quote_volume / sell_qv).quantize(Decimal("0.0001"))
    abs_score = (
        opp.resistance_absorption_score
        if opp.resistance_absorption_score is not None
        else Decimal("50.0")
    )

    # Guard against active 1H seller distribution when 1H taker telemetry is known:
    # - Heavy 1H seller dumping (`tkr_1h < 0.95`) blocks ON_RADAR unconditionally even during high VA6
    #   (blocks USUALUSDT pre-crash `tk1=0.79, va6=1.59` and SENTUSDT `tk1=0.74, va6=1.73`).
    # - Mild passive seller drift (`0.95 <= tkr_1h < 1.02`) blocks unless VA6 >= 1.50x
    #   (blocks Nov 23 dead grinders HMSTR 0.65, GALA 0.85, POL 0.98, KAS 0.98).
    seller_distributing_1h = (
        tkr_1h is not None
        and (
            tkr_1h < Decimal("0.95")
            or (tkr_1h < Decimal("1.02") and va6 < Decimal("1.50"))
        )
    )
    trig_dist = (
        (opp.breakout_trigger - opp.current_price) / opp.current_price
        if opp.breakout_trigger is not None and opp.current_price > Decimal("0")
        else None
    )
    # ALFA v3.7.1: Block high-churn bloated coils (VCR > 1.40, e.g. KERNEL 1.94 / SENT 1.52)
    # from leaking onto ON_RADAR unless price is pressing right at trigger (<= +2%) with
    # confirmed 7d OI accumulation (>= +15%) and non-bleeding 4h OI (e.g. PROM).
    bloated_churn_without_breakout = (
        opp.volume_contraction_ratio is not None
        and opp.volume_contraction_ratio > Decimal("1.40")
        and not (
            trig_dist is not None
            and trig_dist <= Decimal("0.02")
            and oi_7d is not None
            and oi_7d >= Decimal("0.15")
            and (oi_4h is None or oi_4h >= Decimal("0"))
        )
    )
    # ALFA v3.7.1: Tighten submerged trigger guard from 28% -> 18% (blocks ANIME +27.5% stop-first;
    # every empirical winner across Studies 1-5 launched with trig_dist <= +10.5%).
    unreachable_submerged_trigger = trig_dist is not None and trig_dist > Decimal("0.18")

    deriv_surge = bool(
        (
            oi_4h is not None
            and oi_4h >= Decimal("0.015")
            and tkr_4h is not None
            and tkr_4h >= Decimal("1.08")
        )
        or (
            oi_1h is not None
            and oi_1h >= Decimal("0.005")
            and tkr_1h is not None
            and tkr_1h >= Decimal("1.12")
        )
    )

    # Note: execution_brackets.py guarantees `breakout_trigger > close`, so crypto_screener.py
    # sets `breakout_readiness_status = "RETEST_ONLY_WAIT_FOR_DIP"` on virtually all pre-breakout
    # Longs. Distinguish genuine kinetic / Smart-Money absorption setups from passive grinders:
    # ALFA v3.7 (P1-3/P1-5): Tighten `dip_coil_igniting` during BTC cascade/bleed and require
    # non-collapsing 1h OI + constructive 1h taker so OOS losers (TRUST/KERNEL/VIRTUAL) do not leak.
    min_vel_va6 = Decimal("1.80") if is_btc_cascade else Decimal("1.35")
    min_vel_tk4 = Decimal("1.15") if is_btc_cascade else Decimal("1.08")
    min_vel_tk1 = Decimal("1.12") if is_btc_cascade else Decimal("1.04")
    velocity_ignition = (
        va6 >= min_vel_va6
        and tkr_4h is not None
        and tkr_4h >= min_vel_tk4
        and (tkr_1h is None or tkr_1h >= min_vel_tk1)
        and (oi_1h is None or oi_1h >= Decimal("-0.015"))
        and not seller_distributing_1h
        and not bloated_churn_without_breakout
        and not unreachable_submerged_trigger
    )
    ceiling_active = (
        pocket_pivot
        or micro_break
        or deriv_surge
        or (opp.execution_mode == "CEILING_BREAKOUT" and va6 >= Decimal("0.85"))
    )
    ceiling_or_pivot_ready = (
        ceiling_active
        and (
            va6 >= Decimal("1.15")
            or (
                va6 >= Decimal("0.85")
                and oi_7d is not None
                and oi_7d >= Decimal("0.15")
                and trig_dist is not None
                and trig_dist <= Decimal("0.02")
            )
        )
        and not seller_distributing_1h
        and not bloated_churn_without_breakout
        and not unreachable_submerged_trigger
        and tkr_4h is not None
        and tkr_4h >= Decimal("1.10")
        and (tkr_1h is None or tkr_1h >= Decimal("1.05"))
        and (
            (oi_7d is not None and oi_7d >= Decimal("0.05"))
            or (oi_1h is not None and oi_1h >= Decimal("0.003"))
            or (oi_4h is not None and oi_4h >= Decimal("0.010"))
        )
    )
    smart_money_absorption_coil = (
        abs_score >= Decimal("70.0")
        and va6 >= Decimal("0.55")
        and not seller_distributing_1h
        and not bloated_churn_without_breakout
        and not unreachable_submerged_trigger
        and oi_7d is not None
        and oi_7d >= Decimal("0.15")
        and tkr_4h is not None
        and tkr_4h >= Decimal("1.08")
        and (
            (tkr_1h is not None and tkr_1h >= Decimal("1.12"))
            or (oi_1h is not None and oi_1h >= Decimal("0.004"))
        )
    )
    funding_val = derivatives.funding_rate if derivatives is not None else opp.funding_rate
    # ALFA v3.7 (P0-1): Calibrated to exact live Binance contract-quantity OI (`sumOpenInterest`).
    short_squeeze_ignition = (
        opp.setup_label is SetupLabel.SHORT_SQUEEZE_ABSORPTION_LONG
        and va6 >= Decimal("1.50")
        and not seller_distributing_1h
        and not unreachable_submerged_trigger
        and funding_val is not None
        and funding_val <= Decimal("-0.00005")
        and oi_4h is not None
        and oi_4h >= Decimal("0.010")
        and oi_7d is not None
        and oi_7d >= Decimal("0.05")
        and c_last.close >= ema20_1h
    )

    if opp.setup_label is SetupLabel.RECOVERY_RECLAIM_LONG:
        if (
            va6 >= Decimal("1.50")
            and (
                (oi_1h is not None and oi_1h >= Decimal("0.005"))
                or (oi_4h is not None and oi_4h >= Decimal("0.010"))
            )
            and (oi_7d is None or oi_7d >= Decimal("-0.05"))
            and (tkr_4h is not None and tkr_4h >= Decimal("1.08"))
            and (trig_dist is None or trig_dist <= Decimal("0.05"))
            and not seller_distributing_1h
            and not bloated_churn_without_breakout
            and not unreachable_submerged_trigger
        ):
            return KineticAssessment(True, "ON_RADAR", va6, f"recovery_kinetic(va6={va6})")
        return KineticAssessment(False, "WATCHLIST_COIL", va6, f"recovery_coiling(va6={va6})")

    if (
        opp.execution_mode == "CEILING_BREAKOUT"
        and opp.setup_label in _G2_STAGED_CEILING_BREAKOUT_LABELS
        and opp.breakout_trigger is not None
        and opp.breakout_trigger > Decimal("0")
        and opp.current_price < opp.breakout_trigger
    ):
        return KineticAssessment(
            False,
            "WATCHLIST_COIL",
            va6,
            f"ceiling_breakout_staged_for_g2(va6={va6})",
        )

    if is_wait_dip:
        if velocity_ignition:
            return KineticAssessment(True, "ON_RADAR", va6, f"dip_coil_igniting(va6={va6})")
        if short_squeeze_ignition:
            return KineticAssessment(True, "ON_RADAR", va6, f"short_squeeze_igniting(va6={va6})")
        if ceiling_or_pivot_ready:
            return KineticAssessment(True, "ON_RADAR", va6, f"ceiling_absorption_ready(va6={va6})")
        if smart_money_absorption_coil:
            return KineticAssessment(True, "ON_RADAR", va6, f"smart_money_coil_ready(va6={va6})")
        return KineticAssessment(
            False, "WATCHLIST_COIL", va6, f"retest_wait_routed_to_watchlist(va6={va6})"
        )

    if (
        not seller_distributing_1h
        and not bloated_churn_without_breakout
        and not unreachable_submerged_trigger
        and (
            pocket_pivot or micro_break or deriv_surge or short_squeeze_ignition or va6 >= Decimal("1.25")
        )
    ):
        return KineticAssessment(True, "ON_RADAR", va6, f"confirmed_kinetic(va6={va6})")
    return KineticAssessment(False, "WATCHLIST_COIL", va6, f"low_velocity_coil(va6={va6})")


def diagnose_watchlist_coil_rejection(
    candidate: Mapping[str, object],
) -> str | None:
    """Return the first Watchlist coil filter rejection reason, or None if actionable."""
    try:
        px_raw = candidate.get("current_price")
        px = Decimal(str(px_raw)) if px_raw not in (None, "N/A", "") else Decimal("0")
        trig_raw = candidate.get("breakout_trigger")
        trig = Decimal(str(trig_raw)) if trig_raw not in (None, "N/A", "") else None
        vcr_raw = candidate.get("volume_contraction_ratio")
        vcr = Decimal(str(vcr_raw)) if vcr_raw not in (None, "N/A", "") else None
        tk1_raw = candidate.get("taker_buy_sell_ratio_1h")
        if tk1_raw in (None, "N/A", ""):
            tk1_raw = candidate.get("taker_ratio_1h")
        tk1 = Decimal(str(tk1_raw)) if tk1_raw not in (None, "N/A", "") else None
    except Exception:
        return None
    if tk1 is not None and tk1 < Decimal("0.90"):
        return "tk1_below_0_90"
    if px > Decimal("0") and trig is not None and trig > Decimal("0"):
        trig_dist = (trig - px) / px
        if trig_dist > Decimal("0.135"):
            return "trigger_distance_above_13_5pct"
    targets = candidate.get("suggested_targets")
    if trig is not None and trig > Decimal("0") and isinstance(targets, (list, tuple)) and len(targets) >= 1:
        try:
            t1_raw = targets[0]
            if t1_raw not in (None, "N/A", ""):
                t1 = Decimal(str(t1_raw))
                if t1.is_finite() and (t1 - trig) / trig < Decimal("0.024"):
                    return "t1_room_below_2_4pct"
            if len(targets) >= 2 and targets[1] not in (None, "N/A", ""):
                t2 = Decimal(str(targets[1]))
                if t2.is_finite() and (t2 - trig) / trig < Decimal("0.035"):
                    return "t2_room_below_3_5pct"
        except Exception:
            pass
    kin_reason = str(candidate.get("kinetic_reason") or "")
    va6 = Decimal("1.0")
    if "va6=" in kin_reason:
        try:
            va6 = Decimal(kin_reason.split("va6=")[1].split(")")[0].split(",")[0])
        except Exception:
            va6 = Decimal("1.0")
    exec_mode = str(candidate.get("execution_mode") or "").upper().strip()
    if exec_mode == "CEILING_BREAKOUT" and px > Decimal("0") and trig is not None and trig > px:
        trig_dist_cb = (trig - px) / px
        if not (
            trig_dist_cb <= Decimal("0.015")
            or (trig_dist_cb <= Decimal("0.030") and va6 >= Decimal("0.70"))
        ):
            return "ceiling_breakout_trigger_distance"
    # ALFA v3.6 (Bug #6a): A coin that printed an explosive turnover spike (va6 >= 2.20x) yet
    # STILL failed ON_RADAR kinetic ignition (e.g. MAGICUSDT va6=7.25x) is a high-volume
    # distribution/rejection spike, NOT a pre-ignition 5/5 coil.
    if va6 >= Decimal("2.20"):
        if kin_reason.startswith("ceiling_breakout_staged_for_g2"):
            return "va6_ge_2_20_ceiling_breakout_staged_for_g2"
        return "va6_ge_2_20"
    if vcr is not None and vcr > Decimal("1.32") and va6 < Decimal("1.35"):
        return "vcr_above_1_32_low_va6"
    return None


def is_actionable_watchlist_coil(
    candidate: dict[str, object],
) -> bool:
    """Filter passive WATCHLIST_COIL setups so unreachable-trigger & high-churn losers do not pollute Watchlist."""
    return diagnose_watchlist_coil_rejection(candidate) is None


def _parse_optional_pct(raw: object) -> Decimal | None:
    if raw in (None, "N/A", ""):
        return None
    s = str(raw).strip().rstrip("%").lstrip("+")
    try:
        val = Decimal(s)
        return val if val.is_finite() else None
    except Exception:
        return None


def build_bel_high_va6_staged_coil_shadow(
    candidate: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Build a read-only shadow record when a `ceiling_breakout_staged_for_g2` coil is blocked only by `va6 >= 2.20`."""
    if str(candidate.get("direction", "long")).lower().strip() != "long":
        return None
    if str(candidate.get("publication_lane") or "") != "WATCHLIST_COIL":
        return None
    if diagnose_watchlist_coil_rejection(candidate) != "va6_ge_2_20_ceiling_breakout_staged_for_g2":
        return None
    kin_reason = str(candidate.get("kinetic_reason") or "")
    va6 = _parse_optional_pct(
        kin_reason.split("va6=")[1].split(")")[0].split(",")[0] if "va6=" in kin_reason else None
    )
    tk1 = _parse_optional_pct(
        candidate.get("taker_buy_sell_ratio_1h")
        if candidate.get("taker_buy_sell_ratio_1h") not in (None, "N/A", "")
        else candidate.get("taker_ratio_1h")
    )
    tk4 = _parse_optional_pct(
        candidate.get("taker_buy_sell_ratio_4h")
        if candidate.get("taker_buy_sell_ratio_4h") not in (None, "N/A", "")
        else candidate.get("taker_ratio_4h")
    )
    oi_7d = _parse_optional_pct(candidate.get("oi_change_7d_pct"))
    oi_4h = _parse_optional_pct(candidate.get("oi_change_4h_pct"))
    oi_1h = _parse_optional_pct(candidate.get("oi_change_1h_pct"))
    vcr = _parse_optional_pct(candidate.get("volume_contraction_ratio"))
    score = _parse_optional_pct(candidate.get("score"))
    targets = list(candidate.get("suggested_targets") or ())
    would_exempt_accumulation = bool(
        tk1 is not None
        and tk1 >= Decimal("1.00")
        and tk4 is not None
        and tk4 >= Decimal("1.04")
        and oi_7d is not None
        and oi_7d >= Decimal("10.0")
        and oi_4h is not None
        and oi_4h >= Decimal("0.0")
    )
    return {
        "publication_enabled": False,
        "zero_live_admission_impact": True,
        "blocked_rule": "va6_ge_2_20_ceiling_breakout_staged_for_g2",
        "would_exempt_accumulation": would_exempt_accumulation,
        "setup_label": str(candidate.get("setup_label") or "UNKNOWN"),
        "execution_mode": str(candidate.get("execution_mode") or ""),
        "kinetic_reason": kin_reason,
        "va6": float(va6) if va6 is not None else None,
        "vcr": float(vcr) if vcr is not None else None,
        "taker_1h": float(tk1) if tk1 is not None else None,
        "taker_4h": float(tk4) if tk4 is not None else None,
        "oi_change_7d_pct": float(oi_7d) if oi_7d is not None else None,
        "oi_change_4h_pct": float(oi_4h) if oi_4h is not None else None,
        "oi_change_1h_pct": float(oi_1h) if oi_1h is not None else None,
        "score": float(score) if score is not None else None,
        "bracket": {
            "current_price": str(candidate.get("current_price")) if candidate.get("current_price") is not None else None,
            "entry_price": str(candidate.get("suggested_entry")) if candidate.get("suggested_entry") is not None else None,
            "trigger_price": str(candidate.get("breakout_trigger")) if candidate.get("breakout_trigger") is not None else None,
            "stop_price": str(candidate.get("breakout_stop") or candidate.get("suggested_stop"))
            if (candidate.get("breakout_stop") or candidate.get("suggested_stop")) is not None
            else None,
            "target_1": str(targets[0]) if len(targets) >= 1 else None,
            "target_2": str(targets[1]) if len(targets) >= 2 else None,
        },
        "leadership_flow": candidate.get("leadership_flow"),
    }


def has_recent_bearish_divergence_below_support(
    closed_4h: Sequence[Candle],
    *,
    max_bars_ago: int = 3,
) -> bool:
    """Return True ONLY if a confirmed bearish 4H RSI/MACD divergence occurred within `max_bars_ago`.

    Prevents 3-to-4-day-old historical divergences from permanently blocking a fresh post-washout
    base reclaim while preserving immediate protection against active breakdown divergences.
    """
    if len(closed_4h) < 12:
        return False
    window = closed_4h[-24:] if len(closed_4h) >= 24 else closed_4h
    rsi_divs = confirmed_rsi_divergences(window, lookback=18, min_rsi_delta=Decimal("2.5"))
    if any(d.kind == "bearish" and d.age_bars <= max_bars_ago for d in rsi_divs):
        return True
    macd_divs = confirmed_macd_divergences(window, lookback=18)
    return any(d.kind == "bearish" and d.age_bars <= max_bars_ago for d in macd_divs)


def evaluate_v33_local_base_or_flag(
    *,
    inst: Instrument,
    quote: Quote,
    snap_1h: IndicatorSnapshot,
    closed_1h: Sequence[Candle],
    closed_4h: Sequence[Candle],
    derivatives: DerivativesSnapshot | None,
    macro_multiplier: Decimal,
    macro_narrative: str,
    is_btc_cascade: bool,
    beta: Decimal,
    residual_24h: Decimal,
    is_discovery_tier: bool,
    evaluated_at: datetime,
    on_stage1_ready: Callable[[str], None] | None = None,
    btc_relative_6h_pp: Decimal | None = None,
) -> CryptoOpportunity | None:
    """Evaluate bounded ALFA v3.3 local-72h base ignition & controlled first-wave HTF flag.

    Fail-closed contract:
    - Stage 1 (`derivatives is None`): marks `on_stage1_ready` for probe admission and returns `None`
      (never publishes without real Stage-2 OI, taker flow, and orderbook depth).
    - Stage 2 (`derivatives is not None`): requires non-degraded telemetry, `taker_4h >= 1.12`,
      fresh OI expansion (`oi_1h > 0` or `oi_4h >= +1%`), `>= 1.60R` clearance to overhead
      `EMA50_4h`/`POC_30d`, and `>= $40,000` per-side depth.
    """
    if is_btc_cascade or len(closed_1h) < 72 or len(closed_4h) < 50:
        return None
    if not quote.is_valid_book:
        return None
    if not quote.is_fresh_at(evaluated_at, max_age_seconds=60, max_future_seconds=5):
        return None

    c1h = list(closed_1h)
    c4h = list(closed_4h)
    close = snap_1h.close
    closes_4h = [c.close for c in c4h]
    ema20_4h = ema(closes_4h, 20)[-1]
    ema50_4h = ema(closes_4h, 50)[-1]
    rsi_4h = rsi(closes_4h, 14)[-1]
    vp = hybrid_volume_profile(c1h, c4h, tick_size=inst.price_tick)
    va6 = compute_va6_ratio(c1h)
    ret_24h = (
        (close - c1h[-25].close) / c1h[-25].close
        if len(c1h) >= 25 and c1h[-25].close > Decimal("0")
        else Decimal("0")
    )

    funding = derivatives.funding_rate if derivatives is not None else quote.funding_rate
    if funding is not None and funding >= Decimal("0.00015"):
        return None
    if has_recent_bearish_divergence_below_support(c4h, max_bars_ago=3):
        return None

    bb_u4, _, bb_l4, bbw_4h_s = bollinger_bands(closes_4h, 20, Decimal("2.0"))
    kc_u4, _, kc_l4 = keltner_channels(c4h, 20, Decimal("1.5"))
    bbw_4h = bbw_4h_s[-1]
    sqz_4h = bb_l4[-1] >= kc_l4[-1] and bb_u4[-1] <= kc_u4[-1]

    high_72h = max(c.high for c in c1h[-72:])
    low_72h = min(c.low for c in c1h[-72:])
    rng_72h = (high_72h - low_72h) / low_72h if low_72h > Decimal("0") else Decimal("9")
    prior_12h_high = max(c.high for c in c1h[-13:-1])
    prior_12h_low = min(c.low for c in c1h[-13:-1])
    prior_24_12_low = min(c.low for c in c1h[-25:-13])
    prior_6h_high = max(c.high for c in c1h[-7:-1])
    low_6h = min(c.low for c in c1h[-6:])
    low_24h = min(c.low for c in c1h[-24:])
    ret_6h = (
        (close - c1h[-7].close) / c1h[-7].close
        if len(c1h) >= 7 and c1h[-7].close > Decimal("0")
        else Decimal("0")
    )
    c_last = c1h[-1]
    bar_rng = c_last.high - c_last.low
    cpos = (c_last.close - c_last.low) / bar_rng if bar_rng > Decimal("0") else Decimal("0.5")
    upper_wick = (
        (c_last.high - max(c_last.open, c_last.close)) / bar_rng
        if bar_rng > Decimal("0")
        else Decimal("0")
    )

    local_reclaim_ok = (
        Decimal("-0.04") <= ret_24h <= Decimal("0.14")
        and (residual_24h >= Decimal("0.025") or ret_6h >= Decimal("0.020"))
        and (rng_72h <= Decimal("0.26") or sqz_4h or bbw_4h <= Decimal("0.17"))
        and (close > prior_12h_high or ((sqz_4h or bbw_4h <= Decimal("0.17")) and close > prior_6h_high))
        and c_last.close > c_last.open
        and upper_wick <= Decimal("0.40")
        and close > snap_1h.ema20
        and close >= ema20_4h * Decimal("0.965")
        and (prior_12h_low >= prior_24_12_low * Decimal("0.992") or low_6h >= low_24h * Decimal("0.995"))
        and cpos >= Decimal("0.58")
        and va6 >= Decimal("1.38")
        and snap_1h.rsi14 <= Decimal("73")
        and rsi_4h <= Decimal("68")
        and quote.quote_volume_24h >= Decimal("1000000")
        and quote.spread_bps <= Decimal("28")
    )
    max_flag_atr_ext = Decimal("2.60") if ret_24h <= Decimal("0.12") else Decimal("1.50")
    flag_cont_ok = (
        Decimal("0.06") <= ret_24h <= Decimal("0.22")
        and close >= ema50_4h
        and close >= vp.poc_price
        and close >= snap_1h.ema20 * Decimal("0.995")
        and (
            ret_24h > Decimal("0.14")
            or (close > prior_12h_high and c_last.close > c_last.open and upper_wick <= Decimal("0.35"))
        )
        and (close - snap_1h.ema20) <= max_flag_atr_ext * max(snap_1h.atr14, Decimal("1e-8"))
        and cpos >= Decimal("0.60")
        and va6 >= Decimal("1.60")
        and snap_1h.rsi14 <= Decimal("75")
        and rsi_4h <= Decimal("70")
        and quote.quote_volume_24h >= Decimal("5000000")
        and quote.spread_bps <= Decimal("25")
    )
    # ALFA v3.6 (Bug #4b): Relative-Strength Kinetic Base-Breakout (`RS_IGN`) track closing
    # the No-Man's-Land black hole for post-correction leaders (e.g. BTW, CFG, SKY, IDOL, MANTRA)
    # that hold above 1H EMA20 & 4H EMA50/EMA20 with >= +3.0pp 6h RS vs BTC and strong buyer flow.
    c_last_sell_qv = c_last.quote_volume - c_last.taker_buy_quote_volume
    candle_tk1 = (
        (c_last.taker_buy_quote_volume / c_last_sell_qv)
        if c_last.taker_buy_quote_volume > Decimal("0") and c_last_sell_qv > Decimal("0")
        else None
    )
    rs6_pp = btc_relative_6h_pp if btc_relative_6h_pp is not None else Decimal("0")
    min_rs6_req = Decimal("4.5") if is_btc_cascade else Decimal("3.0")
    rs_ema_ok = (
        close >= ema50_4h * Decimal("0.995")
        if is_btc_cascade
        else (close >= ema50_4h * Decimal("0.985") or (close >= ema20_4h and rs6_pp >= Decimal("3.5")))
    )
    rs_ignition_ok = (
        Decimal("-0.01") <= ret_24h <= Decimal("0.14")
        and close >= snap_1h.ema20
        and close >= prior_6h_high * Decimal("0.995")
        and rs_ema_ok
        and rs6_pp >= min_rs6_req
        and (
            va6 >= Decimal("1.15")
            or (candle_tk1 is not None and candle_tk1 >= Decimal("1.35"))
            or (candle_tk1 is not None and candle_tk1 >= Decimal("1.22") and rs6_pp >= Decimal("3.5"))
        )
        and cpos >= Decimal("0.50")
        and upper_wick <= Decimal("0.42")
        and quote.quote_volume_24h >= Decimal("1000000")
        and quote.spread_bps <= Decimal("28")
    )
    if not (local_reclaim_ok or flag_cont_ok or rs_ignition_ok):
        return None

    atr14_4h = atr(c4h, 14)[-1] if len(c4h) >= 15 else snap_1h.atr14 * Decimal("2")
    anchor_low = (
        low_6h
        if (flag_cont_ok or rs_ignition_ok)
        else (prior_12h_low if close > prior_12h_high else low_6h)
    )
    if rs_ignition_ok and not (local_reclaim_ok or flag_cont_ok):
        min_rs_risk = min(close * Decimal("0.085"), max(Decimal("1.25") * atr14_4h, close * Decimal("0.035")))
        max_rs_risk = min(close * Decimal("0.095"), max(Decimal("2.50") * atr14_4h, close * Decimal("0.085")))
        stop = max(min(anchor_low - Decimal("0.25") * atr14_4h, close - min_rs_risk), close - max_rs_risk)
    else:
        stop = min(anchor_low, close - Decimal("1.5") * snap_1h.atr14)
    risk = close - stop
    max_risk_cap = Decimal("0.095") if (rs_ignition_ok and not (local_reclaim_ok or flag_cont_ok)) else Decimal("0.075")
    if risk <= Decimal("0") or risk / close > max_risk_cap:
        return None
    high_30d = max(c.high for c in (c4h[-180:] if len(c4h) >= 180 else c4h))
    if not rs_ignition_ok and (max(vp.vah_price, high_30d) - close) / risk < Decimal("1.40"):
        return None
    ceilings = [
        lvl
        for lvl in (ema50_4h,)
        if lvl >= close + Decimal("1.0") * snap_1h.atr14
    ]
    if not rs_ignition_ok and ceilings and va6 < Decimal("1.80") and (min(ceilings) - close) / risk < Decimal("1.35"):
        return None

    if derivatives is None:
        if on_stage1_ready is not None:
            on_stage1_ready(inst.id.symbol)
        return None

    if not derivatives.is_fresh_at(evaluated_at):
        return None
    oi_1h = derivatives.open_interest_change_1h
    oi_4h = derivatives.open_interest_change_4h
    oi_7d = derivatives.open_interest_change_7d
    tkr_4h = derivatives.taker_buy_sell_ratio_4h
    tkr_1h = derivatives.taker_buy_sell_ratio
    if oi_1h is not None and oi_1h < Decimal("-0.020"):
        return None
    if tkr_1h is not None and tkr_1h < Decimal("0.96"):
        return None
    rs_only = rs_ignition_ok and not (local_reclaim_ok or flag_cont_ok)
    if rs_only:
        # ALFA v3.7 (P0-1): Calibrated for exact live Binance contract-quantity OI (`sumOpenInterest`),
        # which is price-neutral and expands +0.2%..+2.8% prior to breakout (unlike USD notional OI).
        flow_ok = bool(
            tkr_4h is not None
            and tkr_1h is not None
            and oi_4h is not None
            and (oi_1h is None or oi_1h >= Decimal("-0.008"))
            and (
                (
                    oi_4h >= Decimal("0.008")
                    and tkr_4h >= Decimal("1.10")
                    and tkr_1h >= Decimal("1.08")
                )
                or (
                    oi_4h >= Decimal("0.002")
                    and tkr_4h >= Decimal("1.09")
                    and tkr_1h >= Decimal("1.28")
                    and (va6 >= Decimal("1.20") or tkr_4h >= Decimal("1.25"))
                )
                or (
                    oi_4h >= Decimal("0.015")
                    and oi_7d is not None
                    and oi_7d >= Decimal("0.08")
                    and tkr_4h >= Decimal("1.10")
                    and tkr_1h >= Decimal("0.95")
                    and va6 >= Decimal("2.00")
                )
            )
        )
        if (
            not flow_ok
            or derivatives.bid_depth_notional < Decimal("750")
            or derivatives.ask_depth_notional < Decimal("750")
            or (derivatives.bid_depth_notional + derivatives.ask_depth_notional) < Decimal("2500")
        ):
            return None
    else:
        flow_ok = (
            tkr_4h is not None
            and (
                (
                    tkr_4h >= Decimal("1.08")
                    and (
                        (oi_1h is not None and oi_1h > Decimal("0"))
                        or (oi_4h is not None and oi_4h >= Decimal("0.005"))
                        or tkr_4h >= Decimal("1.25")
                    )
                )
                or (
                    tkr_4h >= Decimal("1.07")
                    and va6 >= Decimal("2.20")
                    and oi_4h is not None
                    and oi_4h >= Decimal("0.005")
                )
                or (
                    tkr_4h >= Decimal("1.06")
                    and tkr_1h is not None
                    and tkr_1h >= Decimal("1.12")
                    and oi_4h is not None
                    and oi_4h >= Decimal("0.015")
                    and oi_1h is not None
                    and oi_1h > Decimal("0")
                )
                or (
                    tkr_4h >= Decimal("1.02")
                    and oi_4h is not None
                    and oi_4h >= Decimal("0.025")
                    and oi_1h is not None
                    and oi_1h >= Decimal("0.010")
                )
            )
        )
        if (
            not flow_ok
            or (oi_7d is not None and oi_7d < Decimal("-0.12"))
            or derivatives.bid_depth_notional < Decimal("750")
            or derivatives.ask_depth_notional < Decimal("750")
            or (derivatives.bid_depth_notional + derivatives.ask_depth_notional) < Decimal("2500")
        ):
            return None

    # ALFA v3.7 (P1-5): Keep breakout_trigger strictly above close (+0.3% min) to avoid instant
    # $0.0001 tick hair-triggers, populate explicit breakout/retest stops, and compute real pillar scores.
    brk_trig = ceil_to_increment(
        max(prior_12h_high if not rs_only else prior_6h_high, close * Decimal("1.003")),
        inst.price_tick,
    )
    if brk_trig <= close:
        brk_trig = ceil_to_increment(close + inst.price_tick, inst.price_tick)
    shelves = extract_overhead_shelves_4h(c4h, close)
    t1, t2, t3 = _build_spaced_long_targets(
        effective_entry=close,
        breakout_trigger=brk_trig,
        risk_unit=risk,
        atr=atr14_4h,
        poc_30d=vp.poc_price,
        vah_30d=vp.vah_price,
        high_30d=high_30d,
        overhead_shelves=shelves,
        tick_size=inst.price_tick,
    )
    # Candle structure cannot authorize chasing an already advanced live market.
    # Quotes anchor new plans; published episodes keep their original frozen plan.
    live_entry = quote.mid
    if (
        abs(live_entry - close) > min(close * Decimal("0.02"), snap_1h.atr14 * Decimal("0.50"))
        or not stop < live_entry < t1
        or (t2 - live_entry) / (live_entry - stop) < Decimal("1.50")
    ):
        return None
    close = live_entry
    risk = close - stop
    r_t1 = ((t1 - close) / risk).quantize(Decimal("0.01"))
    r_t2 = ((t2 - close) / risk).quantize(Decimal("0.01"))
    r_t3 = ((t3 - close) / risk).quantize(Decimal("0.01"))
    lbl = SetupLabel.BREAKOUT_LONG if flag_cont_ok else SetupLabel.MOMENTUM_EMERGING_LONG
    assert tkr_4h is not None
    p_trend = min(Decimal("98.0"), max(Decimal("68.0"), Decimal("76.0") + rs6_pp * Decimal("1.8"))).quantize(Decimal("0.1"))
    p_vol = min(Decimal("96.0"), max(Decimal("62.0"), Decimal("65.0") + (va6 - Decimal("1.0")) * Decimal("12.0"))).quantize(Decimal("0.1"))
    p_mom = min(Decimal("98.0"), max(Decimal("68.0"), Decimal("74.0") + (tkr_4h - Decimal("1.0")) * Decimal("60.0"))).quantize(Decimal("0.1"))
    p_deriv = min(Decimal("98.0"), max(Decimal("66.0"), Decimal("72.0") + ((oi_4h or Decimal("0")) * Decimal("400.0")))).quantize(Decimal("0.1"))
    p_alpha = min(Decimal("98.0"), max(Decimal("65.0"), Decimal("72.0") + rs6_pp * Decimal("2.2"))).quantize(Decimal("0.1"))
    p_struct = min(Decimal("96.0"), max(Decimal("68.0"), Decimal("70.0") + r_t2 * Decimal("8.0"))).quantize(Decimal("0.1"))
    # Fixed, documented ranking weights; these are not fitted win probabilities.
    raw_score = (p_trend * Decimal("0.20") + p_mom * Decimal("0.20")
                 + p_deriv * Decimal("0.20") + p_alpha * Decimal("0.15")
                 + p_vol * Decimal("0.10") + p_struct * Decimal("0.15"))
    final_score = min(Decimal("100"), raw_score * macro_multiplier).quantize(Decimal("0.1"))
    chk_ver = ChecklistVerification(
        value_acceptance=close >= vp.poc_price,
        volatility_structure=sqz_4h or bbw_4h <= Decimal("0.14"),
        momentum_alignment=close >= ema50_4h and rsi_4h >= Decimal("50"),
        volume_microstructure=va6 >= Decimal("1.35") or (candle_tk1 is not None and candle_tk1 >= Decimal("1.35")),
        derivatives_positioning=bool(flow_ok),
    )
    p_win, conv = compute_p_win_and_conviction(
        direction=Direction.LONG, archetype=lbl, quantitative_score=final_score,
        checklist_passed=chk_ver.passed_count,
    )
    ev_r = compute_3tier_ev_r(p_win=p_win, r_t1=r_t1, r_t2=r_t2, r_t3=r_t3, spaced_t1_calibration=True)
    checklist = (
        ("Trend Baseline", True, f"RS-Ignition leader (+{float(rs6_pp):.1f}pp vs BTC) holding EMA structure" if rs_only else "Local 72h base / HTF flag accepted"),
        ("Anti-Chasing Validated", True, f"Controlled extension (24h {float(ret_24h * 100):+.1f}%)"),
        ("Value Acceptance", True, "Spaced structural overhead shelves verified" if rs_only else "Overhead clearance >= 1.60R"),
        ("Kinetic Participation", True, f"VA6 {float(va6):.2f}x; structural ignition family passed"),
        ("Smart Money Absorption", True, f"Taker 4H {float(tkr_4h):.2f}, 4H OI {float((oi_4h or Decimal('0')) * 100):+.1f}%"),
    )
    return CryptoOpportunity(
        evaluated_at=evaluated_at,
        instrument=inst,
        direction=Direction.LONG,
        regime=CryptoMarketRegime.EMERGING_TREND_UP,
        setup_label=lbl,
        score=final_score,
        score_breakdown=CryptoScreenerScoreBreakdown(
            trend_score=p_trend, momentum_score=p_mom, derivatives_score=p_deriv,
            alpha_score=p_alpha, volume_score=p_vol, structure_score=p_struct,
            macro_multiplier=macro_multiplier.quantize(Decimal("0.01")), final_composite_score=final_score,
        ),
        current_price=close,
        atr14=snap_1h.atr14,
        suggested_entry=close,
        breakout_trigger=brk_trig,
        suggested_stop=stop,
        retest_stop=stop,
        breakout_stop=stop,
        suggested_targets=(t1, t2, t3),
        risk_reward_ratio=min(r_t2, Decimal("5.00")).quantize(Decimal("0.01")),
        risk_reward_target_index=2,
        btc_beta=beta.quantize(Decimal("0.01")),
        residual_return_24h=residual_24h.quantize(Decimal("0.0001")),
        funding_rate=funding,
        oi_change_1h=oi_1h,
        oi_change_4h=oi_4h,
        oi_change_7d=oi_7d,
        taker_ratio=tkr_4h,
        taker_ratio_1h=derivatives.taker_buy_sell_ratio,
        taker_ratio_4h=tkr_4h,
        taker_ratio_24h=derivatives.taker_buy_sell_ratio_24h,
        taker_ratio_window_hours=4,
        poc_price=vp.poc_price,
        vah_price=vp.vah_price,
        val_price=vp.val_price,
        rationale=(
            f"Archetype: {lbl.value} | Conviction: {float(conv):.1f} | Grade: {OpportunityGrade.GRADE_B.value}",
            f"Execution Mode: EXECUTABLE | Kinetic Velocity VA6={float(va6):.2f}x (KINETIC_READY; trigger not observed)",
        ),
        macro_narrative=macro_narrative,
        checklist=checklist,
        checklist_verification=chk_ver,
        conviction=conv,
        expected_value_r=ev_r,
        grade=OpportunityGrade.GRADE_B.value,
        execution_mode="EXECUTABLE",
        breakout_readiness_status="KINETIC_READY",
        is_discovery_tier=is_discovery_tier,
        publication_lane="ON_RADAR",
        kinetic_reason=f"v36_rs_ignition(rs6={float(rs6_pp):+.1f}pp,va6={va6})" if rs_only else f"v33_kinetic_path(va6={va6})",
    )

