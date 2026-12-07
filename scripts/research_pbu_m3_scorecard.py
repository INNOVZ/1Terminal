"""Offline M3a / M3b / M3c prospective audit scorecard for the PBU short engine.

Reads a PBU SQLite ledger (--db) or saved /api/screener/pbu-watch snapshot (--pbu-json),
optionally paired with a local scan archive (--archive) for M3b first-quote Radar replay.
Runs strictly offline with no network access and never modifies live state or Radar policy.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from statistics import mean, median
from typing import Any

from algotrader.domain.post_blowoff_unwind_watch import (
    DEFAULT_PBU_POLICY,
    PBU_BREADTH_CHALLENGER_CAPS_PCT,
    PBU_CLOSED_4H_EMA50_FORMULA_SPEC,
    PBU_EMA20_DIST_CAP_SHADOW_PCT,
    PBU_EMA20_DIST_FORMULA_SPEC,
    PBU_NET_PUMP_FORMULA_SPEC,
    PBU_NET_PUMP_VS_72H_OPEN_MIN_PCT,
    PBU_PARTIAL_25R_COMPLETE_STATES,
    PBU_PEAK_VS_98H_HIGH_MIN_RATIO,
    compute_pbu_conviction_score_raw_fields,
    has_verified_pbu_net_pump,
    has_verified_pbu_prior_pump,
    passes_pbu_breadth_cap,
    passes_pbu_ema20_distance_cap,
)
from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore
from algotrader.infrastructure.scan_archive import LocalScanArchive
from scripts.research_pbu_handoff_replay import replay as replay_handoff
from scripts.research_verified_replay import offline, read_json

SCHEMA_VERSION = "pbu-m3-scorecard-v1"
M3A_MIN_PAIRED = 30
M3A_MIN_WR_PCT = 60.0
M3A_MIN_PF = 1.75
M3B_TARGET_COVERAGE_PCT = 90.0
M3B_CONTROL_MIN_RR = Decimal("1.50")
M3B_CHALLENGER_MIN_RR = Decimal("1.25")
M3C_MIN_STOPS_AND_WINNERS = 5

EXIT_ARM_FIELDS: tuple[tuple[str, str], ...] = (
    ("baseline", "realized_r"),
    ("be_075r", "be_simulated_r"),
    ("partial50_t1_be", "partial_t1_be_simulated_r"),
    ("partial33_t1_075r_be", "partial_t1_075r_be_simulated_r"),
)

DERIVATIVE_METRICS: tuple[str, ...] = (
    "funding_rate",
    "open_interest_change_1h",
    "open_interest_change_4h",
    "open_interest_change_24h",
    "taker_buy_sell_ratio_1h",
    "taker_buy_sell_ratio_4h",
)

RESOLVED_STATUSES = frozenset({"target_reached", "stop_breached", "expired_24h", "invalidated"})


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _as_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except Exception:
        return None
    return parsed if parsed.is_finite() else None


def _is_verified_rs6_below_3(ep: Mapping[str, Any]) -> bool:
    rs6 = _as_float(ep.get("rel_ret_6h_vs_btc"))
    return rs6 is not None and rs6 < 3.0


def _is_tier_a_blowoff(ep: Mapping[str, Any]) -> bool:
    return (
        ep.get("conviction_tier") == "tier_a"
        and has_verified_pbu_prior_pump(ep.get("pre_peak_pump_pct"))
        and _is_verified_rs6_below_3(ep)
    )


def _is_tier_b_blowoff(ep: Mapping[str, Any]) -> bool:
    return (
        ep.get("conviction_tier") == "tier_b"
        and has_verified_pbu_prior_pump(ep.get("pre_peak_pump_pct"))
        and _is_verified_rs6_below_3(ep)
    )


def _raw_score(ep: Mapping[str, Any]) -> int:
    stored = ep.get("conviction_score_raw")
    if isinstance(stored, int) and not isinstance(stored, bool):
        return stored
    raw_hours = ep.get("hours_since_peak")
    hours_since_peak = int(float(raw_hours)) if _as_float(raw_hours) is not None else -1
    risk_frac = _as_decimal(ep.get("risk_fraction"))
    if risk_frac is None:
        risk_pct = _as_decimal(ep.get("risk_pct"))
        risk_frac = (risk_pct / Decimal("100")) if risk_pct is not None else Decimal("0")
    return compute_pbu_conviction_score_raw_fields(
        conviction_tier=str(ep.get("conviction_tier") or ""),
        pre_peak_pump_pct=_as_decimal(ep.get("pre_peak_pump_pct")),
        rel_ret_6h_vs_btc=_as_decimal(ep.get("rel_ret_6h_vs_btc")),
        hours_since_peak=hours_since_peak,
        rsi_1h=_as_decimal(ep.get("rsi_1h")),
        risk_fraction=risk_frac,
    )


def _resolved_sort_key(
    ep: Mapping[str, Any],
    *,
    resolved_at_field: str = "resolved_at",
) -> tuple[str, str, str]:
    return (
        str(ep.get(resolved_at_field) or ep.get("resolved_at") or ""),
        str(ep.get("enrolled_at") or ""),
        str(ep.get("episode_id") or ""),
    )


def _summarize_exit_series(
    episodes: Sequence[Mapping[str, Any]],
    field: str,
    *,
    resolved_at_field: str = "resolved_at",
) -> dict[str, Any]:
    ordered = sorted(episodes, key=lambda ep: _resolved_sort_key(ep, resolved_at_field=resolved_at_field))
    values = [val for ep in ordered if (val := _as_float(ep.get(field))) is not None]
    n = len(values)
    if n == 0:
        return {
            "measured_count": 0,
            "positive_resolved": 0,
            "breakeven_resolved": 0,
            "negative_resolved": 0,
            "wr_pct": None,
            "net_r": 0.0,
            "mean_r": None,
            "pf": None,
            "exit_ordered_max_dd": 0.0,
            "r_over_dd": None,
        }
    pos = sum(1 for v in values if v > 0)
    be = sum(1 for v in values if v == 0)
    neg = sum(1 for v in values if v < 0)
    gross_profit = sum(v for v in values if v > 0)
    gross_loss = abs(sum(v for v in values if v < 0))
    net_r = sum(values)
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for v in values:
        equity += v
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd
    pf = round(gross_profit / gross_loss, 3) if gross_loss > 0 else None
    r_over_dd = round(net_r / max_dd, 3) if max_dd > 0 else None
    return {
        "measured_count": n,
        "positive_resolved": pos,
        "breakeven_resolved": be,
        "negative_resolved": neg,
        "wr_pct": round(pos / n * 100.0, 1),
        "net_r": round(net_r, 3),
        "mean_r": round(net_r / n, 3),
        "pf": pf,
        "exit_ordered_max_dd": round(max_dd, 3),
        "r_over_dd": r_over_dd,
    }


def _episode_state(ep: Mapping[str, Any]) -> str:
    return str(ep.get("state") or ep.get("status") or "")


def _summarize_cohort_m3a(episodes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    resolved = [ep for ep in episodes if _episode_state(ep) in RESOLVED_STATUSES]
    active_count = len(episodes) - len(resolved)
    all_arms = {arm: _summarize_exit_series(resolved, field) for arm, field in EXIT_ARM_FIELDS}
    paired = [
        ep
        for ep in resolved
        if all(_as_float(ep.get(field)) is not None for _, field in EXIT_ARM_FIELDS)
    ]
    paired_arms = {arm: _summarize_exit_series(paired, field) for arm, field in EXIT_ARM_FIELDS}
    return {
        "total_episodes": len(episodes),
        "active_count": active_count,
        "resolved_count": len(resolved),
        "all_measured_arms": all_arms,
        "paired_measured_count": len(paired),
        "paired_episode_ids": [str(ep.get("episode_id") or "") for ep in sorted(paired, key=_resolved_sort_key)],
        "paired_arms": paired_arms,
    }


def _is_complete_25r_episode(ep: Mapping[str, Any]) -> bool:
    return (
        str(ep.get("partial_t1_075r_t2_25r_state") or "") in PBU_PARTIAL_25R_COMPLETE_STATES
        and _as_float(ep.get("partial_t1_075r_t2_25r_be_simulated_r")) is not None
    )


def _summarize_challenger_25r_exit(episodes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Read-only paired comparison of 24h / 33%@0.75R+BE -> 2.5R strictly on complete-path episodes."""
    resolved = [ep for ep in episodes if _episode_state(ep) in RESOLVED_STATUSES]
    complete = [ep for ep in resolved if _is_complete_25r_episode(ep)]
    paired = [
        ep
        for ep in complete
        if _as_float(ep.get("realized_r")) is not None
        and _as_float(ep.get("partial_t1_075r_be_simulated_r")) is not None
    ]
    return {
        "arm": "partial33_t1_075r_be_t2_25r",
        "horizon_hours": 24,
        "target_r": 2.5,
        "read_only": True,
        "resolved_cohort_count": len(resolved),
        "complete_path_count": len(complete),
        "pending_runner_count": sum(
            1 for ep in resolved if ep.get("partial_t1_075r_t2_25r_state") == "pending"
        ),
        "incomplete_path_count": sum(
            1 for ep in resolved if ep.get("partial_t1_075r_t2_25r_state") == "incomplete"
        ),
        "untracked_legacy_count": sum(
            1 for ep in resolved if ep.get("partial_t1_075r_t2_25r_state") is None
        ),
        "paired_complete_count": len(paired),
        "paired_episode_ids": [str(ep.get("episode_id") or "") for ep in sorted(paired, key=_resolved_sort_key)],
        "paired_arms": {
            "baseline": _summarize_exit_series(paired, "realized_r"),
            "partial33_t1_075r_be": _summarize_exit_series(paired, "partial_t1_075r_be_simulated_r"),
            "partial33_t1_075r_be_t2_25r": _summarize_exit_series(
                paired,
                "partial_t1_075r_t2_25r_be_simulated_r",
                resolved_at_field="partial_t1_075r_t2_25r_resolved_at",
            ),
        },
    }


def _summarize_breadth_challenger(episodes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Read-only comparison of 50% / 55% / 65% breadth caps on identical recorded decisions."""
    recorded = [
        ep for ep in episodes if _as_float(ep.get("enrollment_market_breadth_24h_pct")) is not None
    ]
    le_50 = [
        ep
        for ep in recorded
        if passes_pbu_breadth_cap(ep.get("enrollment_market_breadth_24h_pct"), max_pct=Decimal("50.0"))
        is True
    ]
    le_55 = [
        ep
        for ep in recorded
        if passes_pbu_breadth_cap(ep.get("enrollment_market_breadth_24h_pct"), max_pct=Decimal("55.0"))
        is True
    ]
    le_65 = [
        ep
        for ep in recorded
        if passes_pbu_breadth_cap(ep.get("enrollment_market_breadth_24h_pct"), max_pct=Decimal("65.0"))
        is True
    ]
    slice_50_to_65 = [
        ep
        for ep in recorded
        if passes_pbu_breadth_cap(ep.get("enrollment_market_breadth_24h_pct"), max_pct=Decimal("50.0"))
        is False
        and passes_pbu_breadth_cap(ep.get("enrollment_market_breadth_24h_pct"), max_pct=Decimal("65.0"))
        is True
    ]
    return {
        "read_only": True,
        "challenger_caps_pct": [float(c) for c in PBU_BREADTH_CHALLENGER_CAPS_PCT],
        "recorded_tier_a_count": len(recorded),
        "untracked_legacy_tier_a_count": len(episodes) - len(recorded),
        "breadth_le_50": _summarize_cohort_m3a(le_50),
        "breadth_le_55": _summarize_cohort_m3a(le_55),
        "breadth_le_65": _summarize_cohort_m3a(le_65),
        "breadth_50_to_65_excluded_slice": _summarize_cohort_m3a(slice_50_to_65),
    }


def _summarize_closed_4h_ema50_challenger(episodes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Read-only secondary shadow feature: standalone and incremental lift over EMA20<=6% cap."""
    below = [ep for ep in episodes if ep.get("below_closed_4h_ema50") is True]
    above = [ep for ep in episodes if ep.get("below_closed_4h_ema50") is False]
    missing_reasons = Counter(
        str(ep["closed_4h_ema50_missing_reason"])
        for ep in episodes
        if ep.get("below_closed_4h_ema50") is None and ep.get("closed_4h_ema50_missing_reason")
    )
    ema20_le_6 = [
        ep for ep in episodes if passes_pbu_ema20_distance_cap(ep.get("dist_below_1h_ema20_pct")) is True
    ]
    ema20_le_6_below_4h = [ep for ep in ema20_le_6 if ep.get("below_closed_4h_ema50") is True]
    ema20_le_6_above_4h = [ep for ep in ema20_le_6 if ep.get("below_closed_4h_ema50") is False]
    return {
        "read_only": True,
        "formula_spec": PBU_CLOSED_4H_EMA50_FORMULA_SPEC,
        "recorded_tier_a_count": len(below) + len(above),
        "untracked_legacy_tier_a_count": len(episodes) - (len(below) + len(above)) - sum(missing_reasons.values()),
        "missing_reason_counts": dict(sorted(missing_reasons.items())),
        "standalone": {
            "below_closed_4h_ema50": _summarize_cohort_m3a(below),
            "above_or_eq_closed_4h_ema50": _summarize_cohort_m3a(above),
        },
        "incremental_over_ema20_dist_le_6": {
            "ema20_le_6_and_below_4h_ema50": _summarize_cohort_m3a(ema20_le_6_below_4h),
            "ema20_le_6_and_above_or_eq_4h_ema50": _summarize_cohort_m3a(ema20_le_6_above_4h),
        },
    }


def _summarize_net_pump_challenger(episodes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Read-only dead-cat-bounce filter study: true net 72h pump (>=15%) & 98h peak ratio (>=0.90)."""
    net_ge_15 = [
        ep
        for ep in episodes
        if has_verified_pbu_net_pump(ep.get("net_pump_vs_72h_open_pct")) is True
    ]
    net_lt_15 = [
        ep
        for ep in episodes
        if has_verified_pbu_net_pump(ep.get("net_pump_vs_72h_open_pct")) is False
    ]
    peak98_ge_90 = [
        ep
        for ep in episodes
        if (ratio := _as_float(ep.get("peak_vs_98h_high_ratio"))) is not None
        and ratio >= float(PBU_PEAK_VS_98H_HIGH_MIN_RATIO)
    ]
    net_ge_15_and_ema20_le_6 = [
        ep
        for ep in net_ge_15
        if passes_pbu_ema20_distance_cap(ep.get("dist_below_1h_ema20_pct")) is True
    ]
    recorded = len(net_ge_15) + len(net_lt_15)
    return {
        "read_only": True,
        "formula_spec": PBU_NET_PUMP_FORMULA_SPEC,
        "min_net_pump_vs_72h_open_pct": float(PBU_NET_PUMP_VS_72H_OPEN_MIN_PCT),
        "min_peak_vs_98h_high_ratio": float(PBU_PEAK_VS_98H_HIGH_MIN_RATIO),
        "recorded_tier_a_count": recorded,
        "untracked_legacy_tier_a_count": len(episodes) - recorded,
        "tier_a_net_pump_ge_15": _summarize_cohort_m3a(net_ge_15),
        "tier_a_net_pump_lt_15_dcb": _summarize_cohort_m3a(net_lt_15),
        "tier_a_peak_vs_98h_ge_090": _summarize_cohort_m3a(peak98_ge_90),
        "tier_a_net_pump_ge_15_and_ema20_le_6": _summarize_cohort_m3a(net_ge_15_and_ema20_le_6),
    }


def _evaluate_m3a(episodes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    tier_a = [ep for ep in episodes if _is_tier_a_blowoff(ep)]
    tier_b = [ep for ep in episodes if _is_tier_b_blowoff(ep)]
    score_ge_75 = [ep for ep in episodes if _raw_score(ep) >= 75]
    rvol_lt_12 = [
        ep for ep in tier_a
        if (rvol := _as_float(ep.get("breakdown_rvol_12h"))) is not None and rvol < 1.2
    ]
    macd_lt_0 = [
        ep for ep in tier_a
        if (macd_h := _as_float(ep.get("macd_hist_1h"))) is not None and macd_h < 0.0
    ]
    ema20_dist_le_6 = [
        ep for ep in tier_a
        if passes_pbu_ema20_distance_cap(ep.get("dist_below_1h_ema20_pct")) is True
    ]
    ema20_dist_gt_6 = [
        ep for ep in tier_a
        if passes_pbu_ema20_distance_cap(ep.get("dist_below_1h_ema20_pct")) is False
    ]

    primary = _summarize_cohort_m3a(tier_a)
    paired_n = primary["paired_measured_count"]
    passing_arms: list[str] = []
    if paired_n >= M3A_MIN_PAIRED:
        for arm, stats in primary["paired_arms"].items():
            wr = stats["wr_pct"]
            pf = stats["pf"]
            if wr is not None and wr >= M3A_MIN_WR_PCT and pf is not None and pf >= M3A_MIN_PF:
                passing_arms.append(arm)

    recommended_arm: str | None = None
    if passing_arms:
        # Blueprint selection rule: lowest exit-ordered max DD among passing arms, breaking ties by higher net_r.
        recommended_arm = min(
            passing_arms,
            key=lambda arm: (
                primary["paired_arms"][arm]["exit_ordered_max_dd"],
                -primary["paired_arms"][arm]["net_r"],
            ),
        )

    gate_passed = paired_n >= M3A_MIN_PAIRED and recommended_arm is not None
    return {
        "thresholds": {
            "min_paired_episodes": M3A_MIN_PAIRED,
            "min_wr_pct": M3A_MIN_WR_PCT,
            "min_defined_pf": M3A_MIN_PF,
        },
        "primary_cohort": "tier_a_blowoff",
        "primary": primary,
        "remaining_paired_for_threshold": max(0, M3A_MIN_PAIRED - paired_n),
        "passing_arms": passing_arms,
        "recommended_arm": recommended_arm,
        "gate_passed": gate_passed,
        "status": "passed" if gate_passed else ("pending_sample" if paired_n < M3A_MIN_PAIRED else "failed_thresholds"),
        "challenger_25r_exit_read_only": _summarize_challenger_25r_exit(tier_a),
        "breadth_challenger_read_only": _summarize_breadth_challenger(tier_a),
        "closed_4h_ema50_challenger_read_only": _summarize_closed_4h_ema50_challenger(tier_a),
        "net_pump_challenger_read_only": _summarize_net_pump_challenger(tier_a),
        "ema20_dist_challenger_spec": {
            "formula_spec": PBU_EMA20_DIST_FORMULA_SPEC,
            "threshold_pct": float(PBU_EMA20_DIST_CAP_SHADOW_PCT),
            "recorded_tier_a_count": len(ema20_dist_le_6) + len(ema20_dist_gt_6),
            "untracked_legacy_tier_a_count": len(tier_a) - (len(ema20_dist_le_6) + len(ema20_dist_gt_6)),
        },
        "parallel_challengers_read_only": {
            "score_ge_75_raw": _summarize_cohort_m3a(score_ge_75),
            "tier_b_blowoff": _summarize_cohort_m3a(tier_b),
            "tier_a_rvol_12h_lt_1_2": _summarize_cohort_m3a(rvol_lt_12),
            "tier_a_macd_hist_1h_lt_0": _summarize_cohort_m3a(macd_lt_0),
            "tier_a_ema20_dist_le_6": _summarize_cohort_m3a(ema20_dist_le_6),
            "tier_a_ema20_dist_gt_6": _summarize_cohort_m3a(ema20_dist_gt_6),
        },
    }


def _summarize_metric_distribution(rows: Sequence[Mapping[str, Any]], key: str) -> dict[str, Any]:
    vals = [
        val
        for ep in rows
        if isinstance(ep.get("enrollment_derivatives"), Mapping)
        and (val := _as_float(ep["enrollment_derivatives"].get(key))) is not None
    ]
    if not vals:
        return {"count": 0, "median": None, "mean": None, "min": None, "max": None}
    return {
        "count": len(vals),
        "median": round(median(vals), 6),
        "mean": round(mean(vals), 6),
        "min": round(min(vals), 6),
        "max": round(max(vals), 6),
    }


def _summarize_m3c_scope(episodes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    resolved = [ep for ep in episodes if _episode_state(ep) in RESOLVED_STATUSES]
    with_deriv = [
        ep
        for ep in resolved
        if isinstance(ep.get("enrollment_derivatives"), Mapping)
        and any(_as_float(ep["enrollment_derivatives"].get(metric)) is not None for metric in DERIVATIVE_METRICS)
    ]
    missing_reasons: Counter[str] = Counter()
    for ep in resolved:
        ed = ep.get("enrollment_derivatives")
        if not isinstance(ed, Mapping):
            missing_reasons["not_recorded_pre_m1"] += 1
        elif ed.get("missing_reason"):
            missing_reasons[str(ed["missing_reason"])] += 1
        elif ed.get("degraded_telemetry"):
            missing_reasons["degraded_telemetry"] += 1

    stops = [ep for ep in with_deriv if _episode_state(ep) == "stop_breached"]
    winners = [ep for ep in with_deriv if (_as_float(ep.get("realized_r")) or 0.0) > 0.0]
    expiries_non_pos = [
        ep
        for ep in with_deriv
        if _episode_state(ep) == "expired_24h" and (_as_float(ep.get("realized_r")) or 0.0) <= 0.0
    ]

    def bucket_stats(group: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        return {
            "count": len(group),
            "episode_ids": [str(ep.get("episode_id") or "") for ep in group],
            "metrics": {metric: _summarize_metric_distribution(group, metric) for metric in DERIVATIVE_METRICS},
        }

    sufficient = len(stops) >= M3C_MIN_STOPS_AND_WINNERS and len(winners) >= M3C_MIN_STOPS_AND_WINNERS
    return {
        "resolved_total": len(resolved),
        "resolved_with_derivatives": len(with_deriv),
        "missing_reason_counts": dict(sorted(missing_reasons.items())),
        "stops": bucket_stats(stops),
        "positive_winners": bucket_stats(winners),
        "non_positive_expiries": bucket_stats(expiries_non_pos),
        "sample_status": "ready_for_review" if sufficient else "pending_sample",
        "min_required_per_side": M3C_MIN_STOPS_AND_WINNERS,
    }


def _evaluate_m3c(episodes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    tier_a = [ep for ep in episodes if _is_tier_a_blowoff(ep)]
    return {
        "all_resolved": _summarize_m3c_scope(episodes),
        "tier_a_blowoff": _summarize_m3c_scope(tier_a),
        "policy_note": "Observation-only squeeze comparison; never enable a derivatives veto without winner-retention & Net R review.",
    }


async def _evaluate_m3b(archive_dir: Path | None) -> dict[str, Any]:
    if archive_dir is None:
        return {
            "status": "archive_not_supplied",
            "gate_passed": False,
            "verified_supplemental_capture_present": False,
            "coverage_target_90pct_met": False,
        }
    archive = LocalScanArchive(archive_dir)
    control = await replay_handoff({}, archive, {}, entry_basis="rejection", min_net_rr=M3B_CONTROL_MIN_RR)
    challenger = await replay_handoff({}, archive, {}, entry_basis="rejection", min_net_rr=M3B_CHALLENGER_MIN_RR)

    def _compact(rep: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "min_net_rr": rep["min_net_rr"],
            "archive_scan_statuses": rep["archive_scan_statuses"],
            "captured_frames": rep["captured_frames"],
            "complete_radar_frames": rep["complete_radar_frames"],
            "unique_confirmed_pbu_signals": rep["unique_confirmed_pbu_signals"],
            "unique_signals_with_decision": rep["unique_signals_with_decision"],
            "unique_attempted_signals_without_decision": rep["unique_attempted_signals_without_decision"],
            "handoff_statuses": rep["handoff_statuses"],
            "derivatives_coverage": rep["derivatives_coverage"],
            "decision_ready_coverage": rep["decision_ready_coverage"],
            "archived_input_gap_attempt_counts": rep["archived_input_gap_attempt_counts"],
            "capacity_deferred_frame_checks": rep["capacity_deferred_frame_checks"],
        }

    ctrl = _compact(control)
    chal = _compact(challenger)
    dcov = ctrl["derivatives_coverage"]
    rcov = ctrl["decision_ready_coverage"]
    verified_pct = dcov.get("verified_coverage_pct")
    decision_pct = rcov.get("decision_ready_pct")
    supplemental_present = int(dcov.get("captured", 0)) > 0
    coverage_90_met = verified_pct is not None and verified_pct >= M3B_TARGET_COVERAGE_PCT
    decision_ready_met = decision_pct is not None and decision_pct >= M3B_TARGET_COVERAGE_PCT
    has_decisions = int(ctrl["unique_signals_with_decision"]) > 0
    gate_passed = supplemental_present and coverage_90_met and decision_ready_met and has_decisions
    return {
        "status": "passed" if gate_passed else "pending_evidence",
        "target_verified_coverage_pct": M3B_TARGET_COVERAGE_PCT,
        "verified_supplemental_capture_present": supplemental_present,
        "coverage_target_90pct_met": coverage_90_met,
        "decision_ready_target_90pct_met": decision_ready_met,
        "gate_passed": gate_passed,
        "control_1_50r": ctrl,
        "challenger_1_25r": chal,
    }


def load_episodes(
    *,
    db_path: Path | None = None,
    pbu_json_path: Path | None = None,
    policy_version: str | None = DEFAULT_PBU_POLICY.version,
) -> list[dict[str, Any]]:
    if (db_path is None) == (pbu_json_path is None):
        raise ValueError("Provide exactly one of --db or --pbu-json")
    raw: list[dict[str, Any]]
    if db_path is not None:
        store = PostBlowoffUnwindWatchStore(db_path)
        raw = [ep.as_dict() for ep in store.list_episodes(limit=10000)]
    else:
        assert pbu_json_path is not None
        payload = read_json(pbu_json_path)
        if isinstance(payload, dict) and ("active" in payload or "resolved" in payload):
            raw = [
                *(payload.get("active") or []),
                *(payload.get("resolved") or []),
            ]
        elif isinstance(payload, list):
            raw = list(payload)
        else:
            raise ValueError("Unsupported --pbu-json payload shape")
    seen: dict[str, dict[str, Any]] = {}
    for ep in raw:
        if policy_version and ep.get("policy_version") != policy_version:
            continue
        eid = str(ep.get("episode_id") or "")
        if eid:
            seen[eid] = ep
    return list(seen.values())


async def build_m3_scorecard(
    episodes: Sequence[Mapping[str, Any]],
    *,
    archive_dir: Path | None = None,
    policy_version: str | None = DEFAULT_PBU_POLICY.version,
) -> dict[str, Any]:
    m3a = _evaluate_m3a(episodes)
    m3b = await _evaluate_m3b(archive_dir)
    m3c = _evaluate_m3c(episodes)
    blockers: list[str] = []
    if not m3a["gate_passed"]:
        if m3a["remaining_paired_for_threshold"] > 0:
            blockers.append(
                f"M3a needs {m3a['remaining_paired_for_threshold']} more 4-arm paired tier_a_blowoff episodes"
            )
        else:
            blockers.append("M3a thresholds (WR >= 60%, defined PF >= 1.75) not met by any arm")
    if not m3b["gate_passed"]:
        if m3b["status"] == "archive_not_supplied":
            blockers.append("M3b archive not supplied")
        else:
            if not m3b["verified_supplemental_capture_present"]:
                blockers.append("M3b has zero verified supplemental derivatives captures")
            if not m3b["coverage_target_90pct_met"]:
                blockers.append("M3b verified derivatives coverage is below 90.0%")
            if not m3b.get("decision_ready_target_90pct_met"):
                blockers.append("M3b decision-ready input coverage is below 90.0%")
    return {
        "schema": SCHEMA_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "policy_version": policy_version or "all",
        "episode_count": len(episodes),
        "m3a_exit_selection": m3a,
        "m3b_first_quote_radar_replay": m3b,
        "m3c_derivatives_squeeze_study": m3c,
        "m4_promotion_gate": {
            "m4_promotion_ready": bool(m3a["gate_passed"] and m3b["gate_passed"]),
            "default_flag_state": "ATLAS_PBU_UNWIND_RADAR_ENABLED=false",
            "blockers": blockers,
        },
    }


async def _run_offline(
    episodes: Sequence[Mapping[str, Any]],
    *,
    archive_dir: Path | None,
    policy_version: str | None,
) -> dict[str, Any]:
    with offline():
        return await build_m3_scorecard(episodes, archive_dir=archive_dir, policy_version=policy_version)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--db", type=Path, help="Path to pbu_watch.db SQLite ledger")
    source.add_argument("--pbu-json", type=Path, help="Path to saved /api/screener/pbu-watch JSON snapshot")
    parser.add_argument("--archive", type=Path, help="Optional LocalScanArchive root for M3b replay")
    parser.add_argument(
        "--policy-version",
        default=DEFAULT_PBU_POLICY.version,
        help="Filter episodes to one policy version (default: current active policy)",
    )
    parser.add_argument("--all-versions", action="store_true", help="Include episodes across all policy versions")
    parser.add_argument("--output", type=Path, help="Optional JSON output path")
    args = parser.parse_args()

    policy_filter = None if args.all_versions else args.policy_version
    episodes = load_episodes(db_path=args.db, pbu_json_path=args.pbu_json, policy_version=policy_filter)
    report = asyncio.run(
        _run_offline(episodes, archive_dir=args.archive, policy_version=policy_filter)
    )
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
