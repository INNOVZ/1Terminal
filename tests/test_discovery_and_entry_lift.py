"""Focused tests for Test 1 (Discovery Lift) and Test 2 (Entry Lift) shadow instrumentation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from algotrader.application.crypto_screener import CryptoOpportunityScreener
from algotrader.application.shadow_experiments_service import ShadowExperimentsService
from algotrader.config import Settings
from algotrader.domain.crypto_screener_models import (
    ChecklistVerification,
    CryptoMarketRegime,
    CryptoOpportunity,
    CryptoScreenerScoreBreakdown,
    SetupLabel,
)
from algotrader.domain.lift_evaluation import (
    FRICTION_24_BPS,
    FRICTION_50_BPS,
    compute_ask_net_rr_t1,
    evaluate_discovery_lift,
    evaluate_entry_lift,
)
from algotrader.domain.models import (
    AssetClass,
    Candle,
    Direction,
    Instrument,
    InstrumentId,
    MarketKind,
    Quote,
    Venue,
)
from algotrader.domain.stage2_regime_ranking import (
    apply_cap6_cooldown,
    evaluate_stage2_regime_tail_shadow,
    score_leadership_discovery_candidate,
)

D = Decimal
NOW = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)


def _mk_quote(symbol: str, price: str = "1.00", vol: str = "50000000") -> Quote:
    px = D(price)
    return Quote(
        instrument_id=InstrumentId(venue=Venue.BINANCE_USDM, symbol=symbol),
        bid=px * D("0.9995"),
        ask=px * D("1.0005"),
        last=px,
        quote_volume_24h=D(vol),
        observed_at=NOW,
    )


def _mk_1h_series(
    symbol: str,
    closes: list[str],
    *,
    start: datetime | None = None,
    quote_vols: list[str] | None = None,
) -> list[Candle]:
    _ = symbol
    n = len(closes)
    base_start = start or (NOW - timedelta(hours=n))
    out: list[Candle] = []
    for idx, c_str in enumerate(closes):
        opened = base_start + timedelta(hours=idx)
        closed = opened + timedelta(hours=1)
        c = D(c_str)
        o = D(closes[idx - 1]) if idx > 0 else c
        qv = D(quote_vols[idx]) if quote_vols is not None else D("1000000")
        out.append(
            Candle(
                opened_at=opened,
                closed_at=closed,
                open=o,
                high=max(o, c) * D("1.003"),
                low=min(o, c) * D("0.997"),
                close=c,
                volume=qv / c,
                quote_volume=qv,
                closed=True,
            )
        )
    return out


def _mk_opp(symbol: str, *, lane: str = "ON_RADAR") -> CryptoOpportunity:
    iid = InstrumentId(venue=Venue.BINANCE_USDM, symbol=symbol)
    inst = Instrument(
        id=iid,
        base_asset=symbol.replace("USDT", ""),
        quote_asset="USDT",
        asset_class=AssetClass.CRYPTO,
        market_kind=MarketKind.FUTURES,
        price_tick=D("0.0001"),
        quantity_step=D("1"),
        min_notional=D("5"),
        min_quantity=D("1"),
        max_leverage=20,
        trading=True,
    )
    return CryptoOpportunity(
        instrument=inst,
        direction=Direction.LONG,
        regime=CryptoMarketRegime.EMERGING_TREND_UP,
        setup_label=SetupLabel.BREAKOUT_LONG,
        score=D("80"),
        score_breakdown=CryptoScreenerScoreBreakdown(
            trend_score=D("80"),
            momentum_score=D("80"),
            derivatives_score=D("80"),
            alpha_score=D("80"),
            volume_score=D("80"),
            structure_score=D("80"),
            macro_multiplier=D("1.0"),
            final_composite_score=D("80"),
        ),
        current_price=D("1.00"),
        atr14=D("0.02"),
        suggested_entry=D("1.00"),
        suggested_stop=D("0.96"),
        suggested_targets=(D("1.10"), D("1.20")),
        risk_reward_ratio=D("2.5"),
        btc_beta=D("1.0"),
        residual_return_24h=D("0.04"),
        funding_rate=D("0.0001"),
        oi_change_1h=D("0.02"),
        taker_ratio=D("1.2"),
        rationale=("active_breakout",),
        macro_narrative="neutral",
        breakout_readiness_status="KINETIC_READY",
        execution_mode="CEILING_BREAKOUT",
        checklist=tuple((f"Gate {i}", True, "ok") for i in range(1, 6)),
        checklist_verification=ChecklistVerification(
            value_acceptance=True,
            volatility_structure=True,
            momentum_alignment=True,
            volume_microstructure=True,
            derivatives_positioning=True,
        ),
        evaluated_at=NOW,
        publication_lane=lane,
    )


def test_btc_weak_rejects_negative_abs_momentum_and_rewards_persistent_rs6() -> None:
    """In BTC_WEAK, tokens that merely fell less (`abs_6h <= 0`) must not win Test 1."""
    # BTC falls -3.0% over the last 6 closed 1h bars (100 -> 97)
    btc_closes = ["100"] * 18 + ["99.5", "99.0", "98.5", "98.0", "97.5", "97.0"]
    btc_bars = _mk_1h_series("BTCUSDT", btc_closes)

    # FELLLESSUSDT falls -0.5% over 6h (+2.5pp RS6, still negative abs return -> must be rejected!)
    fell_less_closes = ["100"] * 18 + ["99.9", "99.8", "99.7", "99.6", "99.55", "99.5"]
    # PERSISTUSDT rises smoothly across all 6 bars (+2.4% abs, +5.4pp RS6, 6/6 persistent bars)
    persist_closes = ["100"] * 18 + ["100.4", "100.8", "101.2", "101.6", "102.0", "102.4"]
    # ONEBARUSDT is flat/weak for 5 bars then spikes 1 bar to same +2.4% abs (fewer persistent RS bars)
    onebar_closes = ["100"] * 18 + ["99.0", "98.0", "97.0", "96.0", "95.0", "102.4"]

    assert (
        score_leadership_discovery_candidate(
            "BTC_WEAK",
            rs6_pp=D("2.50"),
            abs_6h_pct=D("-0.50"),
            turnover_accel=D("2.00"),
            rs6_pos_bars_6h=D("5"),
        )
        is None
    )

    shadow = evaluate_stage2_regime_tail_shadow(
        btc_candles_1h=btc_bars,
        candle_cache_1h={
            "TAILUSDT": _mk_1h_series("TAILUSDT", ["100"] * 24),
            "FELLLESSUSDT": _mk_1h_series("FELLLESSUSDT", fell_less_closes),
            "PERSISTUSDT": _mk_1h_series("PERSISTUSDT", persist_closes),
            "ONEBARUSDT": _mk_1h_series("ONEBARUSDT", onebar_closes),
        },
        quotes_by_symbol={
            "TAILUSDT": _mk_quote("TAILUSDT"),
            "FELLLESSUSDT": _mk_quote("FELLLESSUSDT"),
            "PERSISTUSDT": _mk_quote("PERSISTUSDT"),
            "ONEBARUSDT": _mk_quote("ONEBARUSDT"),
        },
        stage2_probe_symbols=["TAILUSDT"],
        protected_probe_symbols=frozenset(),
        overflow_symbols=["FELLLESSUSDT", "ONEBARUSDT", "PERSISTUSDT"],
        top10_symbols=frozenset(),
        probe_limit=1,
        reference_at=NOW,
    )
    assert shadow is not None
    assert shadow["btc_regime"] == "BTC_WEAK"
    assert shadow["btc_weak_neg_abs_filtered_count"] == 1
    lead = shadow["leadership_challenger_cap6"]
    assert lead is not None
    assert lead["symbol"] == "PERSISTUSDT"
    assert lead["rs6_pos_bars_6h"] == 6
    assert lead["qualification_status"] == "unknown"
    # Verify cooldown also advances leadership_challenger_cap6 cleanly
    cooled = apply_cap6_cooldown(shadow, frozenset({"PERSISTUSDT"}))
    assert cooled["leadership_challenger_cap6"]["symbol"] == "ONEBARUSDT"
    assert cooled["leadership_challenger_cap6"]["cooldown_skipped_count"] == 1


def test_btc_strong_prioritizes_absolute_momentum_and_turnover() -> None:
    """In BTC_STRONG, absolute momentum + turnover participation should outrank passive names."""
    strong_active = score_leadership_discovery_candidate(
        "BTC_STRONG",
        rs6_pp=D("1.20"),
        abs_6h_pct=D("4.50"),
        turnover_accel=D("2.80"),
        rs6_pos_bars_6h=D("4"),
    )
    quiet_laggard = score_leadership_discovery_candidate(
        "BTC_STRONG",
        rs6_pp=D("2.00"),
        abs_6h_pct=D("1.00"),
        turnover_accel=D("0.90"),
        rs6_pos_bars_6h=D("4"),
    )
    assert strong_active is not None and quiet_laggard is not None
    assert strong_active > quiet_laggard


def test_finalize_stage2_shadow_keeps_unenriched_and_displaced_unknown() -> None:
    """Un-enriched overflow and displaced tail symbols must stay `unknown`, never `not_qualified`."""
    screener = CryptoOpportunityScreener(
        Settings(_env_file=None, stage2_cap6_tail_seat_enabled=True),
        evaluated_at=NOW,
    )
    screener._stage2_enriched_symbols = frozenset({"SOMIUSDT"})
    screener.last_stage2_regime_tail_shadow = {
        "discretionary_tail": {"symbol": "MAVUSDT", "qualified_live": False},
        "regime_challenger_cap6": {"symbol": "SOMIUSDT", "qualification_status": "unknown"},
        "leadership_challenger_cap6": {"symbol": "LEADUSDT", "qualification_status": "unknown"},
        "rotation_control_cap6": {"symbol": "ROTUSDT", "qualification_status": "unknown"},
        "cap6_promoted_live": True,
        "cap6_promoted_symbol": "SOMIUSDT",
        "cap6_displaced_tail_symbol": "MAVUSDT",
        "cap6_qualified_live": False,
    }
    screener._finalize_stage2_regime_tail_shadow([_mk_opp("SOMIUSDT")])
    shadow = screener.last_stage2_regime_tail_shadow
    assert shadow["cap6_qualified_live"] is True
    assert shadow["cap6_qualification_status"] == "qualified"
    assert shadow["regime_challenger_cap6"]["enriched_in_stage2"] is True
    assert shadow["regime_challenger_cap6"]["qualification_status"] == "qualified"
    # Displaced tail was NOT enriched -> must be `unknown`
    assert shadow["discretionary_tail"]["enriched_in_stage2"] is False
    assert shadow["discretionary_tail"]["qualification_status"] == "unknown"
    assert shadow["displaced_tail_qualification_status"] == "unknown"
    # Shadow-only overflow candidates were NOT enriched -> must stay `unknown`
    assert shadow["leadership_challenger_cap6"]["enriched_in_stage2"] is False
    assert shadow["leadership_challenger_cap6"]["qualification_status"] == "unknown"
    assert shadow["rotation_control_cap6"]["qualification_status"] == "unknown"


def test_evaluate_discovery_lift_tracks_early_catches_and_unknown_displaced() -> None:
    """Test 1 evaluator tracks distinct pre-board early catches, lead times, and unknown displaced."""
    t0 = NOW - timedelta(hours=12)
    t1 = NOW - timedelta(hours=11)
    receipts = [
        {
            "evaluated_at": t0.isoformat(),
            "saturated": True,
            "cap6_promoted_live": True,
            "cap6_promoted_symbol": "CAPUSDT",
            "discretionary_tail": {"symbol": "TAILUSDT", "qualification_status": "unknown"},
            "regime_challenger_cap6": {"symbol": "CAPUSDT", "qualification_status": "not_qualified"},
            "leadership_challenger_cap6": {"symbol": "LEADUSDT", "qualification_status": "unknown"},
            "rotation_control_cap6": {"symbol": "ALREADYUSDT", "qualification_status": "unknown"},
        },
        # Second scan nominating LEADUSDT again before the same Top-10 arrival -> must count ONCE!
        {
            "evaluated_at": t1.isoformat(),
            "saturated": True,
            "cap6_promoted_live": False,
            "discretionary_tail": {"symbol": "TAIL2USDT", "qualification_status": "qualified"},
            "regime_challenger_cap6": {"symbol": "CAPUSDT", "qualification_status": "unknown"},
            "leadership_challenger_cap6": {"symbol": "LEADUSDT", "qualification_status": "unknown"},
            "rotation_control_cap6": {"symbol": "ROTUSDT", "qualification_status": "unknown"},
        },
    ]
    top10_boards = [
        {"at": t0.isoformat(), "top10": ["ALREADYUSDT"]},
        {"at": (t0 + timedelta(hours=4)).isoformat(), "top10": ["LEADUSDT", "ALREADYUSDT"]},
    ]
    res = evaluate_discovery_lift(receipts, top10_boards)
    lead = res["arms"]["leadership_challenger_cap6"]
    assert lead["nominations"] == 2
    assert lead["unknown_not_enriched"] == 2
    assert lead["not_qualified"] == 0
    assert lead["distinct_early_top10_catches"] == 1
    assert lead["median_lead_time_hours"] == 4.0
    # ALREADYUSDT was on the board at t0 -> NOT an early catch
    assert res["arms"]["rotation_control_cap6"]["distinct_early_top10_catches"] == 0
    # Displaced TAILUSDT is strictly accounted as unknown, TAIL2USDT as qualified
    assert res["displaced_unknown_count"] == 1
    assert res["displaced_qualified_count"] == 1


def test_compute_ask_net_rr_t1_and_evaluate_entry_lift_by_route() -> None:
    """Test 2 evaluator compares Flow vs Legacy on identical finalists & caps at 24/50 bps."""
    # AEVO-like ask with ample room vs MEME-like extended ask
    aevo_rr = compute_ask_net_rr_t1(
        ask=D("1.00"), stop=D("0.96"), target_1=D("1.12"), friction_rate=FRICTION_24_BPS
    )
    meme_rr = compute_ask_net_rr_t1(
        ask=D("1.00"), stop=D("0.96"), target_1=D("1.012"), friction_rate=FRICTION_24_BPS
    )
    assert aevo_rr is not None and aevo_rr >= D("2.50")
    assert meme_rr is not None and meme_rr < D("0.30")
    aevo_rr_50 = compute_ask_net_rr_t1(
        ask=D("1.00"), stop=D("0.96"), target_1=D("1.12"), friction_rate=FRICTION_50_BPS
    )
    assert aevo_rr_50 is not None and aevo_rr_50 < aevo_rr

    t_entry = NOW - timedelta(hours=10)
    comparisons = [
        {
            "evaluated_at": t_entry.isoformat(),
            "candidates": [
                # Legacy #1 (Direct Core) -> stops out
                {
                    "symbol": "LOSERUSDT",
                    "direction": "long",
                    "lane": "ON_RADAR",
                    "route": "DIRECT_CORE",
                    "legacy_rank": 1,
                    "flow_rank": 3,
                    "ask": "1.00",
                    "stop": "0.96",
                    "target_1": "1.08",
                },
                # Legacy #2 (G2 extended ask, <1.25R) -> stops out
                {
                    "symbol": "MEMELIKEUSDT",
                    "direction": "long",
                    "lane": "ON_RADAR",
                    "route": "G2_FUTURES_HOLD",
                    "legacy_rank": 2,
                    "flow_rank": 4,
                    "ask": "1.00",
                    "stop": "0.96",
                    "target_1": "1.012",
                },
                # Flow #1 (G2 ample ask room >=1.25R) -> hits T1 + early Top-10 catch!
                {
                    "symbol": "AEVOLIKEUSDT",
                    "direction": "long",
                    "lane": "ON_RADAR",
                    "route": "G2_FUTURES_HOLD",
                    "legacy_rank": 3,
                    "flow_rank": 1,
                    "ask": "1.00",
                    "stop": "0.96",
                    "target_1": "1.12",
                },
                # Flow #2 (Direct Core >=1.25R) -> hits T1
                {
                    "symbol": "WINCOREUSDT",
                    "direction": "long",
                    "lane": "ON_RADAR",
                    "route": "DIRECT_CORE",
                    "legacy_rank": 4,
                    "flow_rank": 2,
                    "ask": "1.00",
                    "stop": "0.96",
                    "target_1": "1.08",
                },
                # Watchlist coil (rank 1 in WATCHLIST_COIL must NOT collide with ON_RADAR cap)
                {
                    "symbol": "COILUSDT",
                    "direction": "long",
                    "lane": "WATCHLIST_COIL",
                    "route": "WATCHLIST_COIL",
                    "legacy_rank": 1,
                    "flow_rank": 1,
                    "ask": "1.00",
                    "stop": "0.96",
                    "target_1": "1.08",
                },
            ],
        }
    ]
    candles_by_sym = {
        "LOSERUSDT": _mk_1h_series("LOSERUSDT", ["0.99", "0.95", "0.95"], start=t_entry),
        "MEMELIKEUSDT": _mk_1h_series("MEMELIKEUSDT", ["0.99", "0.95", "0.95"], start=t_entry),
        "AEVOLIKEUSDT": _mk_1h_series("AEVOLIKEUSDT", ["1.04", "1.13", "1.14"], start=t_entry),
        "WINCOREUSDT": _mk_1h_series("WINCOREUSDT", ["1.03", "1.09", "1.10"], start=t_entry),
        "COILUSDT": _mk_1h_series("COILUSDT", ["1.01", "1.09", "1.10"], start=t_entry),
    }
    boards = [
        {"at": (t_entry + timedelta(hours=3)).isoformat(), "top10": ["AEVOLIKEUSDT"]},
    ]
    res = evaluate_entry_lift(
        comparisons,
        candles_by_sym,
        top10_boards=boards,
        slot_cap=2,
        horizon_hours=48.0,
        lane_filter="ON_RADAR",
    )
    assert res["arms"]["legacy"]["selected"] == 2
    assert res["arms"]["flow"]["selected"] == 2
    assert res["arms"]["legacy"]["win_rate_24bps_pct"] == 0.0
    assert res["arms"]["flow"]["win_rate_24bps_pct"] == 100.0
    assert res["delta_net_r_24bps"] > 5.0
    assert res["delta_net_r_50bps"] > 4.0
    assert res["delta_early_top10_1_25r"] == 1
    assert set(res["arms"]["flow"]["by_route"].keys()) == {"DIRECT_CORE", "G2_FUTURES_HOLD"}
    assert "WATCHLIST_COIL" not in res["arms"]["flow"]["by_route"]


def test_shadow_service_records_and_summarizes_test1_and_test2_in_shadow(tmp_path: Path) -> None:
    """Confirm leadership_flow_ranking_enabled stays False and both Test 1 & Test 2 persist."""
    assert Settings(_env_file=None).leadership_flow_ranking_enabled is False

    svc = ShadowExperimentsService(tmp_path / "shadow.db")
    counts = svc.record_scan_observations(
        scan_id="scan-lift-001",
        now=NOW,
        published_radar=[],
        pre_ignition_coils=[],
        stage1_candles_1h={},
        recent_episodes=[],
        stage2_regime_tail_shadow={
            "btc_regime": "BTC_WEAK",
            "saturated": True,
            "cap6_promoted_live": True,
            "cap6_promoted_symbol": "CAPUSDT",
            "cap6_qualified_live": False,
            "btc_weak_neg_abs_filtered_count": 4,
            "discretionary_tail": {
                "symbol": "TAILUSDT",
                "qualified_live": False,
                "qualification_status": "unknown",
            },
            "regime_challenger": {"symbol": "CAPUSDT"},
            "regime_challenger_cap6": {"symbol": "CAPUSDT", "replaces_uncapped_pick": False},
            "leadership_challenger_cap6": {
                "symbol": "LEADUSDT",
                "replaces_cap6_pick": True,
                "qualification_status": "unknown",
            },
        },
        leadership_flow_shadow={
            "evaluated_at": NOW.isoformat(),
            "ranking_mode": "shadow",
            "order_changed": True,
            "membership_changed": False,
            "candidates": [
                {
                    "symbol": "AEVOUSDT",
                    "route": "DIRECT_CORE",
                    "lane": "ON_RADAR",
                    "legacy_rank": 2,
                    "flow_rank": 1,
                    "net_rr_t1_24bps": 2.75,
                    "has_1_25r_t1_room_24bps": True,
                },
                {
                    "symbol": "MEMEUSDT",
                    "route": "WATCHLIST_COIL",
                    "lane": "WATCHLIST_COIL",
                    "legacy_rank": 1,
                    "flow_rank": 1,
                    "net_rr_t1_24bps": 0.24,
                    "has_1_25r_t1_room_24bps": False,
                },
            ],
        },
    )
    assert counts["stage2_regime_tail_seat"] == 1
    assert counts["leadership_flow_entry_order"] == 1

    summary = svc.build_summary(days=7, now=NOW)
    tail_s = summary["stage2_regime_tail_seat_shadow"]
    assert tail_s["leadership_cap6_nominated"] == 1
    assert tail_s["leadership_replaces_cap6_count"] == 1
    assert tail_s["btc_weak_neg_abs_filtered_sum"] == 4
    assert tail_s["tail_unknown_not_enriched_count"] == 1

    lf_s = summary["leadership_flow_entry_order_shadow"]
    assert lf_s["scans"] == 1
    assert lf_s["reordered_scans"] == 1
    assert lf_s["membership_changed_scans"] == 0
    assert lf_s["candidates_total"] == 2
    assert lf_s["candidates_with_1_25r_room_24bps"] == 1
    assert lf_s["by_route"] == {"DIRECT_CORE": 1, "WATCHLIST_COIL": 1}
