"""End-to-end and adversarial tests for Watchlist readiness clarity and read-only shadow experiments."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from algotrader.api import portal as portal_mod
from algotrader.application.auto_watchlist_service import AutoWatchlistService
from algotrader.application.kinetic_scout_service import KineticScoutService
from algotrader.application.shadow_experiments_service import ShadowExperimentsService
from algotrader.config import Settings
from algotrader.domain.auto_watchlist import (
    DEFAULT_G2_WATCH_FAMILIES,
    AutoWatchStatus,
)
from algotrader.domain.crypto_screener_models import (
    CryptoMarketRegime,
    CryptoOpportunity,
    CryptoScreenerScoreBreakdown,
    SetupLabel,
)
from algotrader.domain.models import (
    AssetClass,
    Candle,
    DerivativesSnapshot,
    Direction,
    Instrument,
    InstrumentId,
    MarketKind,
    Quote,
    Venue,
)
from algotrader.domain.shadow_experiments import (
    build_post_eviction_requalification_receipt,
    compute_spike_and_climax_diagnostics,
    evaluate_momentum_emerging_g2_shadow,
    grade_paired_t2_runner,
)

D = Decimal


def _make_1h_bars(
    start: datetime,
    closes: list[float],
    qvols: list[float] | None = None,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
) -> list[Candle]:
    bars: list[Candle] = []
    for i, c in enumerate(closes):
        op = closes[i - 1] if i > 0 else c
        hi = highs[i] if highs is not None else max(op, c) * 1.002
        lo = lows[i] if lows is not None else min(op, c) * 0.998
        qv = qvols[i] if qvols is not None else 100_000.0
        vol = qv / c if c > 0 else 0.0
        opened = start + timedelta(hours=i)
        bars.append(
            Candle(
                opened_at=opened,
                closed_at=opened + timedelta(hours=1) - timedelta(milliseconds=1),
                open=D(f"{op:.6f}"),
                high=D(f"{hi:.6f}"),
                low=D(f"{lo:.6f}"),
                close=D(f"{c:.6f}"),
                volume=D(f"{vol:.4f}"),
                quote_volume=D(f"{qv:.2f}"),
                closed=True,
            )
        )
    return bars


def _make_15m_bars(
    start: datetime,
    ohlc: list[tuple[float, float, float, float]],
) -> list[Candle]:
    bars: list[Candle] = []
    for i, (o, h, low, c) in enumerate(ohlc):
        opened = start + timedelta(minutes=15 * i)
        bars.append(
            Candle(
                opened_at=opened,
                closed_at=opened + timedelta(minutes=15) - timedelta(milliseconds=1),
                open=D(f"{o:.6f}"),
                high=D(f"{h:.6f}"),
                low=D(f"{low:.6f}"),
                close=D(f"{c:.6f}"),
                volume=D("50000"),
                quote_volume=D("50000"),
                taker_buy_volume=D("30000"),
                taker_buy_quote_volume=D("30000"),
                closed=True,
            )
        )
    return bars


def _sample_candidate(
    symbol: str = "HANAUSDT",
    *,
    direction: str = "long",
    setup_label: str = "MOMENTUM_EMERGING_LONG",
    price: str = "1.0000",
    trigger: str = "1.0200",
    stop: str = "0.9400",
    t1: str = "1.1200",
    t2: str = "1.2000",
    now: datetime | None = None,
) -> dict[str, Any]:
    ref = now or datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    return {
        "symbol": symbol,
        "direction": direction,
        "setup_label": setup_label,
        "execution_mode": "RETEST_ACCUMULATION",
        "score": 82.0,
        "tick_size": "0.0001",
        "evaluated_at": ref.isoformat(),
        "current_price": price,
        "suggested_entry": price,
        "breakout_trigger": trigger,
        "suggested_stop": stop,
        "suggested_targets": [t1, t2],
        "checklist": [
            {"title": "Trend Baseline", "passed": True, "status": "passed", "detail": "ok"},
            {"title": "Anti-Chasing Validated", "passed": True, "status": "passed", "detail": "ok"},
            {"title": "Value Acceptance", "passed": True, "status": "passed", "detail": "ok"},
            {"title": "Volatility Compression", "passed": True, "status": "passed", "detail": "ok"},
            {"title": "Smart Money Absorption", "passed": True, "status": "passed", "detail": "ok"},
        ],
    }


def test_watchlist_readiness_and_immutable_origin_lane_survive_hard_invalidation(tmp_path: Path) -> None:
    svc = AutoWatchlistService(tmp_path / "state.sqlite3")
    t0 = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

    # 1. Supported G2 coil -> ARMED_G2_CONFIRMATION
    armed_ep = svc.enroll_pre_ignition_coil(
        _sample_candidate("COILUSDT", setup_label="VCP_COMPRESSION_LONG", trigger="1.02", stop="0.95", t1="1.15", now=t0),
        published_at=t0,
        scan_id="scan-1",
    )
    # 2. Unsupported family -> MONITORING_ONLY + tight post-trigger T1 R:R diagnostic
    mon_ep = svc.enroll_pre_ignition_coil(
        _sample_candidate("HANAUSDT", setup_label="MOMENTUM_EMERGING_LONG", trigger="1.10", stop="0.90", t1="1.14", now=t0),
        published_at=t0,
        scan_id="scan-1",
    )
    # 3. Direct ON_RADAR long
    dir_ep = svc.enroll_candidate(
        _sample_candidate("TNSRUSDT", setup_label="SHORT_SQUEEZE_ABSORPTION_LONG", now=t0),
        published_at=t0,
        scan_id="scan-1",
    )
    assert armed_ep is not None and mon_ep is not None and dir_ep is not None

    resp = svc.build_response(days=7, now=t0 + timedelta(minutes=5), g2_supported_families=DEFAULT_G2_WATCH_FAMILIES)
    assert resp["watchlist_readiness_summary"]["armed_g2_count"] == 1
    assert resp["watchlist_readiness_summary"]["monitoring_only_count"] == 1
    by_sym = {row["symbol"]: row for row in resp["watchlist"]}
    assert by_sym["COILUSDT"]["watchlist_readiness"]["watch_stage"] == "ARMED_G2_CONFIRMATION"
    assert by_sym["COILUSDT"]["watchlist_readiness"]["readiness_blocker"] == "awaiting_15m_close_and_hold"
    assert by_sym["COILUSDT"]["watchlist_readiness"]["low_post_trigger_payoff"] is False
    assert by_sym["COILUSDT"]["origin_lane"] == "WATCHLIST_COIL"

    assert by_sym["HANAUSDT"]["watchlist_readiness"]["watch_stage"] == "MONITORING_ONLY"
    assert by_sym["HANAUSDT"]["watchlist_readiness"]["readiness_blocker"] == "family_outside_g2_graduation"
    assert by_sym["HANAUSDT"]["watchlist_readiness"]["low_post_trigger_payoff"] is True
    assert by_sym["HANAUSDT"]["origin_lane"] == "WATCHLIST_COIL"

    # Adversarial check: hard-invalidate HANAUSDT (overwriting eviction_reason); origin_lane MUST stay WATCHLIST_COIL!
    with svc._lock, svc._get_connection() as conn:
        conn.execute(
            "UPDATE radar_auto_watchlist SET status = ?, eviction_reason = ?, resolution_reason = ? WHERE episode_id = ?",
            ("HARD_INVALIDATED", "failed_breakout_rejection", "failed_breakout_rejection", mon_ep.episode_id),
        )
        conn.commit()
    reloaded = {e.symbol: e for e in svc.list_episodes(days=7, now=t0 + timedelta(hours=1))}
    assert reloaded["HANAUSDT"].status is AutoWatchStatus.HARD_INVALIDATED
    assert reloaded["HANAUSDT"].effective_origin_lane == "WATCHLIST_COIL"
    assert reloaded["TNSRUSDT"].effective_origin_lane == "ON_RADAR"


def test_spike_guard_and_climax_diagnostics_match_dec13_exact_cutoffs() -> None:
    start = datetime(2026, 12, 11, 0, 0, tzinfo=UTC)
    ref = start + timedelta(hours=25)
    btc = _make_1h_bars(start, [100.0] * 25)

    # HANA pattern: +5.38% in last 1h vs +5.11% in 6h -> SPIKE TRIGGERED
    hana_closes = [1.0] * 19 + [1.0, 0.999, 0.998, 0.997, 0.9974, 1.0511]
    hana_diag = compute_spike_and_climax_diagnostics(_make_1h_bars(start, hana_closes), btc, reference_at=ref)
    assert hana_diag["status"] == "ok"
    assert hana_diag["spike_guard_triggered"] is True

    # ALGO pattern: +4.58% in last 1h vs +6.25% in 6h (4.58 < 0.80 * 6.25 = 5.00) -> NOT TRIGGERED
    algo_closes = [1.0] * 19 + [1.003, 1.006, 1.010, 1.013, 1.016, 1.0625]
    algo_diag = compute_spike_and_climax_diagnostics(_make_1h_bars(start, algo_closes), btc, reference_at=ref)
    assert algo_diag["status"] == "ok"
    assert algo_diag["spike_guard_triggered"] is False

    # Climax churn: VA6 >= 3.5x AND cp24 >= 0.80 -> KERNEL/KAIA flagged, MIRA (cp24=0.78) NOT flagged
    qvols_high = [100.0] * 19 + [400.0] * 6  # VA6 = 4.0x
    climax_closes = [1.0] * 24 + [1.05]
    highs_climax = [1.055] * 25
    lows_climax = [0.99] * 25
    climax_diag = compute_spike_and_climax_diagnostics(
        _make_1h_bars(start, climax_closes, qvols=qvols_high, highs=highs_climax, lows=lows_climax),
        btc,
        reference_at=ref,
    )
    assert climax_diag["va6_ratio"] >= 3.5
    assert climax_diag["close_pos_24h"] >= 0.80
    assert climax_diag["climax_churn_flagged"] is True

    # MIRA boundary: VA6 = 4.0x but cp24 < 0.80 -> NOT climax flagged
    mira_highs = [1.07] * 25  # (1.05 - 0.99) / (1.07 - 0.99) = 0.75
    mira_diag = compute_spike_and_climax_diagnostics(
        _make_1h_bars(start, climax_closes, qvols=qvols_high, highs=mira_highs, lows=lows_climax),
        btc,
        reference_at=ref,
    )
    assert mira_diag["climax_churn_flagged"] is False

    # Non-contiguous history fails closed
    gapped = _make_1h_bars(start, hana_closes)
    gapped.pop(10)
    assert compute_spike_and_climax_diagnostics(gapped, btc, reference_at=ref)["status"] == "insufficient_history"


def test_paired_t2_runner_grading_exact_math_and_stop_priority() -> None:
    pub = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    # 1. T1 hit on bar 1, then T2 hit on bar 2 -> runner improves over full T1
    bars_win = _make_15m_bars(
        pub,
        [
            (100.0, 104.0, 99.0, 103.0),
            (103.0, 111.0, 102.0, 110.5),  # hits T1=110
            (110.5, 121.0, 109.0, 120.0),  # hits T2=120
        ],
    )
    res_win = grade_paired_t2_runner(
        bars_win, published_at=pub, stop_price=D("90"), target_1=D("110"), target_2=D("120"), horizon_hours=24
    )
    assert res_win["status"] == "measured"
    assert res_win["t1_reached"] is True
    assert res_win["outcome_t2_runner"] == "target_2"
    assert res_win["t2_runner_r"] > res_win["full_t1_r"]
    assert res_win["delta_r"] > 0.4

    # 2. T1 hit on bar 1, then BE stop hit on bar 2 (even if high also hits T2 -> conservative stop-first!)
    bars_be = _make_15m_bars(
        pub,
        [
            (100.0, 104.0, 99.0, 103.0),
            (103.0, 111.0, 102.0, 110.5),
            (105.0, 121.0, 99.5, 115.0),  # low <= entry(100) AND high >= T2 -> BE stop wins!
        ],
    )
    res_be = grade_paired_t2_runner(
        bars_be, published_at=pub, stop_price=D("90"), target_1=D("110"), target_2=D("120"), horizon_hours=24
    )
    assert res_be["outcome_t2_runner"] == "runner_be_or_gap"
    assert res_be["t2_runner_r"] < res_be["full_t1_r"]

    # 3. Stop hit before T1 -> both arms identical
    bars_sl = _make_15m_bars(pub, [(100.0, 102.0, 89.0, 91.0)])
    res_sl = grade_paired_t2_runner(
        bars_sl, published_at=pub, stop_price=D("90"), target_1=D("110"), target_2=D("120"), horizon_hours=24
    )
    assert res_sl["t1_reached"] is False
    assert res_sl["full_t1_r"] == res_sl["t2_runner_r"]
    assert res_sl["delta_r"] == 0.0

    # 4. Missing first eligible 15m bar (4 hours late!) MUST fail closed, never grade as measured!
    bars_4h_late = _make_15m_bars(pub + timedelta(hours=4), [(100.0, 102.0, 89.0, 91.0)])
    res_late = grade_paired_t2_runner(
        bars_4h_late, published_at=pub, stop_price=D("90"), target_1=D("110"), target_2=D("120"), horizon_hours=24
    )
    assert res_late["status"] == "immature"
    assert res_late["reason"] == "missing_first_eligible_bar"


def test_momentum_emerging_g2_shadow_enforces_fresh_5_of_5_and_never_publishes(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    now = t0 + timedelta(hours=1)
    inst = Instrument(
        id=InstrumentId(Venue.BINANCE_USDM, "GWEIUSDT"),
        base_asset="GWEI",
        quote_asset="USDT",
        asset_class=AssetClass.CRYPTO,
        market_kind=MarketKind.FUTURES,
        price_tick=D("0.0001"),
        quantity_step=D("1"),
        min_quantity=D("1"),
        min_notional=D("5"),
        trading=True,
    )
    svc = AutoWatchlistService(tmp_path / "state.sqlite3")
    ep = svc.enroll_pre_ignition_coil(
        _sample_candidate(
            "GWEIUSDT",
            setup_label="MOMENTUM_EMERGING_LONG",
            price="1.0000",
            trigger="1.0200",
            stop="0.9600",
            t1="1.1000",
            t2="1.1600",
            now=t0,
        ),
        published_at=t0,
        scan_id="scan-me",
    )
    assert ep is not None
    score_bd = CryptoScreenerScoreBreakdown(
        trend_score=D("80"), momentum_score=D("80"), derivatives_score=D("80"),
        alpha_score=D("80"), volume_score=D("80"), structure_score=D("80"),
        macro_multiplier=D("1.0"), final_composite_score=D("80"),
    )
    fresh_opp = CryptoOpportunity(
        instrument=inst,
        direction=Direction.LONG,
        regime=CryptoMarketRegime.EMERGING_TREND_UP,
        setup_label=SetupLabel.MOMENTUM_EMERGING_LONG,
        score=D("82"),
        conviction=D("82"),
        score_breakdown=score_bd,
        current_price=D("1.0320"),
        atr14=D("0.02"),
        suggested_entry=D("1.0000"),
        pullback_entry=D("1.0000"),
        breakout_trigger=D("1.0200"),
        suggested_stop=D("0.9600"),
        retest_stop=D("0.9600"),
        breakout_stop=D("0.9600"),
        suggested_targets=(D("1.1000"), D("1.1600")),
        risk_reward_ratio=D("2.0"),
        btc_beta=D("1.0"),
        residual_return_24h=D("0.03"),
        funding_rate=D("0.0001"),
        oi_change_1h=D("0.02"),
        taker_ratio=D("1.12"),
        rationale=("Fresh 5/5 shadow test",),
        macro_narrative="Neutral",
        checklist=(
            ("Trend Baseline", True, "ok"),
            ("Anti-Chasing Validated", True, "ok"),
            ("Value Acceptance", True, "ok"),
            ("Volatility Compression", True, "ok"),
            ("Smart Money Absorption", True, "ok"),
        ),
        evaluated_at=now - timedelta(seconds=5),
        publication_lane="WATCHLIST_COIL",
    )
    quote = Quote(
        instrument_id=inst.id,
        bid=D("1.0315"),
        ask=D("1.0320"),
        last=D("1.0320"),
        quote_volume_24h=D("5000000"),
        observed_at=now - timedelta(seconds=2),
    )
    deriv = DerivativesSnapshot(
        funding_rate=D("0.0001"),
        basis_rate=D("0.0002"),
        open_interest=D("1000000"),
        open_interest_change_1h=D("0.02"),
        taker_buy_sell_ratio=D("1.15"),
        bid_depth_notional=D("500000"),
        ask_depth_notional=D("500000"),
        open_interest_change_4h=D("0.05"),
        open_interest_change_7d=D("0.10"),
        taker_buy_sell_ratio_4h=D("1.12"),
        observed_at=now - timedelta(seconds=5),
    )
    # 4 closed 15m bars: bar 2 crosses trigger 1.0200 and bar 3 holds above 1.0200
    bars_hold = _make_15m_bars(
        t0,
        [
            (1.000, 1.015, 0.995, 1.010),
            (1.010, 1.019, 1.005, 1.018),
            (1.018, 1.030, 1.012, 1.028),
            (1.028, 1.036, 1.022, 1.032),
        ],
    )
    shadow_ok = evaluate_momentum_emerging_g2_shadow(
        ep, fresh_opp, quote, bars_hold, deriv, now=now,
        coverage={"me_watchlist_eligible": 3, "me_in_top_ignited": 1, "me_evaluated": 1},
    )
    assert shadow_ok["publication_enabled"] is False
    assert shadow_ok["would_graduate"] is True, shadow_ok
    assert shadow_ok["net_rr_t2"] >= 1.50
    assert shadow_ok["coverage"] == {"me_watchlist_eligible": 3, "me_in_top_ignited": 1, "me_evaluated": 1}

    # Finding 2a: Missing funding, missing 1h OI, or thin depth MUST fail closed (matching production G2!)
    deriv_missing = DerivativesSnapshot(
        funding_rate=None,
        basis_rate=D("0.0002"),
        open_interest=D("1000000"),
        open_interest_change_1h=None,
        taker_buy_sell_ratio=D("1.15"),
        bid_depth_notional=D("500"),
        ask_depth_notional=D("500"),
        observed_at=now - timedelta(seconds=5),
    )
    shadow_missing_deriv = evaluate_momentum_emerging_g2_shadow(
        ep, fresh_opp, quote, bars_hold, deriv_missing, now=now,
    )
    assert shadow_missing_deriv["would_graduate"] is False
    assert shadow_missing_deriv["blocked_reason"] == "derivatives_missing_stale_or_crowded"

    # Finding 2b: Original stop breached BEFORE the 15m cross MUST fail closed (matching production G2!)
    bars_breached = _make_15m_bars(
        t0,
        [
            (1.000, 1.015, 0.950, 1.010),  # low 0.950 breaches orig_stop 0.9600!
            (1.010, 1.019, 1.005, 1.018),
            (1.018, 1.030, 1.012, 1.028),
            (1.028, 1.036, 1.022, 1.032),
        ],
    )
    shadow_breached = evaluate_momentum_emerging_g2_shadow(
        ep, fresh_opp, quote, bars_breached, deriv, now=now,
    )
    assert shadow_breached["would_graduate"] is False
    assert shadow_breached["blocked_reason"] == "pre_cross_stop_or_t1_breached"

    # Without fresh 5/5 current opp -> blocked (strict 0269ca0 contract!)
    shadow_missing = evaluate_momentum_emerging_g2_shadow(
        ep, None, quote, bars_hold, deriv, now=now,
    )
    assert shadow_missing["would_graduate"] is False
    assert shadow_missing["blocked_reason"] == "no_fresh_current_stage2_setup"

    # Wick-only (never closes & holds above trigger) -> blocked
    bars_wick = _make_15m_bars(
        t0,
        [
            (1.000, 1.015, 0.995, 1.010),
            (1.010, 1.025, 1.005, 1.015),
            (1.015, 1.024, 1.008, 1.014),
            (1.014, 1.018, 1.005, 1.012),
        ],
    )
    shadow_wick = evaluate_momentum_emerging_g2_shadow(
        ep, fresh_opp, quote, bars_wick, deriv, now=now,
    )
    assert shadow_wick["would_graduate"] is False
    assert shadow_wick["blocked_reason"] == "no_closed_15m_cross_and_hold"


def test_shadow_service_scan_observations_requalification_and_readonly_endpoint(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    db_path = tmp_path / "state.sqlite3"
    aw = AutoWatchlistService(db_path)
    shadow = ShadowExperimentsService(db_path)
    t0 = (datetime.now(UTC) - timedelta(days=2)).replace(hour=16, minute=0, second=0, microsecond=0)
    t2 = t0 + timedelta(hours=2)

    # Enroll & hard-invalidate TNSRUSDT (simulating 18:02Z Trend Baseline eviction)
    tnsr_ep = aw.enroll_candidate(
        _sample_candidate("TNSRUSDT", setup_label="SHORT_SQUEEZE_ABSORPTION_LONG", now=t0),
        published_at=t0,
        scan_id="scan-1600",
    )
    assert tnsr_ep is not None
    with aw._lock, aw._get_connection() as conn:
        conn.execute(
            "UPDATE radar_auto_watchlist SET status = ?, eviction_reason = ?, resolution_reason = ?, resolved_at = ? WHERE episode_id = ?",
            ("HARD_INVALIDATED", "structural_gate_failed:Trend Baseline", "structural_gate_failed:Trend Baseline", t2.isoformat(), tnsr_ep.episode_id),
        )
        conn.commit()

    # 3 hours later, TNSRUSDT recovers with fresh 5/5 while still inside 12h cooldown!
    t5 = t2 + timedelta(hours=3)
    fresh_tnsr = _sample_candidate("TNSRUSDT", setup_label="SHORT_SQUEEZE_ABSORPTION_LONG", price="1.05", now=t5)
    fresh_hana = _sample_candidate("HANAUSDT", setup_label="MOMENTUM_EMERGING_LONG", now=t5)
    start_1h = t5 - timedelta(hours=26)
    btc_1h = _make_1h_bars(start_1h, [100.0] * 26)
    hana_1h = _make_1h_bars(start_1h, [1.0] * 20 + [1.0, 0.999, 0.998, 0.997, 0.9974, 1.0511])
    tnsr_1h = _make_1h_bars(start_1h, [1.0] * 26)

    recent_eps = aw.list_episodes(days=3, now=t5)
    counts = shadow.record_scan_observations(
        scan_id="scan-2100",
        now=t5,
        published_radar=[fresh_tnsr],
        pre_ignition_coils=[fresh_hana],
        stage1_candles_1h={"BTCUSDT": btc_1h, "HANAUSDT": hana_1h, "TNSRUSDT": tnsr_1h},
        recent_episodes=recent_eps,
        blocked_radar_pairs={("TNSRUSDT", "long"): "resolved_cooldown:HARD_INVALIDATED"},
        all_verified_longs=[fresh_tnsr],
    )
    assert counts["spike_and_climax"] == 2
    assert counts["radar_t2_runner"] == 1
    assert counts["post_eviction_requalification"] == 1

    # Idempotency check: repeating same scan_id inserts 0 duplicates!
    dup_counts = shadow.record_scan_observations(
        scan_id="scan-2100",
        now=t5,
        published_radar=[fresh_tnsr],
        pre_ignition_coils=[fresh_hana],
        stage1_candles_1h={"BTCUSDT": btc_1h, "HANAUSDT": hana_1h, "TNSRUSDT": tnsr_1h},
        recent_episodes=recent_eps,
        blocked_radar_pairs={("TNSRUSDT", "long"): "resolved_cooldown:HARD_INVALIDATED"},
        all_verified_longs=[fresh_tnsr],
    )
    assert dup_counts["spike_and_climax"] == 0
    assert dup_counts["radar_t2_runner"] == 0
    assert dup_counts["post_eviction_requalification"] == 0
    assert dup_counts["direct_me_withhold"] == 0
    assert dup_counts["direct_btc_weak_withhold"] == 0
    assert dup_counts["bel_high_va6_staged_coil"] == 0

    # Verify read-only FastAPI endpoint
    monkeypatch.setattr(portal_mod, "_shadow_experiments_service", shadow)
    app = FastAPI()
    app.include_router(portal_mod.portal_router)
    client = TestClient(app)
    resp = client.get("/api/screener/shadow-experiments?days=14&limit=20")
    assert resp.status_code == 200
    body = resp.json()
    assert body["publication_enabled"] is False
    assert body["zero_live_admission_impact"] is True
    assert body["spike_and_climax_by_origin_lane"]["WATCHLIST_COIL"]["spike_guard_triggered"] == 1
    assert body["spike_and_climax_by_origin_lane"]["ON_RADAR"]["spike_guard_triggered"] == 0
    assert body["radar_t2_runner_shadow"]["enrolled"] == 1
    assert body["post_eviction_requalification_shadow"]["blocked_by_cooldown"] == 1

    # Verify standalone post-eviction helper rejects > 24h elapsed AND unverified/empty checklists (Finding 4!)
    too_old = build_post_eviction_requalification_receipt(
        recent_eps[0], fresh_tnsr, now=t2 + timedelta(hours=25), scan_id="s-old", block_reason=None,
    )
    assert too_old is None

    unverified = {**fresh_tnsr, "checklist": []}
    assert build_post_eviction_requalification_receipt(
        recent_eps[0], unverified, now=t5, scan_id="s-bad1", block_reason=None,
    ) is None

    no_eval_ts = {k: v for k, v in fresh_tnsr.items() if k != "evaluated_at"}
    assert build_post_eviction_requalification_receipt(
        recent_eps[0], no_eval_ts, now=t5, scan_id="s-bad2", block_reason=None,
    ) is None

    demoted_lock = build_post_eviction_requalification_receipt(
        recent_eps[0], fresh_tnsr, now=t5, scan_id="s-dem", block_reason="demoted_watchlist_locked",
    )
    assert demoted_lock is not None
    assert demoted_lock["block_reason"] == "demoted_watchlist_locked"
    assert demoted_lock["blocked_by_cooldown"] is False


def test_t2_runner_single_enrollment_across_retained_scans_and_scheduled_grading(tmp_path: Path) -> None:
    """Finding 3 regression: two scans of a retained Radar episode enroll ONCE and grade cleanly via scheduled path."""
    db_path = tmp_path / "state.sqlite3"
    aw = AutoWatchlistService(db_path)
    shadow = ShadowExperimentsService(db_path)
    t0 = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)

    ep = aw.enroll_candidate(
        _sample_candidate("UMAUSDT", setup_label="MOMENTUM_EMERGING_LONG", price="100", trigger="102", stop="90", t1="110", t2="120", now=t0),
        published_at=t0,
        scan_id="scan-1000",
    )
    assert ep is not None
    cand = _sample_candidate("UMAUSDT", setup_label="MOMENTUM_EMERGING_LONG", price="100", trigger="102", stop="90", t1="110", t2="120", now=t0)
    recent_eps = aw.list_episodes(days=3, now=t0)

    # Scan 1 and Scan 2 of the SAME retained episode -> MUST enroll strictly ONCE!
    c1 = shadow.record_scan_observations(
        scan_id="scan-1000", now=t0, published_radar=[cand], pre_ignition_coils=[],
        stage1_candles_1h={}, recent_episodes=recent_eps,
    )
    c2 = shadow.record_scan_observations(
        scan_id="scan-1100", now=t0 + timedelta(hours=1), published_radar=[cand], pre_ignition_coils=[],
        stage1_candles_1h={}, recent_episodes=recent_eps,
    )
    assert c1["radar_t2_runner"] == 1
    assert c2["radar_t2_runner"] == 0
    assert shadow.build_summary(days=14, now=t0 + timedelta(hours=1))["radar_t2_runner_shadow"]["enrolled"] == 1

    # Scheduled grading lifecycle: list pending -> grade on contiguous 15m bars -> measured +delta_cum_r!
    pending = shadow.list_pending_t2_runner_symbols(now=t0 + timedelta(hours=2))
    assert pending == ["UMAUSDT"]

    bars_win = _make_15m_bars(
        t0,
        [
            (100.0, 104.0, 99.0, 103.0),
            (103.0, 111.0, 102.0, 110.5),
            (110.5, 121.0, 109.0, 120.0),
        ],
    )
    graded = shadow.grade_pending_t2_runners({"UMAUSDT": bars_win})
    assert graded == 1
    summ = shadow.build_summary(days=14, now=t0 + timedelta(hours=2))["radar_t2_runner_shadow"]
    assert summ["enrolled"] == 1
    assert summ["measured"] == 1
    assert summ["t1_hits"] == 1
    assert summ["delta_cum_r"] > 0.4
    assert shadow.list_pending_t2_runner_symbols(now=t0 + timedelta(hours=3)) == []


def test_spike_summary_excludes_unmeasured_and_preserves_immutable_origin_lane(tmp_path: Path) -> None:
    """Finding 5 regression: unmeasured candle gaps stay out of flag-rate denominator and G2 stays WATCHLIST_COIL."""
    db_path = tmp_path / "state.sqlite3"
    aw = AutoWatchlistService(db_path)
    shadow = ShadowExperimentsService(db_path)
    t0 = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

    # Enroll Watchlist coil and graduate it to Radar (sets radar_activation != None)
    coil = aw.enroll_pre_ignition_coil(
        _sample_candidate("RAVEUSDT", setup_label="VCP_COMPRESSION_LONG", now=t0),
        published_at=t0,
        scan_id="scan-0",
    )
    assert coil is not None
    grad_cand = {
        **_sample_candidate("RAVEUSDT", setup_label="VCP_COMPRESSION_LONG", price="1.03", now=t0 + timedelta(minutes=30)),
        "coil_graduation_evidence": {"verified": True, "mode": "futures_hold"},
    }
    grad_ep = aw.enroll_candidate(grad_cand, published_at=t0 + timedelta(minutes=30), scan_id="scan-1")
    assert grad_ep is not None and grad_ep.radar_activation is not None

    # One measured spike receipt (RAVEUSDT) + one unmeasured missing-candle receipt (GAPUSDT) on WATCHLIST_COIL
    start_1h = t0 - timedelta(hours=26)
    btc_1h = _make_1h_bars(start_1h, [100.0] * 26)
    spike_1h = _make_1h_bars(start_1h, [1.0] * 20 + [1.0, 0.999, 0.998, 0.997, 0.9974, 1.0511])
    gap_cand = _sample_candidate("GAPUSDT", setup_label="VCP_COMPRESSION_LONG", now=t0 + timedelta(minutes=30))

    shadow.record_scan_observations(
        scan_id="scan-1",
        now=t0 + timedelta(minutes=30),
        published_radar=[grad_cand],
        pre_ignition_coils=[gap_cand],
        stage1_candles_1h={"BTCUSDT": btc_1h, "RAVEUSDT": spike_1h},  # GAPUSDT intentionally missing!
        recent_episodes=aw.list_episodes(days=3, now=t0 + timedelta(minutes=30)),
    )
    summary = shadow.build_summary(days=14, now=t0 + timedelta(minutes=31))
    # Origin lane MUST stay WATCHLIST_COIL (NOT overwritten to G2_GRADUATED), while route_stage tracks G2_GRADUATED!
    assert "G2_GRADUATED" not in summary["spike_and_climax_by_origin_lane"]
    wl_stats = summary["spike_and_climax_by_origin_lane"]["WATCHLIST_COIL"]
    assert wl_stats["total"] == 2
    assert wl_stats["measured"] == 1
    assert wl_stats["unmeasured"] == 1
    assert wl_stats["spike_guard_triggered"] == 1
    assert wl_stats["spike_guard_rate_pct"] == 100.0
    assert summary["spike_and_climax_by_route_stage"]["G2_GRADUATED"]["measured"] == 1


def test_sqlite_write_contention_never_stalls_event_loop_or_holds_scan_lock(tmp_path: Path) -> None:
    """Finding 1 regression: an external SQLite write lock must NOT stall the asyncio event loop for 5s."""
    db_path = tmp_path / "state.sqlite3"
    shadow = ShadowExperimentsService(db_path)

    # Hold an exclusive write lock on a second SQLite connection!
    blocker = sqlite3.connect(str(db_path), isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        async def _run() -> tuple[float, float, int]:
            timer_ticks: list[float] = []
            stop_timer = asyncio.Event()

            async def _heartbeat() -> None:
                while not stop_timer.is_set():
                    timer_ticks.append(time.monotonic())
                    await asyncio.sleep(0.05)

            hb = asyncio.create_task(_heartbeat())
            t_start = time.monotonic()
            # Exercise the exact post-lock worker-thread flush used by Scout and Core!
            with contextlib.suppress(sqlite3.OperationalError, TimeoutError):
                await asyncio.wait_for(
                    asyncio.to_thread(
                        shadow.record_receipts_batch,
                        [
                            {
                                "experiment": "momentum_emerging_g2",
                                "episode_id": "ep-lock-test",
                                "scan_id": "scan-lock-test",
                                "symbol": "HANAUSDT",
                                "origin_lane": "WATCHLIST_COIL",
                                "setup_label": "MOMENTUM_EMERGING_LONG",
                                "payload": {"publication_enabled": False},
                            }
                        ],
                    ),
                    timeout=0.75,
                )
            elapsed = time.monotonic() - t_start
            stop_timer.set()
            await hb
            max_gap = max(
                (b - a for a, b in zip(timer_ticks, timer_ticks[1:], strict=False)),
                default=0.0,
            )
            return elapsed, max_gap, len(timer_ticks)

        elapsed, max_gap, tick_count = asyncio.run(_run())
        # Fails fast (~0.5s) instead of 5.24s AND event loop heartbeat runs uninterrupted (<0.20s max gap)!
        assert elapsed < 1.2, f"Expected fast fail under contention, took {elapsed:.2f}s"
        assert max_gap < 0.20, f"Event loop stalled for {max_gap:.2f}s under SQLite contention"
        assert tick_count >= 5
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()


def test_scout_momentum_emerging_shadow_never_displaces_priority_cap(tmp_path: Path) -> None:
    """Adversarial test: 60 MOMENTUM_EMERGING_LONG Watchlist rows must NEVER consume a single Scout priority slot."""
    t0 = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    aw = AutoWatchlistService(tmp_path / "state.sqlite3")
    shadow = ShadowExperimentsService(tmp_path / "state.sqlite3")

    insts: list[Instrument] = [
        Instrument(
            id=InstrumentId(Venue.BINANCE_USDM, "BTCUSDT"),
            base_asset="BTC", quote_asset="USDT",
            asset_class=AssetClass.CRYPTO, market_kind=MarketKind.FUTURES,
            price_tick=D("0.1"), quantity_step=D("0.001"), min_quantity=D("0.001"), min_notional=D("5"), trading=True,
        )
    ]
    quotes: list[Quote] = [
        Quote(
            instrument_id=insts[0].id, bid=D("100000"), ask=D("100000"), last=D("100000"),
            quote_volume_24h=D("5000000000"), price_change_pct_24h=D("0.5"), observed_at=t0,
        )
    ]
    # Add 55 MOMENTUM_EMERGING_LONG Watchlist episodes + 1 supported VCP_COMPRESSION_LONG episode
    for idx in range(55):
        sym = f"ME{idx:02d}USDT"
        inst = Instrument(
            id=InstrumentId(Venue.BINANCE_USDM, sym),
            base_asset=f"ME{idx:02d}", quote_asset="USDT",
            asset_class=AssetClass.CRYPTO, market_kind=MarketKind.FUTURES,
            price_tick=D("0.0001"), quantity_step=D("1"), min_quantity=D("1"), min_notional=D("5"), trading=True,
        )
        insts.append(inst)
        quotes.append(
            Quote(
                instrument_id=inst.id, bid=D("1.0"), ask=D("1.0"), last=D("1.0"),
                quote_volume_24h=D("1000000"), price_change_pct_24h=D("1.0"), observed_at=t0,
            )
        )
        aw.enroll_pre_ignition_coil(
            _sample_candidate(sym, setup_label="MOMENTUM_EMERGING_LONG", now=t0),
            published_at=t0,
            scan_id="scan-0",
        )
    vcp_inst = Instrument(
        id=InstrumentId(Venue.BINANCE_USDM, "REALVCPUSDT"),
        base_asset="REALVCP", quote_asset="USDT",
        asset_class=AssetClass.CRYPTO, market_kind=MarketKind.FUTURES,
        price_tick=D("0.0001"), quantity_step=D("1"), min_quantity=D("1"), min_notional=D("5"), trading=True,
    )
    insts.append(vcp_inst)
    quotes.append(
        Quote(
            instrument_id=vcp_inst.id, bid=D("1.0"), ask=D("1.0"), last=D("1.0"),
            quote_volume_24h=D("2000000"), price_change_pct_24h=D("2.0"), observed_at=t0,
        )
    )
    aw.enroll_pre_ignition_coil(
        _sample_candidate("REALVCPUSDT", setup_label="VCP_COMPRESSION_LONG", now=t0),
        published_at=t0,
        scan_id="scan-0",
    )

    scouted_syms: list[str] = []

    class _FakeMarket:
        async def instruments(self) -> list[Instrument]:
            return insts

        async def quotes(self, _insts: Any) -> list[Quote]:
            return quotes

        async def candles(self, inst: Instrument, interval: str, limit: int) -> list[Candle]:
            if inst.id.symbol != "BTCUSDT":
                scouted_syms.append(inst.id.symbol)
            return _make_15m_bars(t0 - timedelta(hours=24), [(1.0, 1.001, 0.999, 1.0)] * 96)

    settings = Settings(
        kinetic_ignition_v33_enabled=True,
        kinetic_scout_15m_enabled=True,
        coil_trigger_15m_futures_hold_enabled=True,
        coil_trigger_15m_shelf_stop_enabled=True,
        state_db_path=tmp_path / "state.sqlite3",
    )
    scout = KineticScoutService(
        settings=settings,
        market=_FakeMarket(),  # type: ignore[arg-type]
        derivatives=None,
        macro_provider=None,
        auto_watchlist=aw,
        scan_lock=asyncio.Lock(),
        shadow_experiments=shadow,
    )
    res = asyncio.run(scout.run_quarter_hour_tick(now=t0 + timedelta(minutes=16)))
    assert res["status"] == "ok"
    assert res["promoted_count"] == 0
    assert res["scouted_count"] <= 48
    assert "REALVCPUSDT" in scouted_syms
    assert res["coil_capacity_deferred"] == 0
    # Zero-evaluation tick MUST still record exactly ONE per-tick coverage record (55 eligible, 0 evaluated).
    me_cov = shadow.build_summary(days=14, now=t0 + timedelta(minutes=17))["momentum_emerging_g2_shadow"]
    assert me_cov["coverage_ticks"] == 1
    assert me_cov["coverage_eligible_sum"] == 55
    assert me_cov["coverage_evaluated_sum"] == 0
    assert me_cov["coverage_rate_pct"] == 0.0


def test_t2_queue_retries_gaps_until_expiry(tmp_path: Path) -> None:
    db_path = tmp_path / "state.sqlite3"
    shadow = ShadowExperimentsService(db_path)
    now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

    # Enroll 4 aged episodes whose first eligible 15m candle scrolled past the rolling 24.5h window.
    for idx in range(4):
        pub_aged = now - timedelta(hours=30 + idx)
        shadow.record_receipt(
            experiment="radar_t2_runner",
            episode_id=f"aged-ep-{idx}",
            scan_id="enrollment",
            symbol=f"AGED{idx}USDT",
            origin_lane="ON_RADAR",
            setup_label="MOMENTUM_EMERGING_LONG",
            payload={
                "publication_enabled": False,
                "origin_lane": "ON_RADAR",
                "route_stage": "DIRECT_RADAR",
                "published_at": pub_aged.isoformat(),
                "bracket": {"signal_price": 100.0, "stop_price": 90.0, "target_1": 110.0, "target_2": 120.0},
                "grading": None,
            },
            recorded_at=pub_aged,
        )

    # Enroll 1 fresh, gradable episode published 2 hours ago.
    pub_fresh = now - timedelta(hours=2)
    shadow.record_receipt(
        experiment="radar_t2_runner",
        episode_id="fresh-ep-1",
        scan_id="enrollment",
        symbol="FRESHUSDT",
        origin_lane="ON_RADAR",
        setup_label="MOMENTUM_EMERGING_LONG",
        payload={
            "publication_enabled": False,
            "origin_lane": "ON_RADAR",
            "route_stage": "DIRECT_RADAR",
            "published_at": pub_fresh.isoformat(),
            "bracket": {"signal_price": 100.0, "stop_price": 90.0, "target_1": 110.0, "target_2": 120.0},
            "grading": None,
        },
        recorded_at=pub_fresh,
    )

    # Tick 1: aged rows transition immediately to terminal unrecoverable_missing_evidence; FRESHUSDT is served!
    pending = shadow.list_pending_t2_runner_symbols(now=now, limit=4)
    assert pending == ["FRESHUSDT"]
    summ = shadow.build_summary(days=14, now=now)["radar_t2_runner_shadow"]
    assert summ["unrecoverable_missing_evidence"] == 4
    assert summ["immature"] == 1

    # Enroll another row whose available candles start 2h AFTER its first eligible bar (leading gap).
    pub_gap = now - timedelta(hours=4)
    shadow.record_receipt(
        experiment="radar_t2_runner",
        episode_id="gap-ep-1",
        scan_id="enrollment",
        symbol="GAPBARUSDT",
        origin_lane="ON_RADAR",
        setup_label="MOMENTUM_EMERGING_LONG",
        payload={
            "publication_enabled": False,
            "origin_lane": "ON_RADAR",
            "route_stage": "DIRECT_RADAR",
            "published_at": pub_gap.isoformat(),
            "bracket": {"signal_price": 100.0, "stop_price": 90.0, "target_1": 110.0, "target_2": 120.0},
            "grading": None,
        },
        recorded_at=pub_gap,
    )
    late_bars = _make_15m_bars(pub_gap + timedelta(hours=2), [(100.0, 102.0, 99.0, 101.0)] * 4)
    assert shadow.grade_pending_t2_runners({"GAPBARUSDT": late_bars}, now=now) == 0
    assert shadow.list_pending_t2_runner_symbols(now=now, limit=4) == ["FRESHUSDT", "GAPBARUSDT"]
    summ2 = shadow.build_summary(days=14, now=now)["radar_t2_runner_shadow"]
    assert summ2["unrecoverable_missing_evidence"] == 4
    assert summ2["immature"] == 2

    recovered_bars = _make_15m_bars(
        pub_gap,
        [(100.0, 111.0, 99.0, 110.0), (110.0, 121.0, 109.0, 120.0)],
    )
    assert shadow.grade_pending_t2_runners({"GAPBARUSDT": recovered_bars}, now=now) == 1
    assert shadow.list_pending_t2_runner_symbols(now=now, limit=4) == ["FRESHUSDT"]
    assert shadow.expire_unrecoverable_t2_runners(now=pub_fresh + timedelta(hours=24.5)) == 0
    assert shadow.expire_unrecoverable_t2_runners(
        now=pub_fresh + timedelta(hours=24.5, seconds=1)
    ) == 1


def test_momentum_emerging_coverage_counted_once_per_tick_including_zero_eval_ticks(tmp_path: Path) -> None:
    """Blocker 2 regression: two scans (1/10 and 4/10) report 5/20 (NOT 17/50), and 0/10 ticks are counted."""
    db_path = tmp_path / "state.sqlite3"
    shadow = ShadowExperimentsService(db_path)
    t0 = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)

    # Tick 1: 10 eligible, 1 evaluated -> 1 coverage receipt + 1 candidate receipt
    shadow.record_receipt(
        experiment="momentum_emerging_g2_coverage",
        episode_id="tick_coverage",
        scan_id="scout-tick-1",
        symbol="*",
        origin_lane="WATCHLIST_COIL",
        setup_label="MOMENTUM_EMERGING_LONG",
        payload={"publication_enabled": False, "me_watchlist_eligible": 10, "me_in_top_ignited": 1, "me_evaluated": 1},
        recorded_at=t0,
    )
    shadow.record_receipt(
        experiment="momentum_emerging_g2",
        episode_id="me-ep-0",
        scan_id="scout-tick-1",
        symbol="ME0USDT",
        origin_lane="WATCHLIST_COIL",
        setup_label="MOMENTUM_EMERGING_LONG",
        payload={
            "publication_enabled": False,
            "would_graduate": False,
            "blocked_reason": "staged_graduation_rejected",
            "coverage": {"me_watchlist_eligible": 10, "me_in_top_ignited": 1, "me_evaluated": 1},
        },
        recorded_at=t0,
    )

    # Tick 2: 10 eligible, 4 evaluated -> 1 coverage receipt + 4 candidate receipts
    t1 = t0 + timedelta(minutes=15)
    shadow.record_receipt(
        experiment="momentum_emerging_g2_coverage",
        episode_id="tick_coverage",
        scan_id="scout-tick-2",
        symbol="*",
        origin_lane="WATCHLIST_COIL",
        setup_label="MOMENTUM_EMERGING_LONG",
        payload={"publication_enabled": False, "me_watchlist_eligible": 10, "me_in_top_ignited": 4, "me_evaluated": 4},
        recorded_at=t1,
    )
    for idx in range(4):
        shadow.record_receipt(
            experiment="momentum_emerging_g2",
            episode_id=f"me-ep-{idx}",
            scan_id="scout-tick-2",
            symbol=f"ME{idx}USDT",
            origin_lane="WATCHLIST_COIL",
            setup_label="MOMENTUM_EMERGING_LONG",
            payload={
                "publication_enabled": False,
                "would_graduate": idx == 0,
                "blocked_reason": None if idx == 0 else "staged_graduation_rejected",
                "coverage": {"me_watchlist_eligible": 10, "me_in_top_ignited": 4, "me_evaluated": 4},
            },
            recorded_at=t1,
        )

    s2 = shadow.build_summary(days=14, now=t1 + timedelta(minutes=1))["momentum_emerging_g2_shadow"]
    assert s2["evaluated"] == 5
    assert s2["would_graduate"] == 1
    assert s2["coverage_ticks"] == 2
    assert s2["coverage_eligible_sum"] == 20
    assert s2["coverage_evaluated_sum"] == 5
    assert s2["coverage_rate_pct"] == 25.0

    # Tick 3: 10 eligible, 0 evaluated -> 1 coverage receipt, 0 candidate receipts
    t2 = t1 + timedelta(minutes=15)
    shadow.record_receipt(
        experiment="momentum_emerging_g2_coverage",
        episode_id="tick_coverage",
        scan_id="scout-tick-3",
        symbol="*",
        origin_lane="WATCHLIST_COIL",
        setup_label="MOMENTUM_EMERGING_LONG",
        payload={"publication_enabled": False, "me_watchlist_eligible": 10, "me_in_top_ignited": 0, "me_evaluated": 0},
        recorded_at=t2,
    )
    s3 = shadow.build_summary(days=14, now=t2 + timedelta(minutes=1))["momentum_emerging_g2_shadow"]
    assert s3["coverage_ticks"] == 3
    assert s3["coverage_eligible_sum"] == 30
    assert s3["coverage_evaluated_sum"] == 5
    assert s3["coverage_rate_pct"] == 16.7


@pytest.mark.parametrize("mover_count", [4, 58])
def test_t2_grading_reuses_unchanged_scheduled_scout_fetches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mover_count: int,
) -> None:
    db_path = tmp_path / "state.sqlite3"
    aw = AutoWatchlistService(db_path)
    shadow = ShadowExperimentsService(db_path)
    t0 = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
    tick_now = t0 + timedelta(hours=1, minutes=16)

    # Enroll an active ON_RADAR long + its pending T2 runner receipt AND an aged unrecoverable receipt.
    aw.enroll_candidate(
        _sample_candidate("T2WINUSDT", setup_label="MOMENTUM_EMERGING_LONG", price="100", trigger="102", stop="90", t1="110", t2="120", now=t0),
        published_at=t0,
        scan_id="scan-t2",
    )
    shadow.record_receipt(
        experiment="radar_t2_runner",
        episode_id="t2-win-ep",
        scan_id="enrollment",
        symbol="T2WINUSDT",
        origin_lane="ON_RADAR",
        setup_label="MOMENTUM_EMERGING_LONG",
        payload={
            "publication_enabled": False,
            "origin_lane": "ON_RADAR",
            "route_stage": "DIRECT_RADAR",
            "published_at": t0.isoformat(),
            "bracket": {"signal_price": 100.0, "stop_price": 90.0, "target_1": 110.0, "target_2": 120.0},
            "grading": None,
        },
        recorded_at=t0,
    )
    aged_pub = datetime.now(UTC) - timedelta(hours=30)
    shadow.record_receipt(
        experiment="radar_t2_runner",
        episode_id="t2-aged-ep",
        scan_id="enrollment",
        symbol="T2AGEDUSDT",
        origin_lane="ON_RADAR",
        setup_label="MOMENTUM_EMERGING_LONG",
        payload={
            "publication_enabled": False,
            "origin_lane": "ON_RADAR",
            "route_stage": "DIRECT_RADAR",
            "published_at": aged_pub.isoformat(),
            "bracket": {"signal_price": 100.0, "stop_price": 90.0, "target_1": 110.0, "target_2": 120.0},
            "grading": None,
        },
        recorded_at=aged_pub,
    )

    # Part 1: portal._grade_pending_shadow_t2_runners MUST issue ZERO exchange calls!
    portal_candle_calls = 0

    class _NoCallMarket:
        async def candles(self, *_args: Any, **_kwargs: Any) -> list[Candle]:
            nonlocal portal_candle_calls
            portal_candle_calls += 1
            raise AssertionError("portal T2 maintenance must never call exchange candles()")

    class _FakeRuntime:
        settings = Settings(state_db_path=db_path)
        futures_market = _NoCallMarket()

    prev_svc = portal_mod._shadow_experiments_service
    try:
        portal_mod._shadow_experiments_service = shadow
        expired_cnt = asyncio.run(portal_mod._grade_pending_shadow_t2_runners(_FakeRuntime()))  # type: ignore[arg-type]
    finally:
        portal_mod._shadow_experiments_service = prev_svc

    assert portal_candle_calls == 0
    assert expired_cnt >= 1

    insts: list[Instrument] = [
        Instrument(
            id=InstrumentId(Venue.BINANCE_USDM, "BTCUSDT"),
            base_asset="BTC", quote_asset="USDT",
            asset_class=AssetClass.CRYPTO, market_kind=MarketKind.FUTURES,
            price_tick=D("0.1"), quantity_step=D("0.001"), min_quantity=D("0.001"), min_notional=D("5"), trading=True,
        ),
        Instrument(
            id=InstrumentId(Venue.BINANCE_USDM, "REALVCPUSDT"),
            base_asset="REALVCP", quote_asset="USDT",
            asset_class=AssetClass.CRYPTO, market_kind=MarketKind.FUTURES,
            price_tick=D("0.0001"), quantity_step=D("1"), min_quantity=D("1"), min_notional=D("5"), trading=True,
        ),
        Instrument(
            id=InstrumentId(Venue.BINANCE_USDM, "T2WINUSDT"),
            base_asset="T2WIN", quote_asset="USDT",
            asset_class=AssetClass.CRYPTO, market_kind=MarketKind.FUTURES,
            price_tick=D("0.0001"), quantity_step=D("1"), min_quantity=D("1"), min_notional=D("5"), trading=True,
        ),
    ]
    quotes: list[Quote] = [
        Quote(instrument_id=insts[0].id, bid=D("100000"), ask=D("100000"), last=D("100000"), quote_volume_24h=D("5000000000"), price_change_pct_24h=D("0.5"), observed_at=tick_now),
        Quote(instrument_id=insts[1].id, bid=D("1.0"), ask=D("1.0"), last=D("1.0"), quote_volume_24h=D("2000000"), price_change_pct_24h=D("2.0"), observed_at=tick_now),
        Quote(
            instrument_id=insts[2].id,
            bid=D("120.0"),
            ask=D("120.0"),
            last=D("120.0"),
            high_24h=D("122.0"),
            low_24h=D("100.0"),
            quote_volume_24h=D("5000000"),
            price_change_pct_24h=D("8.5"),
            observed_at=tick_now,
        ),
    ]
    thin_symbol = "THINUSDT"
    thin = Instrument(
        id=InstrumentId(Venue.BINANCE_USDM, thin_symbol),
        base_asset="THIN", quote_asset="USDT",
        asset_class=AssetClass.CRYPTO, market_kind=MarketKind.FUTURES,
        price_tick=D("0.0001"), quantity_step=D("1"), min_quantity=D("1"), min_notional=D("5"), trading=True,
    )
    insts.append(thin)
    quotes.append(
        Quote(instrument_id=thin.id, bid=D("1"), ask=D("1"), last=D("1"), quote_volume_24h=D("100"), observed_at=tick_now),
    )
    shadow.record_receipt(
        experiment="radar_t2_runner", episode_id="thin-ep", scan_id="enrollment",
        symbol=thin_symbol, origin_lane="ON_RADAR", setup_label="MOMENTUM_EMERGING_LONG",
        payload={"published_at": t0.isoformat(), "bracket": {"stop_price": 90, "target_1": 110, "target_2": 120}},
        recorded_at=t0,
    )
    aw.enroll_pre_ignition_coil(
        _sample_candidate("REALVCPUSDT", setup_label="VCP_COMPRESSION_LONG", now=t0),
        published_at=t0,
        scan_id="scan-coil",
    )
    for idx in range(mover_count):
        sym = f"MOV{idx:02d}USDT"
        inst = Instrument(
            id=InstrumentId(Venue.BINANCE_USDM, sym),
            base_asset=f"MOV{idx:02d}", quote_asset="USDT",
            asset_class=AssetClass.CRYPTO, market_kind=MarketKind.FUTURES,
            price_tick=D("0.0001"), quantity_step=D("1"), min_quantity=D("1"), min_notional=D("5"), trading=True,
        )
        insts.append(inst)
        quotes.append(
            Quote(instrument_id=inst.id, bid=D("1.0"), ask=D("1.0"), last=D("1.0"), quote_volume_24h=D("1500000"), price_change_pct_24h=D("1.5"), observed_at=tick_now)
        )

    requests: list[tuple[str, str, int]] = []
    t2_bars = _make_15m_bars(
        t0,
        [
            (100.0, 104.0, 99.0, 103.0),
            (103.0, 111.0, 102.0, 110.5),
            (110.5, 121.0, 109.0, 120.0),
            (120.0, 121.0, 118.0, 119.5),
        ],
    )
    flat_bars = _make_15m_bars(tick_now - timedelta(hours=24), [(1.0, 1.001, 0.999, 1.0)] * 96)

    class _ScoutMarket:
        async def instruments(self) -> list[Instrument]:
            return insts

        async def quotes(self, _insts: Any) -> list[Quote]:
            return quotes

        async def candles(self, inst: Instrument, interval: str, limit: int) -> list[Candle]:
            requests.append((inst.id.symbol, interval, limit))
            if inst.id.symbol == "T2WINUSDT":
                return t2_bars
            return flat_bars

    settings = Settings(
        kinetic_ignition_v33_enabled=True,
        kinetic_scout_15m_enabled=True,
        coil_trigger_15m_futures_hold_enabled=True,
        coil_trigger_15m_shelf_stop_enabled=True,
        state_db_path=db_path,
    )
    scan_lock = asyncio.Lock()
    loop_thread = threading.get_ident()
    original_connect = shadow._connect
    access: list[tuple[bool, bool]] = []

    def tracked_connect() -> Any:
        access.append((scan_lock.locked(), threading.get_ident() == loop_thread))
        return original_connect()

    def make_scout(shadow_service: ShadowExperimentsService | None) -> KineticScoutService:
        return KineticScoutService(
            settings=settings,
            market=_ScoutMarket(),  # type: ignore[arg-type]
            derivatives=None,
            macro_provider=None,
            auto_watchlist=aw,
            scan_lock=scan_lock,
            clock=lambda: tick_now,
            shadow_experiments=shadow_service,
        )

    async def compare_scheduled_ticks() -> None:
        baseline = await make_scout(None).run_scheduled_tick(scheduled_at=tick_now)
        baseline_requests = requests.copy()
        requests.clear()
        with monkeypatch.context() as context:
            context.setattr(shadow, "_connect", tracked_connect)
            result = await make_scout(shadow).run_scheduled_tick(scheduled_at=tick_now)
        assert access and all(state == (False, False) for state in access)
        assert baseline["status"] == "ok"
        assert baseline["promoted_count"] == 0
        assert result == baseline
        assert requests == baseline_requests
        assert len(requests) <= 49
        assert {symbol for symbol, _, _ in requests} >= {"REALVCPUSDT", "T2WINUSDT"}
        assert thin_symbol not in {symbol for symbol, _, _ in requests}

    asyncio.run(compare_scheduled_ticks())

    # T2WINUSDT was graded strictly post-lock to measured with positive T2 runner delta!
    t2_summary = shadow.build_summary(days=14, now=tick_now)["radar_t2_runner_shadow"]
    assert t2_summary["measured"] == 1
    assert t2_summary["t1_hits"] == 1
    assert t2_summary["delta_cum_r"] > 0.4
    assert shadow.list_pending_t2_runner_symbols(now=tick_now) == [thin_symbol]
