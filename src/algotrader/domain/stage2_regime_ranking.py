"""Read-only BTC-regime-aware Stage-2 tail-seat shadow allocation (Core + G2 Upgrade #3).

Evaluates a single discretionary tail seat within the existing 75-probe Core Stage-2
budget without altering live probes or adding exchange calls:
- Control: last non-protected seat currently admitted to Stage 2.
- Challenger: #1 Stage-2 overflow candidate under continuous closed-bar BTC-regime ranking
  (RS6 + positive abs return when BTC <= -1%; abs return + turnover accel when BTC >= +1%).
- Rotation benchmark: deterministic same-budget hourly rotation over the identical overflow pool.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from algotrader.domain.coil_graduation import MAX_G2_SPREAD_BPS, MIN_G2_QUOTE_VOLUME
from algotrader.domain.models import Candle, Quote

D = Decimal
ZERO = D("0")
HUNDRED = D("100")
BTC_REGIME_THRESHOLD_PCT = D("1.0")
CAP6_MAX_ABS_6H_PCT = D("6.0")
CAP6_REPEAT_COOLDOWN_HOURS = 6
CAP6_TOP_CANDIDATES_LIMIT = 8

Btc6hRegime = Literal["BTC_WEAK", "BTC_NEUTRAL", "BTC_STRONG"]


def classify_btc_6h_regime(
    btc_candles_1h: Sequence[Candle],
    reference_at: datetime,
) -> tuple[Decimal | None, Btc6hRegime]:
    """Return strictly closed-bar 6h BTC return (%) and discrete regime label."""
    closed = sorted(
        (c for c in btc_candles_1h if c.closed and c.closed_at <= reference_at),
        key=lambda c: c.opened_at,
    )
    if len(closed) < 7:
        return None, "BTC_NEUTRAL"
    c_now = closed[-1].close
    c_prev = closed[-7].close
    if not (c_now.is_finite() and c_prev.is_finite() and c_prev > ZERO):
        return None, "BTC_NEUTRAL"
    ret6 = ((c_now - c_prev) / c_prev * HUNDRED).quantize(D("0.01"))
    if ret6 <= -BTC_REGIME_THRESHOLD_PCT:
        return ret6, "BTC_WEAK"
    if ret6 >= BTC_REGIME_THRESHOLD_PCT:
        return ret6, "BTC_STRONG"
    return ret6, "BTC_NEUTRAL"


def compute_closed_1h_regime_features(
    candles_1h: Sequence[Candle],
    *,
    btc_6h_return_pct: Decimal,
    reference_at: datetime,
    btc_candles_1h: Sequence[Candle] | None = None,
) -> dict[str, Decimal] | None:
    """Compute strictly point-in-time closed 1h features (zero unclosed-bar lookahead)."""
    closed = sorted(
        (c for c in candles_1h if c.closed and c.closed_at <= reference_at),
        key=lambda c: c.opened_at,
    )
    if len(closed) < 24:
        return None
    recent24 = closed[-24:]
    c_now = recent24[-1].close
    c_6h = recent24[-7].close
    if not (c_now.is_finite() and c_6h.is_finite() and c_6h > ZERO):
        return None
    abs_6h_pct = ((c_now - c_6h) / c_6h * HUNDRED).quantize(D("0.01"))
    rs6_pp = (abs_6h_pct - btc_6h_return_pct).quantize(D("0.01"))

    qv_6h = sum((c.quote_volume for c in recent24[-6:]), ZERO) / D("6")
    qv_prev18 = sum((c.quote_volume for c in recent24[:-6]), ZERO) / D("18")
    if qv_prev18 <= ZERO or not qv_6h.is_finite() or not qv_prev18.is_finite():
        turnover_accel = D("1.00")
    else:
        turnover_accel = min(D("10.00"), (qv_6h / qv_prev18).quantize(D("0.01")))

    # Closed-bar RS6 persistence (0..6): count of the last 6 closed 1h bars where alt outperformed BTC.
    rs6_pos_bars = ZERO
    if btc_candles_1h is not None:
        btc_by_open = {
            c.opened_at: c
            for c in btc_candles_1h
            if c.closed and c.closed_at <= reference_at and c.open > ZERO and c.close.is_finite()
        }
        pos_count = 0
        for bar in recent24[-6:]:
            btc_bar = btc_by_open.get(bar.opened_at)
            if btc_bar is None or bar.open <= ZERO or not bar.close.is_finite():
                continue
            alt_ret = (bar.close - bar.open) / bar.open
            btc_ret = (btc_bar.close - btc_bar.open) / btc_bar.open
            if alt_ret > btc_ret:
                pos_count += 1
        rs6_pos_bars = D(pos_count)

    return {
        "abs_6h_pct": abs_6h_pct,
        "rs6_pp": rs6_pp,
        "turnover_accel": turnover_accel,
        "rs6_pos_bars_6h": rs6_pos_bars,
    }


def score_regime_tail_candidate(
    regime: Btc6hRegime,
    *,
    rs6_pp: Decimal,
    abs_6h_pct: Decimal,
    turnover_accel: Decimal,
    rs6_pos_bars_6h: Decimal = ZERO,
) -> Decimal:
    """Continuous regime-aware ranking score (no hard RS or volume cutoffs)."""
    _ = rs6_pos_bars_6h
    accel_bonus = min(D("3.0"), max(ZERO, turnover_accel - D("1.0")))
    if regime == "BTC_WEAK":
        # Falling BTC: reward persistent relative strength + positive absolute participation.
        raw = rs6_pp + max(ZERO, abs_6h_pct) * D("0.75") + accel_bonus * D("1.50")
    elif regime == "BTC_STRONG":
        # Rising BTC: reward absolute participation + turnover acceleration, not extreme RS.
        raw = abs_6h_pct + accel_bonus * D("2.00") + max(ZERO, rs6_pp) * D("0.35")
    else:
        raw = rs6_pp * D("0.65") + abs_6h_pct * D("0.65") + accel_bonus * D("1.50")
    return raw.quantize(D("0.01"))


def score_leadership_discovery_candidate(
    regime: Btc6hRegime,
    *,
    rs6_pp: Decimal,
    abs_6h_pct: Decimal,
    turnover_accel: Decimal,
    rs6_pos_bars_6h: Decimal = ZERO,
) -> Decimal | None:
    """Test 1 shadow pre-Stage-2 leadership score inside the existing 75-slot budget.

    - BTC_WEAK: requires strictly positive absolute 6h momentum (`abs_6h_pct > 0`) paired
      with persistent RS6 so tokens that merely fell less than BTC cannot win the probe.
    - BTC_STRONG: prioritizes absolute momentum and turnover participation.
    - BTC_NEUTRAL: balanced RS6 persistence, absolute momentum, and turnover participation.
    """
    accel_bonus = min(D("3.0"), max(ZERO, turnover_accel - D("1.0")))
    if regime == "BTC_WEAK":
        if abs_6h_pct <= ZERO:
            return None
        raw = (
            rs6_pp
            + rs6_pos_bars_6h * D("0.60")
            + abs_6h_pct * D("0.75")
            + accel_bonus * D("1.50")
        )
    elif regime == "BTC_STRONG":
        raw = (
            abs_6h_pct
            + accel_bonus * D("2.25")
            + max(ZERO, rs6_pp) * D("0.25")
            + rs6_pos_bars_6h * D("0.20")
        )
    else:
        raw = (
            rs6_pp * D("0.60")
            + abs_6h_pct * D("0.65")
            + accel_bonus * D("1.50")
            + rs6_pos_bars_6h * D("0.35")
        )
    return raw.quantize(D("0.01"))


def _serialize_candidate(
    symbol: str,
    quote: Quote,
    features: Mapping[str, Decimal],
    score: Decimal,
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "score": float(score),
        "rs6_pp": float(features["rs6_pp"]),
        "rs6_pos_bars_6h": int(features.get("rs6_pos_bars_6h", ZERO)),
        "abs_6h_pct": float(features["abs_6h_pct"]),
        "turnover_accel": float(features["turnover_accel"]),
        "quote_volume_24h": float(quote.quote_volume_24h),
        "ask": str(quote.ask),
        "spread_bps": float(quote.spread_bps),
        "qualification_status": "unknown",
    }


def apply_cap6_cooldown(
    shadow_payload: Mapping[str, Any],
    recent_cap6_symbols: frozenset[str],
) -> dict[str, Any]:
    """Select #1 non-cooldown cap6 and leadership-cap6 candidates without altering uncapped arms."""
    out = dict(shadow_payload)
    raw_cands = out.get("cap6_top_candidates")
    if isinstance(raw_cands, list) and raw_cands:
        uncapped = out.get("regime_challenger")
        uncapped_sym = str(uncapped.get("symbol")) if isinstance(uncapped, Mapping) else None
        uncapped_abs_6h = uncapped.get("abs_6h_pct") if isinstance(uncapped, Mapping) else None
        skipped = 0
        picked: dict[str, Any] | None = None
        for cand in raw_cands:
            if not isinstance(cand, Mapping):
                continue
            sym = str(cand.get("symbol") or "").upper().strip()
            if not sym:
                continue
            if sym in recent_cap6_symbols:
                skipped += 1
                continue
            picked = dict(cand)
            break
        if picked is not None:
            picked["replaces_uncapped_pick"] = bool(uncapped_sym and picked["symbol"] != uncapped_sym)
            picked["uncapped_pick_symbol"] = uncapped_sym
            picked["uncapped_pick_abs_6h_pct"] = uncapped_abs_6h
            picked["cooldown_hours"] = CAP6_REPEAT_COOLDOWN_HOURS
            picked["cooldown_skipped_count"] = skipped
            picked["cap6_max_abs_6h_pct"] = float(CAP6_MAX_ABS_6H_PCT)
        out["regime_challenger_cap6"] = picked
        out["cap6_cooldown_skipped_count"] = skipped

    raw_lead_cands = out.get("leadership_cap6_top_candidates")
    if isinstance(raw_lead_cands, list) and raw_lead_cands:
        cap6_obj = out.get("regime_challenger_cap6")
        cap6_sym = str(cap6_obj.get("symbol")) if isinstance(cap6_obj, Mapping) else None
        lead_skipped = 0
        lead_picked: dict[str, Any] | None = None
        for cand in raw_lead_cands:
            if not isinstance(cand, Mapping):
                continue
            sym = str(cand.get("symbol") or "").upper().strip()
            if not sym:
                continue
            if sym in recent_cap6_symbols:
                lead_skipped += 1
                continue
            lead_picked = dict(cand)
            break
        if lead_picked is not None:
            lead_picked["replaces_cap6_pick"] = bool(cap6_sym and lead_picked["symbol"] != cap6_sym)
            lead_picked["cap6_pick_symbol"] = cap6_sym
            lead_picked["cooldown_hours"] = CAP6_REPEAT_COOLDOWN_HOURS
            lead_picked["cooldown_skipped_count"] = lead_skipped
            lead_picked["cap6_max_abs_6h_pct"] = float(CAP6_MAX_ABS_6H_PCT)
            lead_picked["requires_positive_abs_in_btc_weak"] = True
        out["leadership_challenger_cap6"] = lead_picked
    return out


def evaluate_stage2_regime_tail_shadow(
    *,
    btc_candles_1h: Sequence[Candle],
    candle_cache_1h: Mapping[str, Sequence[Candle]],
    quotes_by_symbol: Mapping[str, Quote],
    stage2_probe_symbols: Sequence[str],
    protected_probe_symbols: frozenset[str],
    overflow_symbols: Sequence[str],
    top10_symbols: frozenset[str],
    probe_limit: int,
    reference_at: datetime,
    published_symbols: frozenset[str] = frozenset(),
    cap6_cooldown_symbols: frozenset[str] = frozenset(),
) -> dict[str, Any] | None:
    """Build an immutable shadow record for the 1-seat BTC-regime Stage-2 tail allocation."""
    btc_6h, regime = classify_btc_6h_regime(btc_candles_1h, reference_at)
    if btc_6h is None:
        return None

    saturated = len(stage2_probe_symbols) >= probe_limit and probe_limit > 0
    discretionary_tail = (
        next(
            (sym for sym in reversed(stage2_probe_symbols) if sym not in protected_probe_symbols),
            None,
        )
        if saturated
        else None
    )

    scored_overflow: list[tuple[tuple[Decimal, Decimal, str], str, Quote, dict[str, Decimal], Decimal]] = []
    leadership_overflow: list[tuple[tuple[Decimal, Decimal, str], str, Quote, dict[str, Decimal], Decimal]] = []
    btc_weak_neg_abs_filtered_count = 0
    seen: set[str] = set()
    for sym in overflow_symbols:
        if sym in seen or sym in top10_symbols:
            continue
        seen.add(sym)
        q = quotes_by_symbol.get(sym)
        if (
            q is None
            or not q.is_valid_book
            or q.quote_volume_24h < MIN_G2_QUOTE_VOLUME
            or q.spread_bps > MAX_G2_SPREAD_BPS
        ):
            continue
        feats = compute_closed_1h_regime_features(
            candle_cache_1h.get(sym) or (),
            btc_6h_return_pct=btc_6h,
            reference_at=reference_at,
            btc_candles_1h=btc_candles_1h,
        )
        if feats is None:
            continue
        sc = score_regime_tail_candidate(
            regime,
            rs6_pp=feats["rs6_pp"],
            abs_6h_pct=feats["abs_6h_pct"],
            turnover_accel=feats["turnover_accel"],
        )
        scored_overflow.append(((-sc, -q.quote_volume_24h, sym), sym, q, feats, sc))
        lead_sc = score_leadership_discovery_candidate(
            regime,
            rs6_pp=feats["rs6_pp"],
            abs_6h_pct=feats["abs_6h_pct"],
            turnover_accel=feats["turnover_accel"],
            rs6_pos_bars_6h=feats["rs6_pos_bars_6h"],
        )
        if lead_sc is None:
            btc_weak_neg_abs_filtered_count += 1
        else:
            leadership_overflow.append(((-lead_sc, -q.quote_volume_24h, sym), sym, q, feats, lead_sc))

    regime_challenger: dict[str, Any] | None = None
    rotation_control: dict[str, Any] | None = None
    regime_challenger_cap6: dict[str, Any] | None = None
    rotation_control_cap6: dict[str, Any] | None = None
    leadership_challenger_cap6: dict[str, Any] | None = None
    cap6_top_candidates: list[dict[str, Any]] = []
    leadership_cap6_top_candidates: list[dict[str, Any]] = []
    cap6_pool_size = 0
    cap6_extended_filtered_count = 0
    cap6_cooldown_skipped_count = 0
    leadership_cap6_pool_size = 0
    if scored_overflow:
        scored_overflow.sort(key=lambda item: item[0])
        _, top_sym, top_q, top_feats, top_sc = scored_overflow[0]
        regime_challenger = _serialize_candidate(top_sym, top_q, top_feats, top_sc)

        # Deterministic same-budget hourly rotation benchmark over the exact same overflow pool.
        by_sym = sorted(scored_overflow, key=lambda item: item[1])
        rot_idx = int(reference_at.timestamp() // 3600) % len(by_sym)
        _, rot_sym, rot_q, rot_feats, rot_sc = by_sym[rot_idx]
        rotation_control = _serialize_candidate(rot_sym, rot_q, rot_feats, rot_sc)

        # Prospective pre-extension-capped (`abs_6h_pct <= 6.0%`) challenger arm so replacement
        # picks are measured prospectively on the actual overflow pool rather than post-hoc filtered.
        cap6_eligible = [
            item for item in scored_overflow if item[3]["abs_6h_pct"] <= CAP6_MAX_ABS_6H_PCT
        ]
        cap6_pool_size = len(cap6_eligible)
        cap6_extended_filtered_count = len(scored_overflow) - cap6_pool_size
        if cap6_eligible:
            cap6_top_candidates = [
                _serialize_candidate(sym, q, feats, sc)
                for _, sym, q, feats, sc in cap6_eligible[:CAP6_TOP_CANDIDATES_LIMIT]
            ]
            by_sym_cap6 = sorted(cap6_eligible, key=lambda item: item[1])
            rot_cap6_idx = int(reference_at.timestamp() // 3600) % len(by_sym_cap6)
            _, rc_sym, rc_q, rc_feats, rc_sc = by_sym_cap6[rot_cap6_idx]
            rotation_control_cap6 = _serialize_candidate(rc_sym, rc_q, rc_feats, rc_sc)
            for cand_dict in cap6_top_candidates:
                if cand_dict["symbol"] in cap6_cooldown_symbols:
                    cap6_cooldown_skipped_count += 1
                    continue
                regime_challenger_cap6 = {
                    **cand_dict,
                    "replaces_uncapped_pick": cand_dict["symbol"] != top_sym,
                    "uncapped_pick_symbol": top_sym,
                    "uncapped_pick_abs_6h_pct": float(top_feats["abs_6h_pct"]),
                    "cooldown_hours": CAP6_REPEAT_COOLDOWN_HOURS,
                    "cooldown_skipped_count": cap6_cooldown_skipped_count,
                    "cap6_max_abs_6h_pct": float(CAP6_MAX_ABS_6H_PCT),
                }
                break

    if leadership_overflow:
        leadership_overflow.sort(key=lambda item: item[0])
        lead_cap6_eligible = [
            item for item in leadership_overflow if item[3]["abs_6h_pct"] <= CAP6_MAX_ABS_6H_PCT
        ]
        leadership_cap6_pool_size = len(lead_cap6_eligible)
        if lead_cap6_eligible:
            leadership_cap6_top_candidates = [
                _serialize_candidate(sym, q, feats, sc)
                for _, sym, q, feats, sc in lead_cap6_eligible[:CAP6_TOP_CANDIDATES_LIMIT]
            ]
            cap6_sym = regime_challenger_cap6["symbol"] if isinstance(regime_challenger_cap6, dict) else None
            lead_cd_skipped = 0
            for cand_dict in leadership_cap6_top_candidates:
                if cand_dict["symbol"] in cap6_cooldown_symbols:
                    lead_cd_skipped += 1
                    continue
                leadership_challenger_cap6 = {
                    **cand_dict,
                    "replaces_cap6_pick": bool(cap6_sym and cand_dict["symbol"] != cap6_sym),
                    "cap6_pick_symbol": cap6_sym,
                    "cooldown_hours": CAP6_REPEAT_COOLDOWN_HOURS,
                    "cooldown_skipped_count": lead_cd_skipped,
                    "cap6_max_abs_6h_pct": float(CAP6_MAX_ABS_6H_PCT),
                    "requires_positive_abs_in_btc_weak": True,
                }
                break

    tail_info: dict[str, Any] | None = None
    if discretionary_tail is not None:
        tq = quotes_by_symbol.get(discretionary_tail)
        t_feats = compute_closed_1h_regime_features(
            candle_cache_1h.get(discretionary_tail) or (),
            btc_6h_return_pct=btc_6h,
            reference_at=reference_at,
            btc_candles_1h=btc_candles_1h,
        )
        tail_info = {
            "symbol": discretionary_tail,
            "qualified_live": discretionary_tail in published_symbols,
            "qualification_status": "qualified" if discretionary_tail in published_symbols else "unknown",
            "rs6_pp": float(t_feats["rs6_pp"]) if t_feats else None,
            "rs6_pos_bars_6h": int(t_feats["rs6_pos_bars_6h"]) if t_feats else None,
            "abs_6h_pct": float(t_feats["abs_6h_pct"]) if t_feats else None,
            "turnover_accel": float(t_feats["turnover_accel"]) if t_feats else None,
            "quote_volume_24h": float(tq.quote_volume_24h) if tq is not None else None,
        }

    return {
        "publication_enabled": False,
        "zero_live_admission_impact": True,
        "evaluated_at": reference_at.isoformat(),
        "btc_6h_return_pct": float(btc_6h),
        "btc_regime": regime,
        "probe_limit": probe_limit,
        "probes_used": len(stage2_probe_symbols),
        "saturated": saturated,
        "overflow_pool_size": len(scored_overflow),
        "discretionary_tail": tail_info,
        "regime_challenger": regime_challenger,
        "rotation_control": rotation_control,
        "regime_challenger_cap6": regime_challenger_cap6,
        "rotation_control_cap6": rotation_control_cap6,
        "leadership_challenger_cap6": leadership_challenger_cap6,
        "cap6_pool_size": cap6_pool_size,
        "cap6_extended_filtered_count": cap6_extended_filtered_count,
        "cap6_cooldown_skipped_count": cap6_cooldown_skipped_count,
        "cap6_top_candidates": cap6_top_candidates,
        "leadership_cap6_pool_size": leadership_cap6_pool_size,
        "leadership_cap6_top_candidates": leadership_cap6_top_candidates,
        "btc_weak_neg_abs_filtered_count": btc_weak_neg_abs_filtered_count,
    }

