"""Pure domain evaluators for Atlas read-only shadow experiments.

Architectural guarantees:
- Strictly observational (`publication_enabled = False`): never mutates live 5/5 Radar
  admission, Watchlist eviction, Scout capacity budgets, or order execution.
- Production parity: `evaluate_momentum_emerging_g2_shadow` delegates directly to
  production `graduate_staged_episode_futures` and `publication_rejection_reasons` so
  every derivatives, pre-cross stop/T1, spread, shelf-stop, and publication guard matches
  live G2 identically.
- Immutable origin-lane attribution: every shadow receipt preserves immutable
  `origin_lane` (`ON_RADAR` or `WATCHLIST_COIL`) and tracks lifecycle route separately
  as `route_stage` (`DIRECT_RADAR`, `WATCHLIST_COIL`, `G2_GRADUATED`).
- Zero external I/O: consumes only already-fetched candles, quotes, and snapshots.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from algotrader.domain.auto_watchlist import AutoWatchEpisode, AutoWatchStatus
from algotrader.domain.coil_graduation import (
    confirmed_coil_cross_and_hold,
    graduate_staged_episode_futures,
)
from algotrader.domain.crypto_screener_models import CryptoOpportunity, SetupLabel
from algotrader.domain.models import Candle, DerivativesSnapshot, Direction, Quote
from algotrader.domain.screener_policy import publication_rejection_reasons

D = Decimal

# Frozen Dec 12–13 shadow protocol thresholds (observational only)
SPIKE_GUARD_MIN_RET1_PCT = 3.0
SPIKE_GUARD_RET1_SHARE_OF_RET6 = 0.80
DIAGNOSTIC_MIN_RS6_PP = 1.5
DIAGNOSTIC_MIN_VA6_RATIO = 1.0
CLIMAX_MIN_VA6_RATIO = 3.5
CLIMAX_MIN_CLOSE_POS_24H = 0.80
DEFAULT_ROUND_TRIP_COST_BPS = 24
_ME_SHADOW_FAMILIES = frozenset({SetupLabel.MOMENTUM_EMERGING_LONG})


def _candle_quote_volume(bar: Candle) -> float:
    qv = getattr(bar, "quote_volume", None)
    if qv is not None:
        val = float(qv)
        if val > 0.0:
            return val
    return float(bar.close) * float(bar.volume)


def compute_spike_and_climax_diagnostics(
    symbol_candles_1h: Sequence[Candle],
    btc_candles_1h: Sequence[Candle],
    *,
    reference_at: datetime,
) -> dict[str, Any]:
    """Compute 1h single-bar spike guard and separate RS6/VA6/climax diagnostics from closed 1h bars."""
    ref_utc = reference_at.astimezone(UTC)
    sym_closed = sorted(
        (c for c in symbol_candles_1h if c.closed and c.closed_at <= ref_utc),
        key=lambda c: c.opened_at,
    )
    btc_closed = sorted(
        (c for c in btc_candles_1h if c.closed and c.closed_at <= ref_utc),
        key=lambda c: c.opened_at,
    )
    if len(sym_closed) < 25 or len(btc_closed) < 7:
        return {
            "status": "insufficient_history",
            "symbol_bars": len(sym_closed),
            "btc_bars": len(btc_closed),
            "spike_guard_triggered": False,
            "rs6_below_1_5": False,
            "va6_below_1_0": False,
            "climax_churn_flagged": False,
        }

    sym_win = sym_closed[-25:]
    btc_win = btc_closed[-7:]
    one_hour = timedelta(hours=1)
    for i in range(1, len(sym_win)):
        if sym_win[i].opened_at - sym_win[i - 1].opened_at != one_hour:
            return {
                "status": "non_contiguous_history",
                "spike_guard_triggered": False,
                "rs6_below_1_5": False,
                "va6_below_1_0": False,
                "climax_churn_flagged": False,
            }
    for i in range(1, len(btc_win)):
        if btc_win[i].opened_at - btc_win[i - 1].opened_at != one_hour:
            return {
                "status": "non_contiguous_btc_history",
                "spike_guard_triggered": False,
                "rs6_below_1_5": False,
                "va6_below_1_0": False,
                "climax_churn_flagged": False,
            }

    c_now = float(sym_win[-1].close)
    c_prev1 = float(sym_win[-2].close)
    c_prev6 = float(sym_win[-7].close)
    c_prev24 = float(sym_win[-25].close)
    b_now = float(btc_win[-1].close)
    b_prev6 = float(btc_win[-7].close)
    if min(c_now, c_prev1, c_prev6, c_prev24, b_now, b_prev6) <= 0.0:
        return {
            "status": "invalid_prices",
            "spike_guard_triggered": False,
            "rs6_below_1_5": False,
            "va6_below_1_0": False,
            "climax_churn_flagged": False,
        }

    ret1_pct = (c_now / c_prev1 - 1.0) * 100.0
    ret6_pct = (c_now / c_prev6 - 1.0) * 100.0
    ret24_pct = (c_now / c_prev24 - 1.0) * 100.0
    btc_ret6_pct = (b_now / b_prev6 - 1.0) * 100.0
    rs6_pp = ret6_pct - btc_ret6_pct

    q6 = sum(_candle_quote_volume(b) for b in sym_win[-6:])
    q18 = sum(_candle_quote_volume(b) for b in sym_win[-24:-6])
    va6_ratio: float | None = (q6 * 3.0 / q18) if q18 > 0.0 else None

    hi24 = max(float(b.high) for b in sym_win[-24:])
    lo24 = min(float(b.low) for b in sym_win[-24:])
    close_pos_24h = (c_now - lo24) / (hi24 - lo24) if hi24 > lo24 else 0.5

    spike_triggered = ret1_pct >= SPIKE_GUARD_MIN_RET1_PCT and (
        ret6_pct <= 0.0 or ret1_pct >= SPIKE_GUARD_RET1_SHARE_OF_RET6 * ret6_pct
    )
    rs6_below = rs6_pp < DIAGNOSTIC_MIN_RS6_PP
    va6_below = va6_ratio is not None and va6_ratio < DIAGNOSTIC_MIN_VA6_RATIO
    climax_flagged = (
        va6_ratio is not None
        and va6_ratio >= CLIMAX_MIN_VA6_RATIO
        and close_pos_24h >= CLIMAX_MIN_CLOSE_POS_24H
    )

    return {
        "status": "ok",
        "last_closed_bar_at": sym_win[-1].closed_at.isoformat(),
        "ret1_pct": round(ret1_pct, 3),
        "ret6_pct": round(ret6_pct, 3),
        "ret24_pct": round(ret24_pct, 3),
        "btc_ret6_pct": round(btc_ret6_pct, 3),
        "rs6_pp": round(rs6_pp, 3),
        "va6_ratio": round(va6_ratio, 3) if va6_ratio is not None else None,
        "close_pos_24h": round(close_pos_24h, 4),
        "spike_guard_triggered": spike_triggered,
        "rs6_below_1_5": rs6_below,
        "va6_below_1_0": va6_below,
        "climax_churn_flagged": climax_flagged,
    }


def first_eligible_15m_open(published_at: datetime) -> datetime:
    """Return the exact first whole 15-minute bar open at or strictly after `published_at`."""
    pub_utc = published_at.astimezone(UTC)
    pub_sec = int(pub_utc.timestamp())
    rem = pub_sec % 900
    first_sec = pub_sec if (rem == 0 and pub_utc.microsecond == 0) else (pub_sec - rem + 900)
    return datetime.fromtimestamp(first_sec, tz=UTC)


def grade_paired_t2_runner(
    bars_15m: Sequence[Candle],
    *,
    published_at: datetime,
    stop_price: Decimal,
    target_1: Decimal,
    target_2: Decimal | None,
    horizon_hours: int = 24,
    cost_bps: int = DEFAULT_ROUND_TRIP_COST_BPS,
) -> dict[str, Any]:
    """Grade paired Full-T1 control vs. 50%-T1 / 50%-original-T2 runner on closed 15m bars.

    Protocol (matching `core-g2-runner-census-dec12`):
    - Entry MUST be the exact first whole closed 15m bar OPEN at or after `published_at`.
      Missing earlier candles fail closed (`missing_first_eligible_bar`).
    - Conservative stop-first handling on same-bar ambiguity; adverse stop gaps charged at open.
    - When T1 is hit, 50% closes at T1; starting on the NEXT closed 15m bar, the remaining 50%
      arms an entry-price stop (before costs) and original `target_2`.
    - Both legs pay proportional round-trip costs (`cost_bps`).
    """
    expected_first = first_eligible_15m_open(published_at)
    eligible = sorted(
        (b for b in bars_15m if b.closed and b.opened_at >= expected_first),
        key=lambda b: b.opened_at,
    )
    if not eligible:
        return {"status": "immature", "reason": "no_post_publication_bars"}
    if eligible[0].opened_at != expected_first:
        return {
            "status": "immature",
            "reason": "missing_first_eligible_bar",
            "expected_first_open": expected_first.isoformat(),
            "first_available_open": eligible[0].opened_at.isoformat(),
        }

    entry = float(eligible[0].open)
    sl = float(stop_price)
    t1 = float(target_1)
    t2 = float(target_2) if target_2 is not None and target_2 > target_1 else t1
    risk = entry - sl
    if entry <= 0.0 or risk <= 0.0 or t1 <= entry:
        return {"status": "invalid", "reason": "invalid_long_bracket_at_open"}

    cost_rate = float(cost_bps) / 10_000.0
    end_at = expected_first + timedelta(hours=horizon_hours)
    window = [b for b in eligible if b.opened_at < end_at]
    expected_bars = horizon_hours * 4

    def _net_r(exit_px: float) -> float:
        gross_ret = (exit_px - entry) / entry
        net_ret = gross_ret - cost_rate
        return net_ret * entry / risk

    step = timedelta(minutes=15)
    t1_bar_idx: int | None = None
    for idx, bar in enumerate(window):
        if idx > 0 and bar.opened_at - window[idx - 1].opened_at != step:
            return {"status": "immature", "reason": "candle_gap_before_resolution"}
        b_open = float(bar.open)
        b_high = float(bar.high)
        b_low = float(bar.low)
        if b_low <= sl:
            fill = min(b_open, sl)
            r_val = round(_net_r(fill), 4)
            return {
                "status": "measured",
                "entry_price": round(entry, 8),
                "first_bar_open_at": expected_first.isoformat(),
                "t1_reached": False,
                "outcome_full_t1": "stop_first",
                "outcome_t2_runner": "stop_first",
                "full_t1_r": r_val,
                "t2_runner_r": r_val,
                "delta_r": 0.0,
            }
        if b_high >= t1:
            t1_bar_idx = idx
            break

    if t1_bar_idx is None:
        if len(window) < expected_bars:
            return {"status": "immature", "reason": "horizon_not_matured"}
        close_px = float(window[-1].close)
        r_val = round(_net_r(close_px), 4)
        return {
            "status": "measured",
            "entry_price": round(entry, 8),
            "first_bar_open_at": expected_first.isoformat(),
            "t1_reached": False,
            "outcome_full_t1": "time_exit",
            "outcome_t2_runner": "time_exit",
            "full_t1_r": r_val,
            "t2_runner_r": r_val,
            "delta_r": 0.0,
        }

    t1_fill = t1
    full_t1_r = _net_r(t1_fill)

    runner_outcome: str | None = None
    runner_r: float | None = None
    for j in range(t1_bar_idx + 1, len(window)):
        if window[j].opened_at - window[j - 1].opened_at != step:
            return {"status": "immature", "reason": "candle_gap_during_runner"}
        b_open = float(window[j].open)
        b_high = float(window[j].high)
        b_low = float(window[j].low)
        if b_low <= entry:
            be_fill = min(b_open, entry)
            runner_r = _net_r(be_fill)
            runner_outcome = "runner_be_or_gap"
            break
        if b_high >= t2:
            runner_r = _net_r(t2)
            runner_outcome = "target_2"
            break

    if runner_r is None:
        if len(window) < expected_bars:
            return {
                "status": "immature",
                "reason": "runner_open_at_cutoff",
                "t1_reached": True,
                "full_t1_r": round(full_t1_r, 4),
            }
        runner_r = _net_r(float(window[-1].close))
        runner_outcome = "runner_time_exit"

    blended_r = 0.5 * full_t1_r + 0.5 * runner_r
    return {
        "status": "measured",
        "entry_price": round(entry, 8),
        "first_bar_open_at": expected_first.isoformat(),
        "t1_reached": True,
        "outcome_full_t1": "target_1",
        "outcome_t2_runner": runner_outcome,
        "full_t1_r": round(full_t1_r, 4),
        "t2_runner_r": round(blended_r, 4),
        "delta_r": round(blended_r - full_t1_r, 4),
    }


def _classify_g2_rejection(
    episode: AutoWatchEpisode,
    current: CryptoOpportunity | None,
    quote: Quote | None,
    bars_15m: Sequence[Candle],
    derivatives: DerivativesSnapshot | None,
    *,
    now: datetime,
    top_gainer_symbols: frozenset[str],
) -> str:
    """Return a specific diagnostic reason when production G2 rejects a shadow candidate."""
    if episode.setup_label != SetupLabel.MOMENTUM_EMERGING_LONG.value:
        return "not_momentum_emerging_long"
    if (
        episode.status is not AutoWatchStatus.WATCHLIST
        or episode.direction.lower() != "long"
        or episode.graduation_count >= 1
        or episode.expires_at <= now
    ):
        return "episode_not_eligible"
    if episode.symbol in top_gainer_symbols:
        return "already_top_gainer"
    if current is None:
        return "no_fresh_current_stage2_setup"
    if (
        current.evaluated_at.tzinfo is None
        or not 0 <= (now - current.evaluated_at).total_seconds() <= 60
        or current.direction is not Direction.LONG
        or current.setup_label is not SetupLabel.MOMENTUM_EMERGING_LONG
        or current.publication_lane != "WATCHLIST_COIL"
        or len(current.checklist) != 5
        or not all(item[1] is True for item in current.checklist)
    ):
        return "fresh_5_of_5_unverified"
    if (
        quote is None
        or not quote.is_valid_book
        or not quote.is_fresh_at(now, max_age_seconds=60, max_future_seconds=5)
        or quote.quote_volume_24h < D("500000")
        or quote.spread_bps > D("25")
    ):
        return "quote_invalid_or_stale"
    if (
        derivatives is None
        or derivatives.degraded_telemetry
        or derivatives.observed_at.tzinfo is None
        or not -5.0 <= (now - derivatives.observed_at).total_seconds() <= 300.0
        or derivatives.open_interest_change_1h is None
        or not derivatives.open_interest_change_1h.is_finite()
        or derivatives.open_interest_change_1h < D("-0.025")
        or derivatives.funding_rate is None
        or not derivatives.funding_rate.is_finite()
        or derivatives.funding_rate > D("0.00025")
        or derivatives.bid_depth_notional is None
        or not derivatives.bid_depth_notional.is_finite()
        or derivatives.bid_depth_notional < D("10000")
        or derivatives.ask_depth_notional is None
        or not derivatives.ask_depth_notional.is_finite()
        or derivatives.ask_depth_notional < D("10000")
    ):
        return "derivatives_missing_stale_or_crowded"
    closed_all = sorted((b for b in bars_15m if b.closed and b.closed_at <= now), key=lambda b: b.opened_at)
    post_pub = [b for b in closed_all if b.closed_at > episode.published_at]
    if not post_pub or (post_pub[0].opened_at - episode.published_at).total_seconds() > 900.0:
        return "incomplete_post_publication_bars"
    if any(b.low <= episode.stop_price or b.high >= episode.target_1 for b in post_pub):
        return "pre_cross_stop_or_t1_breached"
    if episode.trigger_price is None or not confirmed_coil_cross_and_hold(closed_all, episode.trigger_price, now=now):
        return "no_closed_15m_cross_and_hold"
    return "production_g2_bracket_or_shelf_rejected"


def evaluate_momentum_emerging_g2_shadow(
    episode: AutoWatchEpisode,
    current: CryptoOpportunity | None,
    quote: Quote | None,
    bars_15m: Sequence[Candle],
    derivatives: DerivativesSnapshot | None,
    *,
    now: datetime,
    top_gainer_symbols: frozenset[str] = frozenset(),
    coverage: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Evaluate a staged MOMENTUM_EMERGING_LONG episode using production G2's exact safety checks (shadow-only)."""
    ref_now = now.astimezone(UTC)
    base: dict[str, Any] = {
        "symbol": episode.symbol,
        "episode_id": episode.episode_id,
        "setup_label": episode.setup_label,
        "origin_lane": episode.effective_origin_lane,
        "evaluated_at": ref_now.isoformat(),
        "publication_enabled": False,
        "would_graduate": False,
        "blocked_reason": None,
        "coverage": dict(coverage) if coverage is not None else None,
    }
    if (
        episode.setup_label != SetupLabel.MOMENTUM_EMERGING_LONG.value
        or current is None
        or quote is None
    ):
        base["blocked_reason"] = _classify_g2_rejection(
            episode,
            current,
            quote,
            bars_15m,
            derivatives,
            now=ref_now,
            top_gainer_symbols=top_gainer_symbols,
        )
        return base

    grad_opp = graduate_staged_episode_futures(
        episode,
        current,
        quote,
        bars_15m,
        derivatives,
        now=ref_now,
        evidence=None,
        top_gainer_symbols=top_gainer_symbols,
        use_breakout_shelf_stop=True,
        include_recovery_family=False,
        allowed_families_override=_ME_SHADOW_FAMILIES,
    )
    if grad_opp is None:
        base["blocked_reason"] = _classify_g2_rejection(
            episode,
            current,
            quote,
            bars_15m,
            derivatives,
            now=ref_now,
            top_gainer_symbols=top_gainer_symbols,
        )
        return base

    rej = publication_rejection_reasons(
        grad_opp,
        top_gainer_symbols=top_gainer_symbols,
        quote=quote,
        reference_at=ref_now,
    )
    if rej:
        base["blocked_reason"] = f"publication_rejected:{','.join(sorted(rej))}"
        return base

    ev = grad_opp.coil_graduation_evidence
    entry_px = ev.entry_price if ev is not None else grad_opp.current_price
    shelf_stop = ev.breakout_stop if ev is not None else grad_opp.suggested_stop
    t1 = ev.target_1 if ev is not None else grad_opp.suggested_targets[0]
    t2 = ev.target_2 if ev is not None else grad_opp.suggested_targets[1]
    risk = entry_px - shelf_stop
    cost = entry_px * D("0.0024")
    net_rr_t1 = float(((t1 - entry_px - cost) / (risk + cost)).quantize(D("0.01"))) if risk > 0 else None
    net_rr_t2 = float(ev.net_rr_t2) if ev is not None else None

    base.update(
        {
            "would_graduate": True,
            "blocked_reason": None,
            "confirmed_at": ev.confirmed_at.isoformat() if ev is not None else ref_now.isoformat(),
            "frozen_trigger": float(ev.frozen_trigger) if ev is not None else float(episode.trigger_price or D("0")),
            "hypothetical_entry": float(entry_px),
            "shelf_stop": float(shelf_stop),
            "stop_anchor": ev.stop_anchor if ev is not None else "15m_breakout_shelf",
            "shelf_low": float(ev.shelf_low) if ev is not None else float(shelf_stop),
            "target_1": float(t1),
            "target_2": float(t2),
            "net_rr_t1": net_rr_t1,
            "net_rr_t2": net_rr_t2,
        }
    )
    return base


def build_post_eviction_requalification_receipt(
    prior_evicted: AutoWatchEpisode,
    fresh_candidate: Mapping[str, Any],
    *,
    now: datetime,
    scan_id: str,
    block_reason: str | None = None,
) -> dict[str, Any] | None:
    """Build a shadow receipt ONLY when a fresh, verified 5/5 long requalifies within 24h of a hard invalidation."""
    ref_now = now.astimezone(UTC)
    if prior_evicted.status is not AutoWatchStatus.HARD_INVALIDATED:
        return None
    if prior_evicted.direction.lower() != "long":
        return None
    resolved_at = prior_evicted.resolved_at or prior_evicted.last_checked_at
    if resolved_at is None:
        return None
    elapsed_sec = (ref_now - resolved_at.astimezone(UTC)).total_seconds()
    if not (0.0 <= elapsed_sec <= 24.0 * 3600.0):
        return None

    # Enforce strict fresh 5/5 verification on the incoming candidate (never trust unverified inputs!)
    if str(fresh_candidate.get("direction", "")).lower().strip() != "long":
        return None
    checklist = fresh_candidate.get("checklist")
    if not (
        isinstance(checklist, Sequence)
        and not isinstance(checklist, (str, bytes))
        and len(checklist) == 5
        and all(
            isinstance(item, Mapping)
            and item.get("passed") is True
            and str(item.get("status") or ("passed" if item.get("passed") is True else "failed")) == "passed"
            for item in checklist
        )
    ):
        return None

    raw_eval = fresh_candidate.get("evaluated_at")
    if not isinstance(raw_eval, str) or not raw_eval.strip():
        return None
    try:
        eval_dt = datetime.fromisoformat(raw_eval)
    except ValueError:
        return None
    if eval_dt.tzinfo is None or eval_dt.utcoffset() is None:
        return None
    eval_age = (ref_now - eval_dt.astimezone(UTC)).total_seconds()
    if not (-5.0 <= eval_age <= 300.0):
        return None

    try:
        fresh_price = float(fresh_candidate.get("current_price") or 0.0)
        fresh_stop = float(fresh_candidate.get("suggested_stop") or 0.0)
        fresh_targets = [float(x) for x in (fresh_candidate.get("suggested_targets") or ())][:3]
    except (TypeError, ValueError):
        return None
    if not (fresh_stop > 0.0 and fresh_price > fresh_stop and fresh_targets and fresh_targets[0] > fresh_price):
        return None

    blocked_by_cooldown = bool(block_reason and block_reason.startswith("resolved_cooldown:"))
    return {
        "symbol": prior_evicted.symbol,
        "scan_id": scan_id,
        "detected_at": ref_now.isoformat(),
        "evaluated_at": eval_dt.astimezone(UTC).isoformat(),
        "publication_enabled": False,
        "fresh_5_of_5_verified": True,
        "prior_episode_id": prior_evicted.episode_id,
        "prior_origin_lane": prior_evicted.effective_origin_lane,
        "prior_setup_label": prior_evicted.setup_label,
        "prior_eviction_reason": prior_evicted.resolution_reason or prior_evicted.eviction_reason,
        "prior_invalidation_category": prior_evicted.invalidation_category,
        "elapsed_minutes_since_eviction": round(elapsed_sec / 60.0, 1),
        "block_reason": block_reason,
        "blocked_by_cooldown": blocked_by_cooldown,
        "fresh_setup_label": str(fresh_candidate.get("setup_label") or ""),
        "fresh_publication_lane": str(fresh_candidate.get("publication_lane") or "ON_RADAR"),
        "fresh_price": fresh_price,
        "fresh_stop": fresh_stop,
        "fresh_targets": fresh_targets,
    }
