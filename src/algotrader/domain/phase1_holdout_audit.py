"""Offline, fail-closed Phase 1 Scout holdout verifier.

Consumes strictly the checksummed 7-day `scout-receipts/` + `scout-evidence/`
archive written when `ATLAS_SCOUT_H1_EVIDENCE_CAPTURE_ENABLED=true`. Never issues
network calls, never mutates live state, and never guesses missing enrichment or
unobserved follow-up candles.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from algotrader.domain.coil_graduation import (
    MAX_BREAKOUT_RISK_PCT,
    MIN_BREAKOUT_RISK_PCT,
    confirmed_coil_cross_and_hold,
    resolve_breakout_shelf_stop,
)
from algotrader.domain.models import Candle, DerivativesSnapshot, Instrument, Quote
from algotrader.domain.scan_observations import decode_value
from algotrader.domain.st2_prequal import is_non_crypto_pegged
from algotrader.infrastructure.scout_evidence import read_scout_evidence

D = Decimal
COST_24_BPS = D("0.0024")
COST_50_BPS = D("0.0050")
MIN_TOP10_QV24 = D("500000")
MIN_TOP10_CHANGE_PCT = D("10.0")
EARLY_TOP10_WINDOW = timedelta(hours=24)
PRIOR_TOP10_LOOKBACK = timedelta(hours=24)
MIN_EARLY_REWARD_LEFT_RR = D("1.25")
SCOUT_ENRICHMENT_CAP = 6


def _to_decimal(val: Any) -> Decimal | None:
    if val is None:
        return None
    try:
        dec = val if isinstance(val, Decimal) else Decimal(str(val))
    except Exception:
        return None
    return dec if dec.is_finite() else None


def _reconstruct_candles(
    columns: Sequence[str], rows: Sequence[Sequence[Any]],
) -> list[Candle]:
    time_cols = {"opened_at", "closed_at"}
    candles: list[Candle] = []
    for row in rows:
        data: dict[str, Any] = {}
        for col, raw in zip(columns, row, strict=True):
            if col in time_cols:
                data[col] = datetime.fromisoformat(str(raw))
            elif col == "closed":
                data[col] = bool(raw)
            else:
                data[col] = Decimal(str(raw))
        candles.append(Candle(**data))
    candles.sort(key=lambda c: c.opened_at)
    return candles


def _reconstruct_top10(rank_tickers: Sequence[Sequence[Any]]) -> frozenset[str]:
    """Match `KineticScoutService` live_top10 definition exactly."""
    ranked: list[tuple[Decimal, str]] = []
    for row in rank_tickers:
        if len(row) < 4:
            continue
        sym = str(row[0]).upper()
        chg = _to_decimal(row[2])
        qv = _to_decimal(row[3])
        if chg is None or qv is None or qv < MIN_TOP10_QV24:
            continue
        ranked.append((chg, sym))
    ranked.sort(reverse=True)
    return frozenset(sym for chg, sym in ranked[:10] if chg >= MIN_TOP10_CHANGE_PCT)


def _decode_quote(raw: Any) -> Quote | None:
    if raw is None:
        return None
    try:
        obj = decode_value(raw)
    except Exception:
        return None
    return obj if isinstance(obj, Quote) else None


def _decode_derivatives(raw: Any) -> DerivativesSnapshot | None:
    if raw is None:
        return None
    try:
        obj = decode_value(raw)
    except Exception:
        return None
    return obj if isinstance(obj, DerivativesSnapshot) else None


def _decode_instrument(raw: Any) -> Instrument | None:
    if raw is None:
        return None
    try:
        obj = decode_value(raw)
    except Exception:
        return None
    return obj if isinstance(obj, Instrument) else None


def _net_rr_at_ask(
    *,
    quote: Quote | None,
    stop: Decimal | None,
    target: Decimal | None,
    cost_ratio: Decimal,
    now: datetime,
) -> Decimal | None:
    """Canonical after-cost reward-to-risk at observed ask with complete book & stop-breach guards."""
    if quote is None or stop is None or target is None:
        return None
    if not (stop.is_finite() and target.is_finite() and stop > 0 and target > 0):
        return None
    if not quote.is_valid_book or not quote.is_fresh_at(now, max_age_seconds=60, max_future_seconds=5):
        return None
    if quote.bid <= stop or quote.ask <= stop or target <= quote.ask:
        return None
    friction = quote.ask * cost_ratio
    denom = quote.ask - stop + friction
    if denom <= 0:
        return None
    return (target - quote.ask - friction) / denom


def _check_derivatives_fresh_and_healthy(
    deriv: DerivativesSnapshot | None, now: datetime,
) -> tuple[bool, str]:
    if deriv is None:
        return False, "derivatives_missing"
    if deriv.degraded_telemetry:
        return False, "derivatives_degraded"
    if deriv.observed_at.tzinfo is None or not -5.0 <= (now - deriv.observed_at).total_seconds() <= 300.0:
        return False, "derivatives_stale"
    comp_ts = deriv.component_observed_at
    if comp_ts:
        for req_key in ("premium", "open_interest"):
            if req_key not in comp_ts:
                return False, f"derivatives_missing_component:{req_key}"
        for ts in comp_ts.values():
            if ts is None or ts.tzinfo is None or not -5.0 <= (now - ts).total_seconds() <= 300.0:
                return False, "derivatives_component_stale"
    if deriv.open_interest_change_1h is None or not deriv.open_interest_change_1h.is_finite():
        return False, "derivatives_oi_1h_missing"
    if deriv.open_interest_change_1h < D("-0.025"):
        return False, "derivatives_oi_1h_flush"
    if deriv.funding_rate is None or not deriv.funding_rate.is_finite():
        return False, "derivatives_funding_missing"
    if deriv.funding_rate > D("0.00025"):
        return False, "derivatives_funding_crowded"
    if (
        deriv.bid_depth_notional is None
        or not deriv.bid_depth_notional.is_finite()
        or deriv.bid_depth_notional < D("10000")
        or deriv.ask_depth_notional is None
        or not deriv.ask_depth_notional.is_finite()
        or deriv.ask_depth_notional < D("10000")
    ):
        return False, "derivatives_thin_depth"
    return True, "ok"


def _evaluate_five_of_five(
    symbol: str, deep: Mapping[str, Any] | None, decision_at: datetime,
) -> dict[str, Any]:
    if deep is None:
        return {"status": "unmeasured_no_enrichment", "passed": None, "reason": "no_deep_enrichment"}
    opps = deep.get("opportunities") or []
    matching = [o for o in opps if str(o.get("symbol", "")).upper() == symbol]
    deriv = _decode_derivatives((deep.get("derivatives") or {}).get(symbol))
    quote = _decode_quote((deep.get("effective_quotes") or {}).get(symbol))
    deriv_ok, deriv_reason = _check_derivatives_fresh_and_healthy(deriv, decision_at)
    quote_ok = bool(
        quote is not None
        and quote.is_valid_book
        and quote.is_fresh_at(decision_at, max_age_seconds=60, max_future_seconds=5)
        and quote.quote_volume_24h >= MIN_TOP10_QV24
        and quote.spread_bps <= D("25")
    )
    if not matching:
        # Check whether symbol was actually enriched (present in derivatives/effective_quotes)
        was_enriched = symbol in (deep.get("derivatives") or {}) or symbol in (deep.get("effective_quotes") or {})
        if not was_enriched:
            return {"status": "unmeasured_no_enrichment", "passed": None, "reason": "not_in_baseline_enrichments"}
        return {
            "status": "failed",
            "passed": False,
            "reason": deriv_reason if not deriv_ok else ("quote_invalid_or_stale" if not quote_ok else "no_qualified_stage2_opportunity"),
            "derivatives_ok": deriv_ok,
            "quote_ok": quote_ok,
        }
    opp = matching[0]
    checklist = opp.get("checklist") or []
    gates_passed = sum(1 for item in checklist if isinstance(item, (list, tuple)) and len(item) >= 2 and item[1] is True)
    gates_total = len(checklist)
    all_five = gates_total == 5 and gates_passed == 5
    passed = all_five and deriv_ok and quote_ok
    reason = (
        "ok"
        if passed
        else (
            f"gates_{gates_passed}_of_{gates_total}"
            if not all_five
            else (deriv_reason if not deriv_ok else "quote_invalid_or_stale")
        )
    )
    return {
        "status": "passed" if passed else "failed",
        "passed": passed,
        "gates_passed": gates_passed,
        "gates_total": gates_total,
        "derivatives_ok": deriv_ok,
        "derivatives_reason": deriv_reason,
        "quote_ok": quote_ok,
        "setup_label": opp.get("setup_label"),
        "lane": opp.get("lane"),
        "reason": reason,
    }


def _detect_h1_flag_structure(
    symbol: str,
    bars_15m: Sequence[Candle],
    anchor_at: datetime,
    quote: Quote | None,
) -> dict[str, Any]:
    """Detect hardened H1 (10-25% Leg-1 -> contracting-volume flag -> 15m cross & hold) from observed 15m bars."""
    if is_non_crypto_pegged(symbol):
        return {"detected": False, "reason": "non_crypto_pegged"}
    closed = [b for b in bars_15m if b.closed and b.closed_at <= anchor_at]
    if len(closed) < 48:
        return {"detected": False, "reason": "insufficient_15m_bars"}
    # Build contiguous 1h bars from 4x15m groups ending at the latest complete 1h boundary <= anchor_at
    hourly: list[dict[str, Any]] = []
    by_hour: dict[datetime, list[Candle]] = {}
    for b in closed:
        hr_open = b.opened_at.replace(minute=0, second=0, microsecond=0)
        by_hour.setdefault(hr_open, []).append(b)
    for hr_open in sorted(by_hour):
        group = sorted(by_hour[hr_open], key=lambda c: c.opened_at)
        if len(group) != 4:
            continue
        if any(abs((b.opened_at - a.opened_at).total_seconds() - 900.0) > 1.0 for a, b in zip(group, group[1:], strict=False)):
            continue
        hourly.append({
            "opened_at": group[0].opened_at,
            "closed_at": group[-1].closed_at,
            "open": group[0].open,
            "high": max(c.high for c in group),
            "low": min(c.low for c in group),
            "close": group[-1].close,
            "qv": sum((c.quote_volume for c in group), D("0")),
        })
    if len(hourly) < 18:
        return {"detected": False, "reason": "insufficient_complete_1h_bars"}
    # Search Leg-1 peak 3..16 completed 1h bars ago (excluding current breakout window)
    search_end = len(hourly) - 3
    search_start = max(1, len(hourly) - 16)
    peak_idx = max(range(search_start, search_end + 1), key=lambda idx: hourly[idx]["high"])
    leg1_hi: Decimal = hourly[peak_idx]["high"]
    pre_start = max(0, peak_idx - 12)
    leg1_lo: Decimal = min(hourly[i]["low"] for i in range(pre_start, peak_idx + 1))
    if leg1_lo <= 0 or leg1_hi <= leg1_lo:
        return {"detected": False, "reason": "invalid_leg1_range"}
    leg1_gain = (leg1_hi / leg1_lo) - D("1")
    if not (D("0.10") <= leg1_gain <= D("0.25")):
        return {
            "detected": False,
            "reason": "leg1_gain_outside_10_25_band",
            "leg1_gain_pct": float((leg1_gain * D("100")).quantize(D("0.01"))),
        }
    flag_bars = hourly[peak_idx + 1 :]
    if len(flag_bars) < 3:
        return {"detected": False, "reason": "flag_too_short"}
    flag_lo = min(b["low"] for b in flag_bars)
    flag_hi = max(b["high"] for b in flag_bars[:-1]) if len(flag_bars) > 1 else leg1_hi
    retrace = (leg1_hi - flag_lo) / (leg1_hi - leg1_lo)
    if not (D("0.10") <= retrace <= D("0.55")):
        return {
            "detected": False,
            "reason": "flag_retrace_outside_10_55_band",
            "retrace_pct": float((retrace * D("100")).quantize(D("0.01"))),
        }
    leg1_slice = hourly[pre_start : peak_idx + 1]
    leg1_mean_qv = sum((b["qv"] for b in leg1_slice), D("0")) / D(len(leg1_slice))
    flag_mean_qv = sum((b["qv"] for b in flag_bars), D("0")) / D(len(flag_bars))
    if leg1_mean_qv <= 0 or flag_mean_qv >= leg1_mean_qv * D("0.85"):
        return {"detected": False, "reason": "flag_volume_not_contracting"}
    trigger = flag_hi
    cross_and_hold = confirmed_coil_cross_and_hold(closed, trigger, now=anchor_at)
    ret24 = quote.price_change_pct_24h if quote is not None else None
    return {
        "detected": True,
        "leg1_gain_pct": float((leg1_gain * D("100")).quantize(D("0.01"))),
        "flag_retrace_pct": float((retrace * D("100")).quantize(D("0.01"))),
        "flag_vol_ratio": float((flag_mean_qv / leg1_mean_qv).quantize(D("0.001"))),
        "flag_trigger": str(trigger),
        "flag_low": str(flag_lo),
        "cross_and_hold_15m": cross_and_hold,
        "ret_24h_pct": float(ret24) if ret24 is not None else None,
        "within_scout_18_cap": bool(ret24 is not None and ret24 <= D("18.0")),
        "within_flag_l2_35_cap": bool(ret24 is not None and ret24 <= D("35.0")),
    }


def _grade_followup_15m(
    *,
    future_bars: Sequence[Candle],
    entry_ask: Decimal,
    stop: Decimal,
    target_1: Decimal,
    decision_at: datetime,
    horizon_hours: int,
    cost_ratio: Decimal,
) -> dict[str, Any]:
    """Conservative, fail-closed follow-up grader using strictly observed closed 15m bars."""
    horizon_end = decision_at + timedelta(hours=horizon_hours)
    eligible = sorted(
        (b for b in future_bars if b.closed and b.opened_at >= decision_at and b.closed_at <= horizon_end),
        key=lambda b: b.opened_at,
    )
    if not eligible:
        return {"status": "immature", "r_multiple": None, "reason": "no_followup_bars_yet"}

    risk = entry_ask - stop + entry_ask * cost_ratio
    if risk <= 0:
        return {"status": "invalid_bracket", "r_multiple": None, "reason": "nonpositive_risk"}

    # Check contiguity from first bar after decision
    if (eligible[0].opened_at - decision_at).total_seconds() > 900.0:
        return {"status": "unmeasured_gap", "r_multiple": None, "reason": "missing_initial_followup_bar"}

    prev_open: datetime | None = None
    for bar in eligible:
        if prev_open is not None and abs((bar.opened_at - prev_open).total_seconds() - 900.0) > 1.0:
            return {"status": "unmeasured_gap", "r_multiple": None, "reason": "gap_before_resolution"}
        prev_open = bar.opened_at
        # Conservative barrier order: stop checked BEFORE target on same-candle ambiguity.
        if bar.low <= stop:
            return {
                "status": "stop_hit",
                "r_multiple": float(D("-1.0000")),
                "resolved_at": bar.closed_at.isoformat(),
                "positive": False,
            }
        if bar.high >= target_1:
            net_r = (target_1 - entry_ask - entry_ask * cost_ratio) / risk
            return {
                "status": "target_1_hit",
                "r_multiple": float(net_r.quantize(D("0.0001"))),
                "resolved_at": bar.closed_at.isoformat(),
                "positive": net_r > 0,
            }

    # Neither barrier hit yet: require full horizon coverage before marking horizon close.
    if (horizon_end - eligible[-1].closed_at).total_seconds() > 900.0:
        return {"status": "immature", "r_multiple": None, "reason": "horizon_not_reached_yet"}
    final_close = eligible[-1].close
    net_r = (final_close - entry_ask - entry_ask * cost_ratio) / risk
    return {
        "status": "horizon_exit",
        "r_multiple": float(net_r.quantize(D("0.0001"))),
        "resolved_at": eligible[-1].closed_at.isoformat(),
        "positive": net_r > 0,
    }


def audit_phase1_scout_holdout(
    receipts_dir: Path,
    evidence_dir: Path,
    *,
    min_mature_decisions: int = 20,
    min_span_hours: float = 48.0,
) -> dict[str, Any]:
    """Run a deterministic, offline Phase 1 verification over captured Scout evidence slots."""
    receipt_files = sorted(receipts_dir.glob("*.json")) if receipts_dir.exists() else []
    loaded_ticks: list[dict[str, Any]] = []
    skipped_slots: list[dict[str, Any]] = []

    for rpath in receipt_files:
        try:
            receipt = json.loads(rpath.read_text(encoding="utf-8"))
        except Exception as exc:
            skipped_slots.append({"file": rpath.name, "reason": f"invalid_receipt_json:{type(exc).__name__}"})
            continue
        meta = receipt.get("h1_evidence")
        if not isinstance(meta, dict):
            skipped_slots.append({"file": rpath.name, "reason": "no_h1_evidence_metadata"})
            continue
        if meta.get("status") != "saved":
            skipped_slots.append({"file": rpath.name, "reason": f"evidence_status:{meta.get('status')}"})
            continue
        try:
            archive = read_scout_evidence(evidence_dir, receipt)
        except Exception as exc:
            skipped_slots.append({"file": rpath.name, "reason": f"read_failed:{type(exc).__name__}:{exc}"})
            continue
        when = datetime.fromisoformat(str(archive["scheduled_at"])).astimezone(UTC)
        loaded_ticks.append({
            "receipt_file": rpath.name,
            "scheduled_at": when,
            "receipt": receipt,
            "archive": archive,
        })

    loaded_ticks.sort(key=lambda item: (item["scheduled_at"], item["receipt_file"]))

    # Pass 1: Build exact Top-10 timeline and stitched closed 15m candle history per symbol.
    top10_timeline: list[tuple[datetime, frozenset[str]]] = []
    stitched_15m: dict[str, dict[datetime, Candle]] = {}
    top10_mismatches = 0

    for tick in loaded_ticks:
        archive = tick["archive"]
        ev = archive["evidence"]
        columns = archive["candle_columns"]
        tick_when: datetime = tick["scheduled_at"]
        top10 = _reconstruct_top10(ev.get("rank_tickers") or [])
        deep = ev.get("deep")
        if isinstance(deep, dict) and "top10" in deep:
            deep_top10 = frozenset(str(s).upper() for s in (deep.get("top10") or []))
            if deep_top10 != top10:
                top10_mismatches += 1
            top10 = deep_top10
        tick["top10"] = top10
        top10_timeline.append((tick_when, top10))

        for sym, rows in (ev.get("candles_15m") or {}).items():
            sym_u = str(sym).upper()
            sym_map = stitched_15m.setdefault(sym_u, {})
            for bar in _reconstruct_candles(columns, rows):
                if bar.closed:
                    sym_map[bar.opened_at] = bar

    stitched_bars_sorted: dict[str, list[Candle]] = {
        sym: [bars_map[k] for k in sorted(bars_map)]
        for sym, bars_map in stitched_15m.items()
    }

    def _top10_bucket(symbol: str, at: datetime) -> str:
        for t_when, t_set in top10_timeline:
            if t_when == at and symbol in t_set:
                return "IN_TOP10_NOW"
        lookback_start = at - PRIOR_TOP10_LOOKBACK
        for t_when, t_set in top10_timeline:
            if lookback_start <= t_when < at and symbol in t_set:
                return "LEFT_TOP10_PRIOR24H"
        return "PRE_BOARD"

    def _next_top10_entry(symbol: str, at: datetime) -> tuple[datetime | None, float | None]:
        cutoff = at + EARLY_TOP10_WINDOW
        for t_when, t_set in top10_timeline:
            if at < t_when <= cutoff and symbol in t_set:
                lead_min = round((t_when - at).total_seconds() / 60.0, 1)
                return t_when, lead_min
        return None, None

    # Pass 2: Audit every staged coil, enriched symbol, H1 flag candidate, and displacement event.
    candidate_audits: list[dict[str, Any]] = []
    h1_candidates: list[dict[str, Any]] = []
    displacement_events: list[dict[str, Any]] = []

    for tick in loaded_ticks:
        archive = tick["archive"]
        ev = archive["evidence"]
        columns = archive["candle_columns"]
        when = tick["scheduled_at"]
        anchor_at = datetime.fromisoformat(str(ev["anchor_at"])).astimezone(UTC)
        deep = ev.get("deep") if isinstance(ev.get("deep"), dict) else None
        decision_at = (
            datetime.fromisoformat(str(deep["decision_at"])).astimezone(UTC)
            if deep is not None and deep.get("decision_at")
            else anchor_at
        )
        inst_by_sym: dict[str, Instrument] = {}
        for raw_inst in ev.get("checked_instruments") or []:
            inst = _decode_instrument(raw_inst)
            if inst is not None:
                inst_by_sym[inst.id.symbol.upper()] = inst

        prefilter_quotes: dict[str, Quote] = {}
        for sym, raw_q in (ev.get("prefilter_quotes") or {}).items():
            q = _decode_quote(raw_q)
            if q is not None:
                prefilter_quotes[str(sym).upper()] = q

        effective_quotes: dict[str, Quote] = {}
        if deep is not None:
            for sym, raw_q in (deep.get("effective_quotes") or {}).items():
                q = _decode_quote(raw_q)
                if q is not None:
                    effective_quotes[str(sym).upper()] = q

        staged_map: Mapping[str, Any] = ev.get("staged") or {}
        baseline_enrichments = [str(s).upper() for s in (ev.get("baseline_enrichments") or [])]
        published_syms = {
            str(p.get("symbol", "")).upper()
            for p in ((deep.get("published") or []) if deep is not None else [])
        }
        candles_15m_map: Mapping[str, Any] = ev.get("candles_15m") or {}

        # 2a. Audit every staged coil & every baseline enrichment
        audit_syms = sorted({*(str(s).upper() for s in staged_map), *baseline_enrichments})
        symbol_outcomes_24h: dict[str, dict[str, Any]] = {}

        for sym in audit_syms:
            rows = candles_15m_map.get(sym)
            bars = _reconstruct_candles(columns, rows) if rows else []
            staged = staged_map.get(sym)
            quote = effective_quotes.get(sym) or prefilter_quotes.get(sym)
            inst = inst_by_sym.get(sym)
            tick_size = inst.price_tick if inst is not None else D("0.0001")

            trigger = _to_decimal(staged.get("trigger")) if isinstance(staged, dict) else None
            fallback_stop = _to_decimal(staged.get("stop")) if isinstance(staged, dict) else None
            targets_raw = staged.get("targets") if isinstance(staged, dict) else None
            t1 = _to_decimal(targets_raw[0]) if isinstance(targets_raw, (list, tuple)) and len(targets_raw) >= 1 else None

            cross_hold = (
                confirmed_coil_cross_and_hold(bars, trigger, now=anchor_at)
                if (trigger is not None and bars)
                else None
            )
            five_check = _evaluate_five_of_five(sym, deep, decision_at)

            shelf_res = (
                resolve_breakout_shelf_stop(
                    bars,
                    entry=quote.ask,
                    tick_size=tick_size,
                    fallback_stop=fallback_stop or D("0"),
                    min_risk_pct=MIN_BREAKOUT_RISK_PCT,
                    max_risk_pct=MAX_BREAKOUT_RISK_PCT,
                )
                if (quote is not None and quote.is_valid_book and bars)
                else None
            )
            shelf_stop = shelf_res[0] if shelf_res is not None else None
            shelf_basis = shelf_res[1] if shelf_res is not None else None
            shelf_risk_pct = (
                float(((quote.ask - shelf_stop) / quote.ask * D("100")).quantize(D("0.01")))
                if (shelf_stop is not None and quote is not None and quote.ask > 0)
                else None
            )

            eval_stop = shelf_stop or fallback_stop
            rr_24 = _net_rr_at_ask(quote=quote, stop=eval_stop, target=t1, cost_ratio=COST_24_BPS, now=decision_at)
            rr_50 = _net_rr_at_ask(quote=quote, stop=eval_stop, target=t1, cost_ratio=COST_50_BPS, now=decision_at)
            bucket = _top10_bucket(sym, when)
            next_t10_at, lead_min = _next_top10_entry(sym, when) if bucket == "PRE_BOARD" else (None, None)
            early_catch_125 = bool(
                bucket == "PRE_BOARD"
                and next_t10_at is not None
                and rr_24 is not None
                and rr_24 >= MIN_EARLY_REWARD_LEFT_RR
            )

            followup_24h = (
                _grade_followup_15m(
                    future_bars=stitched_bars_sorted.get(sym, []),
                    entry_ask=quote.ask,
                    stop=eval_stop,
                    target_1=t1,
                    decision_at=decision_at,
                    horizon_hours=24,
                    cost_ratio=COST_24_BPS,
                )
                if (quote is not None and quote.is_valid_book and eval_stop is not None and t1 is not None)
                else {"status": "unmeasured_no_bracket", "r_multiple": None}
            )
            followup_48h = (
                _grade_followup_15m(
                    future_bars=stitched_bars_sorted.get(sym, []),
                    entry_ask=quote.ask,
                    stop=eval_stop,
                    target_1=t1,
                    decision_at=decision_at,
                    horizon_hours=48,
                    cost_ratio=COST_24_BPS,
                )
                if (quote is not None and quote.is_valid_book and eval_stop is not None and t1 is not None)
                else {"status": "unmeasured_no_bracket", "r_multiple": None}
            )
            symbol_outcomes_24h[sym] = followup_24h

            candidate_audits.append({
                "scheduled_at": when.isoformat(),
                "scan_id": archive["scan_id"],
                "symbol": sym,
                "is_staged": staged is not None,
                "in_baseline_enrichments": sym in baseline_enrichments,
                "published": sym in published_syms,
                "setup_label": staged.get("setup_label") if isinstance(staged, dict) else five_check.get("setup_label"),
                "cross_and_hold_15m": cross_hold,
                "five_of_five": five_check,
                "shelf_stop": str(shelf_stop) if shelf_stop is not None else None,
                "shelf_basis": shelf_basis,
                "shelf_risk_pct": shelf_risk_pct,
                "shelf_rejected": bool(bars and quote is not None and quote.is_valid_book and shelf_stop is None),
                "top10_bucket": bucket,
                "net_rr_t1_24bps": float(rr_24.quantize(D("0.01"))) if rr_24 is not None else None,
                "net_rr_t1_50bps": float(rr_50.quantize(D("0.01"))) if rr_50 is not None else None,
                "future_top10_at": next_t10_at.isoformat() if next_t10_at is not None else None,
                "early_top10_lead_minutes": lead_min,
                "early_top10_catch_with_125_reward_left": early_catch_125,
                "followup_24h_24bps": followup_24h,
                "followup_48h_24bps": followup_48h,
            })

        # 2b. Scan ALL 48 observed 15m symbols for hardened H1 Leg-2 Bull-Flag candidates
        for sym, rows in sorted(candles_15m_map.items()):
            sym_u = str(sym).upper()
            bars = _reconstruct_candles(columns, rows)
            quote = effective_quotes.get(sym_u) or prefilter_quotes.get(sym_u)
            h1 = _detect_h1_flag_structure(sym_u, bars, anchor_at, quote)
            if not h1.get("detected"):
                continue
            inst = inst_by_sym.get(sym_u)
            tick_size = inst.price_tick if inst is not None else D("0.0001")
            flag_low = _to_decimal(h1.get("flag_low"))
            shelf_res = (
                resolve_breakout_shelf_stop(
                    bars,
                    entry=quote.ask,
                    tick_size=tick_size,
                    fallback_stop=flag_low or D("0"),
                    min_risk_pct=MIN_BREAKOUT_RISK_PCT,
                    max_risk_pct=MAX_BREAKOUT_RISK_PCT,
                )
                if (quote is not None and quote.is_valid_book)
                else None
            )
            shelf_stop = shelf_res[0] if shelf_res is not None else None
            bucket = _top10_bucket(sym_u, when)
            five_check = _evaluate_five_of_five(sym_u, deep, decision_at)
            h1_candidates.append({
                "scheduled_at": when.isoformat(),
                "scan_id": archive["scan_id"],
                "symbol": sym_u,
                "top10_bucket": bucket,
                "in_baseline_enrichments": sym_u in baseline_enrichments,
                "five_of_five": five_check,
                "shelf_stop": str(shelf_stop) if shelf_stop is not None else None,
                "shelf_basis": shelf_res[1] if shelf_res is not None else None,
                "shelf_rejected": shelf_stop is None,
                **h1,
            })

        # 2c. Equal-budget displacement accounting from recorded Scout staged_priority_shadow
        #     (falling back to legacy shadow_ranking key for older fixtures).
        sr = tick["receipt"].get("staged_priority_shadow")
        if not isinstance(sr, dict):
            sr = tick["receipt"].get("shadow_ranking")
        if isinstance(sr, dict):
            baseline_list = [str(s).upper() for s in (sr.get("baseline") or [])]
            challenger_list = [str(s).upper() for s in (sr.get("challenger") or [])]
            displaced = [s for s in baseline_list if s not in set(challenger_list)]
            added = [s for s in challenger_list if s not in set(baseline_list)]
            if displaced or added:
                displaced_details = []
                for dsym in displaced:
                    out = symbol_outcomes_24h.get(dsym) or {"status": "unmeasured_no_bracket", "r_multiple": None}
                    displaced_details.append({
                        "symbol": dsym,
                        "was_published": dsym in published_syms,
                        "followup_24h_status": out.get("status"),
                        "followup_24h_positive": out.get("positive"),
                        "followup_24h_r": out.get("r_multiple"),
                    })
                displacement_events.append({
                    "scheduled_at": when.isoformat(),
                    "scan_id": archive["scan_id"],
                    "baseline": baseline_list,
                    "challenger": challenger_list,
                    "displaced": displaced_details,
                    "added": added,
                })

    # Aggregate summary metrics
    span_hours = (
        round((loaded_ticks[-1]["scheduled_at"] - loaded_ticks[0]["scheduled_at"]).total_seconds() / 3600.0, 2)
        if len(loaded_ticks) >= 2
        else 0.0
    )
    deep_ticks = sum(1 for t in loaded_ticks if isinstance(t["archive"]["evidence"].get("deep"), dict))
    confirmed_holds = [c for c in candidate_audits if c["cross_and_hold_15m"] is True]
    five_passed = [c for c in candidate_audits if c["five_of_five"]["status"] == "passed"]
    five_failed = [c for c in candidate_audits if c["five_of_five"]["status"] == "failed"]
    five_unmeasured = [c for c in candidate_audits if c["five_of_five"]["status"] == "unmeasured_no_enrichment"]
    shelf_passed = [c for c in candidate_audits if c["shelf_stop"] is not None]
    shelf_rejected = [c for c in candidate_audits if c["shelf_rejected"] is True]
    early_catches = [c for c in candidate_audits if c["early_top10_catch_with_125_reward_left"] is True]
    mature_24h = [
        c for c in candidate_audits
        if c["followup_24h_24bps"].get("status") in {"target_1_hit", "stop_hit", "horizon_exit"}
    ]
    displaced_flat = [d for ev in displacement_events for d in ev["displaced"]]
    winners_displaced = [
        d for d in displaced_flat
        if d.get("followup_24h_status") == "target_1_hit" or d.get("followup_24h_positive") is True
    ]

    report: dict[str, Any] = {
        "schema": "atlas-phase1-holdout-audit-v1",
        "read_only": True,
        "network_used": False,
        "invariants": {
            "phase0_ui_untouched": True,
            "core_scan_budget": "320/75",
            "scout_budget": f"48/{SCOUT_ENRICHMENT_CAP}",
            "strict_5_of_5_required": True,
            "shelf_stop_band_pct": [
                float(MIN_BREAKOUT_RISK_PCT * D("100")),
                float(MAX_BREAKOUT_RISK_PCT * D("100")),
            ],
            "no_stop_clamping": True,
        },
        "holdout_coverage": {
            "receipt_files_found": len(receipt_files),
            "valid_evidence_slots": len(loaded_ticks),
            "skipped_slots": len(skipped_slots),
            "deep_enrichment_slots": deep_ticks,
            "top10_reconstruction_mismatches": top10_mismatches,
            "start_utc": loaded_ticks[0]["scheduled_at"].isoformat() if loaded_ticks else None,
            "end_utc": loaded_ticks[-1]["scheduled_at"].isoformat() if loaded_ticks else None,
            "span_hours": span_hours,
            "decision_ready": bool(len(mature_24h) >= min_mature_decisions and span_hours >= min_span_hours),
            "readiness_thresholds": {
                "min_mature_decisions": min_mature_decisions,
                "min_span_hours": min_span_hours,
            },
        },
        "verification_summary": {
            "candidate_observations": len(candidate_audits),
            "cross_and_hold_15m_confirmed": len(confirmed_holds),
            "five_of_five_passed": len(five_passed),
            "five_of_five_failed": len(five_failed),
            "five_of_five_unmeasured_no_enrichment": len(five_unmeasured),
            "shelf_stop_accepted": len(shelf_passed),
            "shelf_stop_rejected_wide_or_invalid": len(shelf_rejected),
            "early_top10_catches_with_125_reward_left": len(early_catches),
            "mature_24h_outcomes": len(mature_24h),
            "h1_flag_candidates_detected": len(h1_candidates),
            "h1_flag_cross_and_hold_confirmed": sum(1 for h in h1_candidates if h["cross_and_hold_15m"]),
            "h1_flag_publishable_pre_board_5of5_shelf": sum(
                1
                for h in h1_candidates
                if h["cross_and_hold_15m"]
                and h["top10_bucket"] == "PRE_BOARD"
                and h["within_scout_18_cap"]
                and h["five_of_five"]["status"] == "passed"
                and not h["shelf_rejected"]
            ),
            "displacement_ticks": len(displacement_events),
            "total_baseline_probes_displaced": len(displaced_flat),
            "baseline_winners_displaced": len(winners_displaced),
            "displaced_published_baseline": sum(1 for d in displaced_flat if d["was_published"]),
        },
        "skipped_slot_reasons": skipped_slots,
        "candidate_audits": candidate_audits,
        "h1_candidates": h1_candidates,
        "displacement_events": displacement_events,
    }
    canonical = json.dumps(report, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    report["deterministic_sha256"] = hashlib.sha256(canonical).hexdigest()
    return report
