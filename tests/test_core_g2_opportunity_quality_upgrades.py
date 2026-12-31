"""Regression & contract tests for Core + G2 Opportunity Quality Upgrades (1, 2, and 3).

Covers:
1. Watchlist quote attention tiers (`NEAR_VIABLE_TRIGGER`, `AWAITING_PULLBACK`, `BUILDING_BASE`,
   `BELOW_BOOK_REQUIREMENTS`, `INSUFFICIENT_PAYOFF_ROOM`, `AWAITING_FRESH_BOOK`), 16m display
   cadence vs 60s probe freshness, and Armed Watchlist ranking order.
2. Exact 1-bar `resolve_breakout_shelf_stop(..., require_hold=False)` indexing, `first_cross_probe_room`
   prefilters, and Scout spare-slot first-cross shadow probe (strictly zero displacement, zero live
   Radar mutation, fresh-quote refresh, and `ShadowExperimentsService` summary exposure).
3. Core Stage-2 BTC-regime tail-seat shadow (`stage2_regime_ranking.py`): strictly closed-bar
   zero-lookahead features, BTC_WEAK vs BTC_STRONG continuous ranking, protected-slot preservation,
   deterministic hourly rotation control, and `ShadowExperimentsService` summary exposure.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from algotrader.application.auto_watchlist_service import AutoWatchlistService
from algotrader.application.shadow_experiments_service import ShadowExperimentsService
from algotrader.domain.auto_watchlist import AutoWatchEpisode, AutoWatchStatus, RadarPresence
from algotrader.domain.coil_graduation import resolve_breakout_shelf_stop
from algotrader.domain.g2_watchlist_attention import (
    WATCHLIST_DISPLAY_QUOTE_MAX_AGE_SECONDS,
    first_cross_probe_room,
    watchlist_quote_attention,
)
from algotrader.domain.models import Candle, InstrumentId, Quote, Venue
from algotrader.domain.stage2_regime_ranking import (
    classify_btc_6h_regime,
    compute_closed_1h_regime_features,
    evaluate_stage2_regime_tail_shadow,
    score_regime_tail_candidate,
)

D = Decimal
NOW = datetime(2026, 12, 27, 4, 15, 0, tzinfo=UTC)


def _quote(
    symbol: str,
    *,
    bid: str,
    ask: str,
    vol: str = "2500000",
    age_seconds: int = 10,
) -> Quote:
    ts = NOW - timedelta(seconds=age_seconds)
    bid_d, ask_d = D(bid), D(ask)
    mid = (bid_d + ask_d) / D("2")
    return Quote(
        instrument_id=InstrumentId(venue=Venue.BINANCE_USDM, symbol=symbol),
        bid=bid_d,
        ask=ask_d,
        last=mid,
        observed_at=ts,
        book_observed_at=ts,
        quote_volume_24h=D(vol),
    )


def _episode(
    symbol: str,
    *,
    episode_id: str,
    execution_mode: str = "CEILING_BREAKOUT",
    trigger: str = "100.0",
    stop: str = "95.0",
    t1: str = "108.0",
    t2: str = "114.0",
    last_price: str = "99.0",
    score: str = "90.0",
    published_at: datetime | None = None,
) -> AutoWatchEpisode:
    pub = published_at or (NOW - timedelta(hours=3))
    checklist = tuple(
        {"title": f"Gate {i}", "passed": True, "status": "passed", "detail": "ok"}
        for i in range(1, 6)
    )
    return AutoWatchEpisode(
        episode_id=episode_id,
        symbol=symbol,
        direction="long",
        setup_label="VCP_COMPRESSION_LONG",
        execution_mode=execution_mode,
        score=D(score),
        tick_size=D("0.01"),
        published_at=pub,
        expires_at=pub + timedelta(hours=48),
        signal_price=D(last_price),
        entry_price=D(last_price),
        trigger_price=D(trigger),
        stop_price=D(stop),
        target_1=D(t1),
        target_2=D(t2),
        target_3=D("120.0"),
        poc_price=D("98.0"),
        vah_price=D("101.0"),
        val_price=D("96.0"),
        status=AutoWatchStatus.WATCHLIST,
        radar_presence=RadarPresence.EVICTED_FROM_RADAR,
        radar_status_label="PRE-IGNITION COIL",
        eviction_reason="awaiting_kinetic_ignition",
        soft_gate_summary="ceiling_breakout_staged_for_g2(va6=1.10)",
        checklist=checklist,
        last_price=D(last_price),
        last_observed_price=D(last_price),
        last_checked_at=NOW,
        has_observations=True,
        origin_lane="WATCHLIST_COIL",
    )


def _make_15m_bars(
    *,
    count: int = 16,
    end_at: datetime = NOW,
    base_close: str = "99.0",
    cross_close: str = "100.8",
    cross_low: str = "97.2",
    cross_high: str = "101.0",
    taker_ratio: str = "1.40",
) -> list[Candle]:
    base_close_d = D(base_close)
    cross_close_d = D(cross_close)
    cross_low_d = D(cross_low)
    cross_high_d = D(cross_high)
    taker_ratio_d = D(taker_ratio)
    bars: list[Candle] = []
    start = end_at - timedelta(minutes=15 * count)
    for i in range(count):
        opened = start + timedelta(minutes=15 * i)
        closed = opened + timedelta(minutes=15)
        if i == count - 1:
            # Qualifying 15m cross bar
            qv = D("500000")
            tb = (qv * taker_ratio_d / (D("1") + taker_ratio_d)).quantize(D("0.01"))
            bars.append(
                Candle(
                    opened_at=opened,
                    closed_at=closed,
                    open=D("99.2"),
                    high=cross_high_d,
                    low=cross_low_d,
                    close=cross_close_d,
                    volume=D("5000"),
                    quote_volume=qv,
                    closed=True,
                    taker_buy_quote_volume=tb,
                )
            )
        else:
            bars.append(
                Candle(
                    opened_at=opened,
                    closed_at=closed,
                    open=base_close_d - D("0.3"),
                    high=base_close_d + D("0.4"),
                    low=base_close_d - D("0.8"),
                    close=base_close_d,
                    volume=D("2000"),
                    quote_volume=D("200000"),
                    closed=True,
                    taker_buy_quote_volume=D("105000"),
                )
            )
    return bars


def _make_1h_bars(
    *,
    closes: list[Decimal],
    quote_vols: list[Decimal] | None = None,
    end_at: datetime = NOW,
    include_unclosed_tail: bool = False,
) -> list[Candle]:
    n = len(closes)
    vols = quote_vols or [D("1000000")] * n
    start = end_at - timedelta(hours=n)
    out: list[Candle] = []
    for i, (px, qv) in enumerate(zip(closes, vols, strict=True)):
        opened = start + timedelta(hours=i)
        closed = opened + timedelta(hours=1)
        out.append(
            Candle(
                opened_at=opened,
                closed_at=closed,
                open=px,
                high=px * D("1.005"),
                low=px * D("0.995"),
                close=px,
                volume=D("1000"),
                quote_volume=qv,
                closed=True,
            )
        )
    if include_unclosed_tail:
        # Unclosed future candle with massive +50% spike that MUST be ignored!
        out.append(
            Candle(
                opened_at=end_at,
                closed_at=end_at + timedelta(hours=1),
                open=closes[-1],
                high=closes[-1] * D("1.55"),
                low=closes[-1],
                close=closes[-1] * D("1.50"),
                volume=D("99999"),
                quote_volume=D("99999999"),
                closed=False,
            )
        )
    return out


def test_watchlist_quote_attention_tiers_and_cadence() -> None:
    ep = _episode("TRXUSDT", episode_id="ep-trx", trigger="100.0", stop="95.0", t1="108.0", t2="114.0")

    # Near viable trigger within 15m Scout cadence (e.g. 10m old) -> NEAR_VIABLE_TRIGGER for display
    q_10m = _quote("TRXUSDT", bid="99.4", ask="99.5", vol="5000000", age_seconds=600)
    assert (
        watchlist_quote_attention(
            ep, q_10m, NOW, max_quote_age_seconds=WATCHLIST_DISPLAY_QUOTE_MAX_AGE_SECONDS
        )
        == "NEAR_VIABLE_TRIGGER"
    )
    # Same 10m-old quote MUST fail strict 60s probe freshness!
    assert watchlist_quote_attention(ep, q_10m, NOW) == "AWAITING_FRESH_BOOK"

    # Sub-$500k liquidity (like SUNUSDT $300k) -> BELOW_BOOK_REQUIREMENTS
    q_low_vol = _quote("TRXUSDT", bid="99.4", ask="99.5", vol="300000", age_seconds=10)
    assert watchlist_quote_attention(ep, q_low_vol, NOW) == "BELOW_BOOK_REQUIREMENTS"

    # Wide spread (> 25 bps) -> BELOW_BOOK_REQUIREMENTS
    q_wide = _quote("TRXUSDT", bid="99.0", ask="99.4", vol="2000000", age_seconds=10)
    assert watchlist_quote_attention(ep, q_wide, NOW) == "BELOW_BOOK_REQUIREMENTS"

    # Far below trigger -> BUILDING_BASE
    q_base = _quote("TRXUSDT", bid="94.5", ask="94.6", vol="2000000", age_seconds=10)
    assert watchlist_quote_attention(ep, q_base, NOW) == "BUILDING_BASE"

    # Above +2.5% hold band -> AWAITING_PULLBACK
    q_ext = _quote("TRXUSDT", bid="103.4", ask="103.5", vol="2000000", age_seconds=10)
    assert watchlist_quote_attention(ep, q_ext, NOW) == "AWAITING_PULLBACK"

    # Compressed T1 room at ask (< 2.40% from ask to T1) -> INSUFFICIENT_PAYOFF_ROOM
    ep_tight = _episode("FUSDT", episode_id="ep-f", trigger="100.0", stop="95.0", t1="102.6", t2="108.0")
    q_tight = _quote("FUSDT", bid="101.4", ask="101.5", vol="2000000", age_seconds=10)
    assert watchlist_quote_attention(ep_tight, q_tight, NOW) == "INSUFFICIENT_PAYOFF_ROOM"


def test_watchlist_service_ranks_near_trigger_ahead_of_base_and_low_liquidity(tmp_path: Path) -> None:
    svc = AutoWatchlistService(db_path=tmp_path / "state.sqlite3")
    ep_low_liq = _episode("SUNUSDT", episode_id="ep-sun", score="99.0", last_price="99.5")
    ep_base = _episode(
        "ALLOUSDT",
        episode_id="ep-allo",
        execution_mode="RETEST_ACCUMULATION",
        score="98.0",
        last_price="94.0",
    )
    ep_near_far = _episode("CAKEUSDT", episode_id="ep-cake", score="95.0", last_price="98.5")
    ep_near_close = _episode("TRXUSDT", episode_id="ep-trx", score="90.0", last_price="99.7")

    with svc._lock, svc._get_connection() as conn:
        for ep in (ep_low_liq, ep_base, ep_near_far, ep_near_close):
            svc._upsert_episode_locked(conn, ep)

    scout_quotes = {
        "ep-sun": _quote("SUNUSDT", bid="99.6", ask="99.7", vol="300000", age_seconds=300),
        "ep-allo": _quote("ALLOUSDT", bid="94.0", ask="94.1", vol="3000000", age_seconds=300),
        "ep-cake": _quote("CAKEUSDT", bid="98.4", ask="98.5", vol="4000000", age_seconds=300),
        "ep-trx": _quote("TRXUSDT", bid="99.6", ask="99.7", vol="11000000", age_seconds=300),
    }

    payload = svc.build_response(days=7, now=NOW, scout_quotes=scout_quotes)
    syms = [row["symbol"] for row in payload["active"]]
    atts = {row["symbol"]: row["watchlist_readiness"]["attention"] for row in payload["active"]}

    assert syms == ["TRXUSDT", "CAKEUSDT", "ALLOUSDT", "SUNUSDT"]
    assert atts == {
        "TRXUSDT": "NEAR_VIABLE_TRIGGER",
        "CAKEUSDT": "NEAR_VIABLE_TRIGGER",
        "ALLOUSDT": "BUILDING_BASE",
        "SUNUSDT": "BELOW_BOOK_REQUIREMENTS",
    }
    summary = payload["watchlist_readiness_summary"]
    assert summary["armed_g2_count"] == 4
    assert summary["near_viable_trigger_count"] == 2
    assert summary["building_base_count"] == 1


def test_one_bar_shelf_stop_and_first_cross_probe_room() -> None:
    bars = _make_15m_bars(count=16, end_at=NOW, cross_close="100.8", cross_low="97.2")
    # Explicit 1-bar shelf resolver uses (bars[-2], bars[-1]) -> min low 97.2
    shelf_1bar = resolve_breakout_shelf_stop(
        bars,
        entry=D("100.9"),
        tick_size=D("0.01"),
        fallback_stop=D("95.0"),
        require_hold=False,
    )
    assert shelf_1bar is not None
    stop_px, anchor, shelf_low = shelf_1bar
    assert anchor == "15m_breakout_shelf"
    assert shelf_low == D("97.2")
    assert stop_px < D("97.2")

    ep = _episode(
        "UMAUSDT",
        episode_id="ep-uma",
        trigger="100.0",
        stop="95.0",
        t1="108.0",
        t2="114.0",
        published_at=NOW - timedelta(hours=3),
    )
    q_fresh = _quote("UMAUSDT", bid="100.8", ask="100.9", vol="4000000", age_seconds=5)
    room = first_cross_probe_room(ep, q_fresh, bars, NOW)
    assert room is not None and room >= D("1.50")

    # Stale quote (>60s) must be rejected even though Watchlist display accepts 16m
    q_stale = _quote("UMAUSDT", bid="100.8", ask="100.9", vol="4000000", age_seconds=90)
    assert first_cross_probe_room(ep, q_stale, bars, NOW) is None

    # Prior T1 touch before cross must be rejected
    breached_bars = list(bars)
    breached_bars[4] = Candle(
        opened_at=bars[4].opened_at,
        closed_at=bars[4].closed_at,
        open=D("99.0"),
        high=D("108.5"),
        low=D("98.5"),
        close=D("99.0"),
        volume=D("2000"),
        quote_volume=D("200000"),
        closed=True,
    )
    assert first_cross_probe_room(ep, q_fresh, breached_bars, NOW) is None


def test_stage2_btc_regime_ranking_zero_lookahead_and_tail_shadow(tmp_path: Path) -> None:
    # 1. BTC falling -2.0% over last 6 closed 1h bars (plus unclosed +50% future bar that MUST be ignored)
    btc_weak_closes = [D("100")] * 18 + [D("100"), D("99.5"), D("99.0"), D("98.6"), D("98.2"), D("98.0")]
    btc_weak = _make_1h_bars(closes=btc_weak_closes, include_unclosed_tail=True)
    btc_ret, regime = classify_btc_6h_regime(btc_weak, NOW)
    assert btc_ret == D("-2.00")
    assert regime == "BTC_WEAK"

    # Candidate A: RS leader (+3.0% abs -> +5.0pp RS6) vs Candidate B: lagging (-1.5% abs -> +0.5pp RS6)
    a_bars = _make_1h_bars(
        closes=[D("10")] * 18 + [D("10.0"), D("10.05"), D("10.1"), D("10.15"), D("10.2"), D("10.3")],
        quote_vols=[D("1000000")] * 18 + [D("1600000")] * 6,
        include_unclosed_tail=True,
    )
    b_bars = _make_1h_bars(
        closes=[D("10")] * 18 + [D("10.0"), D("9.95"), D("9.92"), D("9.90"), D("9.88"), D("9.85")],
        quote_vols=[D("1000000")] * 18 + [D("1100000")] * 6,
    )
    fa = compute_closed_1h_regime_features(a_bars, btc_6h_return_pct=btc_ret, reference_at=NOW)
    fb = compute_closed_1h_regime_features(b_bars, btc_6h_return_pct=btc_ret, reference_at=NOW)
    assert fa is not None and fb is not None
    assert fa["abs_6h_pct"] == D("3.00")  # Unclosed +50% tail bar ignored!
    assert fa["rs6_pp"] == D("5.00")
    assert score_regime_tail_candidate("BTC_WEAK", **fa) > score_regime_tail_candidate("BTC_WEAK", **fb)

    # 2. Evaluate full tail-seat shadow with protected slots preserved
    quotes = {
        "PROT1": _quote("PROT1", bid="10", ask="10.01", vol="5000000"),
        "TAIL1": _quote("TAIL1", bid="10", ask="10.01", vol="2000000"),
        "OVFA": _quote("OVFA", bid="10.29", ask="10.30", vol="8000000"),
        "OVFB": _quote("OVFB", bid="9.84", ask="9.85", vol="8000000"),
    }
    shadow = evaluate_stage2_regime_tail_shadow(
        btc_candles_1h=btc_weak,
        candle_cache_1h={"TAIL1": b_bars, "OVFA": a_bars, "OVFB": b_bars},
        quotes_by_symbol=quotes,
        stage2_probe_symbols=["PROT1", "TAIL1"],
        protected_probe_symbols=frozenset({"PROT1"}),
        overflow_symbols=["OVFB", "OVFA"],
        top10_symbols=frozenset(),
        probe_limit=2,
        reference_at=NOW,
        published_symbols=frozenset({"TAIL1"}),
    )
    assert shadow is not None
    assert shadow["publication_enabled"] is False
    assert shadow["zero_live_admission_impact"] is True
    assert shadow["btc_regime"] == "BTC_WEAK"
    assert shadow["saturated"] is True
    assert shadow["discretionary_tail"]["symbol"] == "TAIL1"
    assert shadow["discretionary_tail"]["qualified_live"] is True
    assert shadow["regime_challenger"]["symbol"] == "OVFA"
    assert shadow["rotation_control"]["symbol"] in ("OVFA", "OVFB")

    # 3. Verify persistence & summary reporting in ShadowExperimentsService
    svc = ShadowExperimentsService(db_path=tmp_path / "shadow.sqlite3")
    counts = svc.record_scan_observations(
        scan_id="scan-test-1",
        now=NOW,
        published_radar=[],
        pre_ignition_coils=[],
        stage1_candles_1h={"BTCUSDT": btc_weak},
        recent_episodes=[],
        stage2_regime_tail_shadow=shadow,
    )
    assert counts["stage2_regime_tail_seat"] == 1
    svc.record_receipt(
        experiment="g2_first_cross_probe",
        episode_id="ep-uma",
        scan_id="scout-1",
        symbol="UMAUSDT",
        origin_lane="WATCHLIST_COIL",
        setup_label="VCP_COMPRESSION_LONG",
        payload={"publication_enabled": False, "status": "qualified", "spare_slots_before": 2},
        recorded_at=NOW,
    )
    summary = svc.build_summary(days=7, now=NOW)
    assert summary["stage2_regime_tail_seat_shadow"]["scans"] == 1
    assert summary["stage2_regime_tail_seat_shadow"]["saturated_scans"] == 1
    assert summary["stage2_regime_tail_seat_shadow"]["tail_qualified_live_count"] == 1
    assert summary["stage2_regime_tail_seat_shadow"]["by_regime"]["BTC_WEAK"] == 1
    assert summary["g2_first_cross_probe_shadow"]["probed"] == 1
    assert summary["g2_first_cross_probe_shadow"]["status:qualified"] == 1


def test_option_a_reused_top_ignited_first_cross_shadow_zero_api_calls() -> None:
    """Bugfix 1A: in-memory reuse scores AEVO-style qualified and MEME-style thin first crosses."""
    from unittest.mock import MagicMock

    from algotrader.application.kinetic_scout_service import KineticScoutService
    from algotrader.config import Settings
    from algotrader.domain.crypto_screener_models import (
        ChecklistVerification,
        CryptoMarketRegime,
        CryptoOpportunity,
        CryptoScreenerScoreBreakdown,
        SetupLabel,
    )
    from algotrader.domain.models import (
        AssetClass,
        DerivativesSnapshot,
        Direction,
        Instrument,
        MarketKind,
    )

    settings = Settings()
    svc = KineticScoutService(
        settings=settings,
        market=MagicMock(),
        derivatives=None,
        auto_watchlist=MagicMock(),
        macro_provider=MagicMock(),
        scan_lock=MagicMock(),
    )
    inst_id = InstrumentId(venue=Venue.BINANCE_USDM, symbol="AEVOUSDT")
    inst = Instrument(
        id=inst_id,
        asset_class=AssetClass.CRYPTO,
        base_asset="AEVO",
        quote_asset="USDT",
        market_kind=MarketKind.FUTURES,
        price_tick=D("0.01"),
        quantity_step=D("1"),
        min_notional=D("5"),
        min_quantity=D("1"),
        max_leverage=20,
        trading=True,
    )
    checklist = tuple((f"Gate {i}", True, "ok") for i in range(1, 6))
    opp = CryptoOpportunity(
        instrument=inst,
        direction=Direction.LONG,
        regime=CryptoMarketRegime.VOLATILITY_SQUEEZE,
        setup_label=SetupLabel.VCP_COMPRESSION_LONG,
        score=D("95.0"),
        score_breakdown=CryptoScreenerScoreBreakdown(
            trend_score=D("90"),
            momentum_score=D("90"),
            derivatives_score=D("90"),
            alpha_score=D("90"),
            volume_score=D("90"),
            structure_score=D("90"),
            macro_multiplier=D("1.0"),
            final_composite_score=D("95.0"),
        ),
        current_price=D("100.8"),
        atr14=D("2.0"),
        suggested_entry=D("100.0"),
        suggested_stop=D("95.0"),
        suggested_targets=(D("108.0"), D("114.0"), D("120.0")),
        risk_reward_ratio=D("2.0"),
        btc_beta=D("1.0"),
        residual_return_24h=D("0.03"),
        funding_rate=D("0.0001"),
        oi_change_1h=D("0.05"),
        taker_ratio=D("1.20"),
        rationale=("test",),
        macro_narrative="neutral",
        volume_contraction_ratio=D("0.85"),
        oi_change_4h=D("0.08"),
        oi_change_7d=D("0.25"),
        breakout_trigger=D("100.0"),
        checklist=checklist,
        checklist_verification=ChecklistVerification(
            value_acceptance=True,
            volatility_structure=True,
            momentum_alignment=True,
            volume_microstructure=True,
            derivatives_positioning=True,
        ),
        evaluated_at=NOW,
        estimated_win_rate_pct=D("60.0"),
        expected_value_r=D("0.8"),
        grade="Grade A",
        execution_mode="CEILING_BREAKOUT",
        retest_stop=D("95.0"),
        breakout_stop=D("95.0"),
        publication_lane="WATCHLIST_COIL",
    )
    deriv = DerivativesSnapshot(
        funding_rate=D("0.0001"),
        basis_rate=D("0.0002"),
        open_interest=D("1000000"),
        open_interest_change_1h=D("0.05"),
        taker_buy_sell_ratio=D("1.20"),
        bid_depth_notional=D("500000"),
        ask_depth_notional=D("500000"),
        open_interest_change_4h=D("0.08"),
        open_interest_change_24h=D("0.12"),
        open_interest_change_7d=D("0.25"),
        observed_at=NOW - timedelta(seconds=5),
    )
    bars = _make_15m_bars(count=16, end_at=NOW, cross_close="100.8", cross_low="97.2")

    # 1. Qualified AEVO-style 1-bar cross reused from top_ignited (zero extra API calls)
    ep_aevo = _episode("AEVOUSDT", episode_id="ep-aevo", trigger="100.0", stop="95.0", t1="108.0", t2="114.0")
    q_aevo = _quote("AEVOUSDT", bid="100.8", ask="100.9", vol="5000000", age_seconds=5)
    res_aevo = svc._evaluate_reused_first_cross_shadow(
        episode=ep_aevo,
        current=opp,
        quote=q_aevo,
        bars=bars,
        derivatives=deriv,
        decision_at=NOW - timedelta(seconds=5),
        observed_at=NOW,
        top10=frozenset(),
        decision_reasons=[("stage2", "admitted")],
    )
    assert res_aevo["source_path"] == "reused_top_ignited"
    assert res_aevo["in_top_ignited"] is True
    assert res_aevo["stage2_derivatives_attempted"] == 0
    assert res_aevo["stage2_quote_refresh_requests"] == 0
    assert res_aevo["status"] == "qualified"
    assert res_aevo["graduation"]["require_hold"] is False

    # 2. Thin-payoff MEME-style 1-bar cross -> properly graduation_rejected at archived ask
    ep_meme = _episode("MEMEUSDT", episode_id="ep-meme", trigger="100.0", stop="95.0", t1="101.8", t2="104.0")
    q_meme = _quote("MEMEUSDT", bid="100.8", ask="100.9", vol="5000000", age_seconds=5)
    res_meme = svc._evaluate_reused_first_cross_shadow(
        episode=ep_meme,
        current=opp,
        quote=q_meme,
        bars=bars,
        derivatives=deriv,
        decision_at=NOW - timedelta(seconds=5),
        observed_at=NOW,
        top10=frozenset(),
    )
    assert res_meme["source_path"] == "reused_top_ignited"
    assert res_meme["stage2_derivatives_attempted"] == 0
    assert res_meme["status"] == "graduation_rejected"


def test_option_a_g2_provenance_distinguishes_take_direct_from_verified_g2(tmp_path: Path) -> None:
    """Bugfix 1B: non-G2 promotions from Watchlist must NOT be labeled GRADUATED_G2."""
    db_path = tmp_path / "state.sqlite3"
    aw = AutoWatchlistService(db_path=db_path)
    shadow = ShadowExperimentsService(db_path=db_path)
    checklist = [
        {"title": f"Gate {i}", "passed": True, "status": "passed", "detail": "ok"}
        for i in range(1, 6)
    ]

    def _cand(
        sym: str,
        *,
        g2_ev: dict | None,
        px: str = "100.5",
        setup: str = "COIL_SPRING_LONG",
        with_radar_signal: bool = True,
    ) -> dict:
        c: dict = {
            "symbol": sym,
            "direction": "long",
            "setup_label": setup,
            "execution_mode": "EXECUTABLE" if g2_ev else "RETEST_ACCUMULATION",
            "score": "95.0",
            "tick_size": "0.01",
            "current_price": px,
            "suggested_entry": px,
            "breakout_trigger": "101.0",
            "suggested_stop": "95.0",
            "suggested_targets": ["108.0", "114.0", "120.0"],
            "checklist": checklist,
        }
        if with_radar_signal:
            c["radar_signal"] = {
                "version": 1,
                "episode_id": f"radar-{sym}",
                "published_at": NOW.isoformat(),
                "price": px,
                "quote_observed_at": NOW.isoformat(),
            }
        if g2_ev is not None:
            c["coil_graduation_evidence"] = g2_ev
        return c

    # 1. TAKEUSDT-style non-G2 promotion from Watchlist (e.g. t10_direct_admission)
    take_stage = aw.enroll_pre_ignition_coil(
        _cand("TAKEUSDT", g2_ev=None, px="99.5", with_radar_signal=False),
        published_at=NOW - timedelta(hours=1),
        scan_id="s0",
    )
    assert take_stage is not None
    take_radar_cand = _cand("TAKEUSDT", g2_ev=None, px="100.5")
    take_promoted = aw.enroll_candidate(take_radar_cand, published_at=NOW, scan_id="scout-take")
    assert take_promoted is not None
    assert take_promoted.radar_activation is not None
    assert take_promoted.radar_activation["activation_route"] == "T10_DIRECT_FROM_WATCHLIST"
    assert take_promoted.radar_activation["g2_verified"] is False
    assert take_promoted.is_verified_g2_graduation is False
    # After eviction/invalidation, radar_lineage MUST be DIRECT_FROM_WATCHLIST, NOT GRADUATED_G2!
    from dataclasses import replace

    take_evicted = replace(take_promoted, status=AutoWatchStatus.HARD_INVALIDATED, radar_presence=RadarPresence.EVICTED_FROM_RADAR)
    assert take_evicted.radar_lineage == "DIRECT_FROM_WATCHLIST"

    # 2. TRXUSDT-style verified 2-bar G2 graduation
    trx_stage = aw.enroll_pre_ignition_coil(
        _cand("TRXUSDT", g2_ev=None, px="99.5", with_radar_signal=False),
        published_at=NOW - timedelta(hours=1),
        scan_id="s0",
    )
    assert trx_stage is not None
    trx_radar_cand = _cand("TRXUSDT", g2_ev={"verified": True, "mode": "futures_hold"}, px="101.2")
    trx_grad = aw.enroll_candidate(trx_radar_cand, published_at=NOW, scan_id="scout-trx")
    assert trx_grad is not None
    assert trx_grad.radar_activation is not None
    assert trx_grad.radar_activation["activation_route"] == "G2_FUTURES_HOLD"
    assert trx_grad.radar_activation["g2_verified"] is True
    assert trx_grad.is_verified_g2_graduation is True
    trx_evicted = replace(trx_grad, status=AutoWatchStatus.EXPIRED_48H, radar_presence=RadarPresence.EVICTED_FROM_RADAR)
    assert trx_evicted.radar_lineage == "GRADUATED_G2"

    # 3. Verify shadow attribution separates DIRECT_FROM_WATCHLIST vs G2_GRADUATED
    btc_weak = _make_1h_bars(
        closes=[D("100")] * 18 + [D("100"), D("99.5"), D("99.0"), D("98.6"), D("98.2"), D("98.0")],
        include_unclosed_tail=True,
    )
    me_direct = _cand("MEUSDT", g2_ev=None, px="100.0", setup="MOMENTUM_EMERGING_LONG")
    aw.enroll_candidate(me_direct, published_at=NOW, scan_id="core-me")
    counts = shadow.record_scan_observations(
        scan_id="core-scan-1",
        now=NOW,
        published_radar=[take_radar_cand, trx_radar_cand, me_direct],
        pre_ignition_coils=[],
        stage1_candles_1h={"BTCUSDT": btc_weak},
        recent_episodes=aw.list_episodes(days=3, now=NOW),
    )
    # Only TAKEUSDT (DIRECT_FROM_WATCHLIST) and MEUSDT (DIRECT_RADAR) enter Direct withhold shadows; TRXUSDT (verified G2) does NOT!
    assert counts["direct_me_withhold"] == 2
    assert counts["direct_btc_weak_withhold"] == 2
    summary = shadow.build_summary(days=7, now=NOW + timedelta(minutes=1))
    assert "G2_GRADUATED" in summary["spike_and_climax_by_route_stage"]
    assert "DIRECT_FROM_WATCHLIST" in summary["spike_and_climax_by_route_stage"]
    assert summary["direct_me_withhold_shadow"] == {"enrolled": 2, "would_withhold": 1, "would_keep": 1}
    assert summary["direct_btc_weak_withhold_shadow"] == {
        "enrolled": 2,
        "would_withhold": 2,
        "would_keep": 0,
        "unmeasured_btc": 0,
    }


def test_option_a_cap6_tail_prospective_replacement_and_6h_cooldown(tmp_path: Path) -> None:
    """Shadow 2A: cap6 picks actual <=6% overflow replacement and respects 6h repeat cooldown."""
    btc_weak = _make_1h_bars(
        closes=[D("100")] * 18 + [D("100"), D("99.5"), D("99.0"), D("98.6"), D("98.2"), D("98.0")],
    )
    ext_bars = _make_1h_bars(
        closes=[D("10")] * 18 + [D("10.0"), D("10.3"), D("10.6"), D("10.8"), D("11.0"), D("11.2")],
        quote_vols=[D("1000000")] * 18 + [D("2500000")] * 6,
    )  # +12.0% abs_6h -> uncapped #1, filtered out by cap6
    cap1_bars = _make_1h_bars(
        closes=[D("10")] * 18 + [D("10.0"), D("10.1"), D("10.2"), D("10.25"), D("10.35"), D("10.40")],
        quote_vols=[D("1000000")] * 18 + [D("1800000")] * 6,
    )  # +4.0% abs_6h -> cap6 #1
    cap2_bars = _make_1h_bars(
        closes=[D("10")] * 18 + [D("10.0"), D("10.05"), D("10.10"), D("10.15"), D("10.20"), D("10.25")],
        quote_vols=[D("1000000")] * 18 + [D("1500000")] * 6,
    )  # +2.5% abs_6h -> cap6 #2 (replaces CAP1 during 6h cooldown)
    quotes = {
        "TAIL1": _quote("TAIL1", bid="10", ask="10.01", vol="2000000"),
        "EXT1": _quote("EXT1", bid="11.19", ask="11.20", vol="8000000"),
        "CAP1": _quote("CAP1", bid="10.39", ask="10.40", vol="8000000"),
        "CAP2": _quote("CAP2", bid="10.24", ask="10.25", vol="8000000"),
    }
    shadow_payload = evaluate_stage2_regime_tail_shadow(
        btc_candles_1h=btc_weak,
        candle_cache_1h={"TAIL1": cap2_bars, "EXT1": ext_bars, "CAP1": cap1_bars, "CAP2": cap2_bars},
        quotes_by_symbol=quotes,
        stage2_probe_symbols=["TAIL1"],
        protected_probe_symbols=frozenset(),
        overflow_symbols=["EXT1", "CAP1", "CAP2"],
        top10_symbols=frozenset(),
        probe_limit=1,
        reference_at=NOW,
    )
    assert shadow_payload is not None
    assert shadow_payload["regime_challenger"]["symbol"] == "EXT1"
    assert shadow_payload["regime_challenger_cap6"]["symbol"] == "CAP1"
    assert shadow_payload["regime_challenger_cap6"]["replaces_uncapped_pick"] is True
    assert shadow_payload["cap6_extended_filtered_count"] == 1
    assert shadow_payload["cap6_pool_size"] == 2

    svc = ShadowExperimentsService(db_path=tmp_path / "shadow.sqlite3")
    svc.record_scan_observations(
        scan_id="scan-h0",
        now=NOW,
        published_radar=[],
        pre_ignition_coils=[],
        stage1_candles_1h={"BTCUSDT": btc_weak},
        recent_episodes=[],
        stage2_regime_tail_shadow=shadow_payload,
    )
    # 1 hour later: CAP1 is inside 6h cooldown, so cap6 MUST step down to CAP2!
    svc.record_scan_observations(
        scan_id="scan-h1",
        now=NOW + timedelta(hours=1),
        published_radar=[],
        pre_ignition_coils=[],
        stage1_candles_1h={"BTCUSDT": btc_weak},
        recent_episodes=[],
        stage2_regime_tail_shadow=shadow_payload,
    )
    # 7 hours later: CAP1 cooldown expired, so CAP1 is nominated again!
    svc.record_scan_observations(
        scan_id="scan-h7",
        now=NOW + timedelta(hours=7),
        published_radar=[],
        pre_ignition_coils=[],
        stage1_candles_1h={"BTCUSDT": btc_weak},
        recent_episodes=[],
        stage2_regime_tail_shadow=shadow_payload,
    )
    summary = svc.build_summary(days=7, now=NOW + timedelta(hours=7, minutes=1))
    recs = {r["scan_id"]: r["payload"] for r in summary["recent_receipts"] if r["experiment"] == "stage2_regime_tail_seat"}
    assert recs["scan-h0"]["regime_challenger_cap6"]["symbol"] == "CAP1"
    assert recs["scan-h1"]["regime_challenger_cap6"]["symbol"] == "CAP2"
    assert recs["scan-h1"]["cap6_cooldown_skipped_count"] == 1
    assert recs["scan-h7"]["regime_challenger_cap6"]["symbol"] == "CAP1"
    assert summary["stage2_regime_tail_seat_shadow"]["cap6_nominated"] == 3
    assert summary["stage2_regime_tail_seat_shadow"]["cap6_replaces_uncapped_count"] == 3
    assert summary["stage2_regime_tail_seat_shadow"]["cap6_cooldown_skipped_sum"] == 1


def test_option_a_bel_high_va6_staged_coil_shadow_preserves_live_filter(tmp_path: Path) -> None:
    """Shadow 2C: live is_actionable_watchlist_coil stays False while BEL-class coils log in shadow."""
    from algotrader.domain.kinetic_readiness import (
        build_bel_high_va6_staged_coil_shadow,
        is_actionable_watchlist_coil,
    )

    bel_cand = {
        "symbol": "BELUSDT",
        "direction": "long",
        "publication_lane": "WATCHLIST_COIL",
        "setup_label": "OI_ACCUMULATION_LONG",
        "execution_mode": "CEILING_BREAKOUT",
        "kinetic_reason": "ceiling_breakout_staged_for_g2(va6=5.20)",
        "current_price": "0.0770",
        "suggested_entry": "0.0770",
        "breakout_trigger": "0.0785",
        "breakout_stop": "0.0730",
        "suggested_targets": ["0.0830", "0.0890"],
        "taker_buy_sell_ratio_1h": "1.25",
        "taker_buy_sell_ratio_4h": "1.15",
        "oi_change_7d_pct": "+44.2%",
        "oi_change_4h_pct": "+6.5%",
        "oi_change_1h_pct": "+2.1%",
        "volume_contraction_ratio": "0.95",
        "score": "98.5",
    }
    mtl_weak_oi = {
        **bel_cand,
        "symbol": "MTLUSDT",
        "oi_change_7d_pct": "+0.31%",
    }
    magic_failed_ign = {
        **bel_cand,
        "symbol": "MAGICUSDT",
        "kinetic_reason": "retest_wait_routed_to_watchlist(va6=7.25)",
    }

    # Live Watchlist filter MUST remain unchanged (all 3 still return False)
    assert is_actionable_watchlist_coil(bel_cand) is False
    assert is_actionable_watchlist_coil(mtl_weak_oi) is False
    assert is_actionable_watchlist_coil(magic_failed_ign) is False

    # Shadow classifies BEL (exempt=True), MTL (exempt=False), and ignores MAGIC (not ceiling_breakout_staged_for_g2)
    bel_shadow = build_bel_high_va6_staged_coil_shadow(bel_cand)
    assert bel_shadow is not None
    assert bel_shadow["would_exempt_accumulation"] is True
    assert bel_shadow["va6"] == 5.2
    mtl_shadow = build_bel_high_va6_staged_coil_shadow(mtl_weak_oi)
    assert mtl_shadow is not None
    assert mtl_shadow["would_exempt_accumulation"] is False
    assert build_bel_high_va6_staged_coil_shadow(magic_failed_ign) is None

    svc = ShadowExperimentsService(db_path=tmp_path / "shadow.sqlite3")
    counts = svc.record_scan_observations(
        scan_id="scan-bel-1",
        now=NOW,
        published_radar=[],
        pre_ignition_coils=[],
        stage1_candles_1h={},
        recent_episodes=[],
        dropped_watchlist_coils=[bel_cand, mtl_weak_oi, magic_failed_ign],
    )
    assert counts["bel_high_va6_staged_coil"] == 2
    summary = svc.build_summary(days=7, now=NOW + timedelta(minutes=1))
    assert summary["bel_high_va6_staged_coil_shadow"] == {
        "total_blocked": 2,
        "would_exempt_accumulation": 1,
        "unique_symbols": 2,
    }


def test_dec31_live_upgrades_wire_provenance_and_watchlist_laggard_sort(tmp_path: Path) -> None:
    """Upgrades 3 & 4: _wire_radar_activation exposes activation_route/g2_verified and Watchlist demotes fresh LAGGARDs."""
    from dataclasses import replace

    db_path = tmp_path / "state.sqlite3"
    aw = AutoWatchlistService(db_path=db_path)
    checklist = [
        {"title": f"Gate {i}", "passed": True, "status": "passed", "detail": "ok"}
        for i in range(1, 6)
    ]

    # 1. Verify _wire_radar_activation serializes activation_route & g2_verified on API dict
    base_stage = {
        "symbol": "BOMEUSDT",
        "direction": "long",
        "setup_label": "OI_ACCUMULATION_LONG",
        "execution_mode": "CEILING_BREAKOUT",
        "score": "90.0",
        "tick_size": "0.0001",
        "current_price": "0.0450",
        "suggested_entry": "0.0450",
        "breakout_trigger": "0.0455",
        "suggested_stop": "0.0430",
        "suggested_targets": ["0.0495", "0.0550", "0.0610"],
        "checklist": checklist,
    }
    aw.enroll_pre_ignition_coil(base_stage, published_at=NOW - timedelta(hours=1), scan_id="s0")
    g2_grad = aw.enroll_candidate(
        {
            **base_stage,
            "execution_mode": "EXECUTABLE",
            "current_price": "0.0460",
            "coil_graduation_evidence": {"verified": True, "mode": "futures_hold"},
            "radar_signal": {
                "version": 1,
                "episode_id": "radar-bome",
                "published_at": NOW.isoformat(),
                "price": "0.0460",
                "quote_observed_at": NOW.isoformat(),
            },
        },
        published_at=NOW,
        scan_id="scout-bome",
    )
    assert g2_grad is not None
    wire_g2 = g2_grad.as_dict(now=NOW)["radar_activation"]
    assert wire_g2["activation_route"] == "G2_FUTURES_HOLD"
    assert wire_g2["g2_verified"] is True

    aw.enroll_pre_ignition_coil(
        {**base_stage, "symbol": "TAKEUSDT"},
        published_at=NOW - timedelta(hours=1),
        scan_id="s0",
    )
    direct_prom = aw.enroll_candidate(
        {
            **base_stage,
            "symbol": "TAKEUSDT",
            "execution_mode": "RETEST_ACCUMULATION",
            "current_price": "0.0460",
            "radar_signal": {
                "version": 1,
                "episode_id": "radar-take",
                "published_at": NOW.isoformat(),
                "price": "0.0460",
                "quote_observed_at": NOW.isoformat(),
            },
        },
        published_at=NOW,
        scan_id="scout-take",
    )
    assert direct_prom is not None
    wire_direct = direct_prom.as_dict(now=NOW)["radar_activation"]
    assert wire_direct["activation_route"] == "T10_DIRECT_FROM_WATCHLIST"
    assert wire_direct["g2_verified"] is False

    # 2. Watchlist sorts fresh LAGGARD (<45) below NEUTRAL/LEADER within same attention tier, zero drops
    svc = AutoWatchlistService(db_path=tmp_path / "sort.sqlite3")
    ep_lag = replace(
        _episode("TAGUSDT", episode_id="ep-tag", score="99.0", last_price="99.8"),
        leadership_flow={
            "score": 32.8,
            "tier": "LAGGARD",
            "computed_at": (NOW - timedelta(minutes=30)).isoformat(),
        },
    )
    ep_neu = replace(
        _episode("CAKEUSDT", episode_id="ep-cake", score="88.0", last_price="99.5"),
        leadership_flow={
            "score": 56.8,
            "tier": "NEUTRAL",
            "computed_at": (NOW - timedelta(minutes=30)).isoformat(),
        },
    )
    ep_lead = replace(
        _episode("ALGOUSDT", episode_id="ep-algo", score="92.0", last_price="99.7"),
        leadership_flow={
            "score": 81.1,
            "tier": "LEADER",
            "computed_at": (NOW - timedelta(minutes=30)).isoformat(),
        },
    )
    ep_aged_lag = replace(
        _episode("MEWUSDT", episode_id="ep-mew", score="96.0", last_price="99.8"),
        leadership_flow={
            "score": 40.8,
            "tier": "LAGGARD",
            "computed_at": (NOW - timedelta(hours=12)).isoformat(),
        },
    )
    ep_expired_lag = replace(
        _episode("OLDLAGUSDT", episode_id="ep-oldlag", score="95.0", last_price="99.9"),
        leadership_flow={
            "score": 30.0,
            "tier": "LAGGARD",
            "computed_at": (NOW - timedelta(hours=60)).isoformat(),
        },
    )
    with svc._lock, svc._get_connection() as conn:
        for ep in (ep_lag, ep_aged_lag, ep_neu, ep_lead, ep_expired_lag):
            svc._upsert_episode_locked(conn, ep)

    scout_quotes = {
        "ep-tag": _quote("TAGUSDT", bid="99.8", ask="99.9", vol="5000000", age_seconds=120),
        "ep-mew": _quote("MEWUSDT", bid="99.75", ask="99.85", vol="5000000", age_seconds=120),
        "ep-cake": _quote("CAKEUSDT", bid="99.4", ask="99.5", vol="5000000", age_seconds=120),
        "ep-algo": _quote("ALGOUSDT", bid="99.6", ask="99.7", vol="5000000", age_seconds=120),
        "ep-oldlag": _quote("OLDLAGUSDT", bid="99.8", ask="99.9", vol="5000000", age_seconds=120),
    }
    resp = svc.build_response(days=7, now=NOW, scout_quotes=scout_quotes)
    syms = [r["symbol"] for r in resp["active"]]
    assert len(syms) == 5  # Zero Watchlist cards dropped!
    # Strict 6.0h freshness parity: ONLY fresh (30m) LAGGARD is demoted below NEUTRAL/LEADER;
    # stale 12h & 60h LAGGARD scores expire out of demotion!
    assert syms[-1] == "TAGUSDT"
    assert set(syms[:4]) == {"MEWUSDT", "OLDLAGUSDT", "ALGOUSDT", "CAKEUSDT"}


def test_dec31_live_upgrades_settings_and_cap6_promoted_summary(tmp_path: Path) -> None:
    """Upgrades 1 & 2: Settings validation, recording config, and live cap6 shadow summary counters."""
    import pytest

    from algotrader.application.scan_recording import screening_configuration
    from algotrader.config import Settings

    with pytest.raises(ValueError, match="momentum emerging direct withholding"):
        Settings(_env_file=None, kinetic_ignition_v33_enabled=False, momentum_emerging_direct_withhold_enabled=True)

    s = Settings(
        _env_file=None,
        kinetic_ignition_v33_enabled=True,
        stage2_cap6_tail_seat_enabled=True,
        momentum_emerging_direct_withhold_enabled=True,
    )
    cfg = screening_configuration(s)
    assert cfg["stage2_cap6_tail_seat_enabled"] is True
    assert cfg["momentum_emerging_direct_withhold_enabled"] is True

    # Verify ShadowExperimentsService preserves live-promoted cap6 pick without overwriting cooldown
    svc = ShadowExperimentsService(db_path=tmp_path / "shadow.sqlite3")
    promoted_payload = {
        "publication_enabled": False,
        "zero_live_admission_impact": False,
        "btc_regime": "BTC_NEUTRAL",
        "saturated": True,
        "discretionary_tail": {"symbol": "MAVUSDT", "qualified_live": False},
        "regime_challenger": {"symbol": "MAGMAUSDT", "abs_6h_pct": 35.3},
        "regime_challenger_cap6": {
            "symbol": "POPCATUSDT",
            "abs_6h_pct": 5.75,
            "replaces_uncapped_pick": True,
        },
        "cap6_top_candidates": [
            {"symbol": "POPCATUSDT", "abs_6h_pct": 5.75},
            {"symbol": "KGENUSDT", "abs_6h_pct": 5.54},
        ],
        "cap6_promoted_live": True,
        "cap6_promoted_symbol": "POPCATUSDT",
        "cap6_displaced_tail_symbol": "MAVUSDT",
        "cap6_qualified_live": True,
        "cap6_cooldown_skipped_count": 0,
    }
    svc.record_scan_observations(
        scan_id="scan-live-cap6-1",
        now=NOW,
        published_radar=[],
        pre_ignition_coils=[],
        stage1_candles_1h={},
        recent_episodes=[],
        stage2_regime_tail_shadow=promoted_payload,
    )
    # Cooldown query MUST return POPCATUSDT for the next 6h!
    assert "POPCATUSDT" in svc.recent_cap6_tail_symbols(now=NOW + timedelta(hours=1))
    assert "POPCATUSDT" not in svc.recent_cap6_tail_symbols(now=NOW + timedelta(hours=7))
    summary = svc.build_summary(days=7, now=NOW + timedelta(minutes=1))
    tail_stats = summary["stage2_regime_tail_seat_shadow"]
    assert tail_stats["cap6_promoted_live_count"] == 1
    assert tail_stats["cap6_qualified_live_count"] == 1


def test_dec31_live_momentum_emerging_direct_withhold_routes_to_watchlist() -> None:
    """Upgrade 2: assess_kinetic_readiness routes ignited MOMENTUM_EMERGING_LONG to WATCHLIST_COIL when enabled."""
    from dataclasses import replace

    from algotrader.application.crypto_screener import CryptoOpportunityScreener
    from algotrader.config import Settings
    from algotrader.domain.crypto_screener_models import (
        ChecklistVerification,
        CryptoMarketRegime,
        CryptoOpportunity,
        CryptoScreenerScoreBreakdown,
        SetupLabel,
    )
    from algotrader.domain.kinetic_readiness import assess_kinetic_readiness
    from algotrader.domain.models import (
        AssetClass,
        DerivativesSnapshot,
        Direction,
        Instrument,
        MarketKind,
    )
    from algotrader.domain.scan_observations import ScanDecisionJournal

    inst_id = InstrumentId(venue=Venue.BINANCE_USDM, symbol="SOMIUSDT")
    inst = Instrument(
        id=inst_id,
        asset_class=AssetClass.CRYPTO,
        base_asset="SOMI",
        quote_asset="USDT",
        market_kind=MarketKind.FUTURES,
        price_tick=D("0.0001"),
        quantity_step=D("1"),
        min_notional=D("5"),
        min_quantity=D("1"),
        max_leverage=20,
        trading=True,
    )
    me_opp = CryptoOpportunity(
        instrument=inst,
        direction=Direction.LONG,
        regime=CryptoMarketRegime.EMERGING_TREND_UP,
        setup_label=SetupLabel.MOMENTUM_EMERGING_LONG,
        score=D("95.0"),
        score_breakdown=CryptoScreenerScoreBreakdown(
            trend_score=D("90"),
            momentum_score=D("90"),
            derivatives_score=D("90"),
            alpha_score=D("90"),
            volume_score=D("90"),
            structure_score=D("90"),
            macro_multiplier=D("1.0"),
            final_composite_score=D("95.0"),
        ),
        current_price=D("10.50"),
        atr14=D("0.20"),
        suggested_entry=D("10.50"),
        suggested_stop=D("9.80"),
        suggested_targets=(D("11.50"), D("12.50")),
        risk_reward_ratio=D("2.0"),
        btc_beta=D("1.0"),
        residual_return_24h=D("0.04"),
        funding_rate=D("0.0001"),
        oi_change_1h=D("0.03"),
        taker_ratio=D("1.25"),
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
    )
    bars_1h = _make_1h_bars(
        closes=[D("10.0")] * 18 + [D("10.0"), D("10.1"), D("10.2"), D("10.3"), D("10.4"), D("10.5")],
        quote_vols=[D("1000000")] * 18 + [D("2000000")] * 6,
    )
    deriv = DerivativesSnapshot(
        funding_rate=D("0.0001"),
        basis_rate=D("0.0002"),
        open_interest=D("1000000"),
        open_interest_change_1h=D("0.03"),
        taker_buy_sell_ratio=D("1.25"),
        bid_depth_notional=D("500000"),
        ask_depth_notional=D("500000"),
        open_interest_change_4h=D("0.05"),
        open_interest_change_24h=D("0.10"),
        open_interest_change_7d=D("0.20"),
        observed_at=NOW,
    )
    # With flag OFF: ignited MOMENTUM_EMERGING_LONG goes ON_RADAR
    kin_off = assess_kinetic_readiness(me_opp, bars_1h, deriv, withhold_momentum_emerging_direct=False)
    assert kin_off.target_lane == "ON_RADAR"
    # With flag ON: MOMENTUM_EMERGING_LONG is withheld cleanly to WATCHLIST_COIL
    kin_on = assess_kinetic_readiness(me_opp, bars_1h, deriv, withhold_momentum_emerging_direct=True)
    assert kin_on.target_lane == "WATCHLIST_COIL"
    assert kin_on.is_radar_ignited is False
    assert kin_on.reason.startswith("momentum_emerging_direct_withheld_to_watchlist(va6=")
    # Non-ME setups (e.g. BREAKOUT_LONG) are NOT withheld!
    bo_opp = replace(me_opp, setup_label=SetupLabel.BREAKOUT_LONG)
    kin_bo = assess_kinetic_readiness(bo_opp, bars_1h, deriv, withhold_momentum_emerging_direct=True)
    assert kin_bo.target_lane == "ON_RADAR"

    # Also verify CryptoOpportunityScreener stores cooldown & finalizes cap6_qualified_live
    settings_on = Settings(
        _env_file=None,
        kinetic_ignition_v33_enabled=True,
        stage2_cap6_tail_seat_enabled=True,
        momentum_emerging_direct_withhold_enabled=True,
    )
    screener = CryptoOpportunityScreener(
        settings_on,
        evaluated_at=NOW,
        journal=ScanDecisionJournal(),
        feature_contract="discovery_v2",
        stage2_cap6_cooldown_symbols=frozenset({"POPCATUSDT"}),
    )
    assert screener._stage2_cap6_cooldown_symbols == frozenset({"POPCATUSDT"})
    screener.last_stage2_regime_tail_shadow = {
        "discretionary_tail": {"symbol": "MAVUSDT", "qualified_live": False},
        "cap6_promoted_live": True,
        "cap6_promoted_symbol": "SOMIUSDT",
        "cap6_qualified_live": False,
    }
    screener._finalize_stage2_regime_tail_shadow([bo_opp])
    assert screener.last_stage2_regime_tail_shadow["cap6_qualified_live"] is True
    assert screener.last_stage2_regime_tail_shadow["discretionary_tail"]["qualified_live"] is False
