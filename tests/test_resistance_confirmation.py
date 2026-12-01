"""Focused tests for honest VPVR scoring, resistance context, 15m cross-and-hold, and Watchlist resistance rejection."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from algotrader.domain.auto_watchlist import (
    AutoWatchEpisode,
    AutoWatchStatus,
    RadarPresence,
    evaluate_auto_watch_episode,
)
from algotrader.domain.coil_graduation import (
    confirmed_coil_cross_and_hold,
    graduate_coil_futures,
)
from algotrader.domain.crypto_screener_models import (
    ChecklistVerification,
    CryptoMarketRegime,
    CryptoOpportunity,
    CryptoScreenerScoreBreakdown,
    SetupLabel,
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
from algotrader.domain.resistance_absorption import (
    assess_long_resistance_context,
    assess_overhead_vpvr_status,
    compute_resistance_absorption,
)
from algotrader.domain.spot_lead import SpotLeadEvidence

NOW = datetime(2026, 12, 1, 13, 0, tzinfo=UTC)


def _bar_15m(i: int, op: str, hi: str, lo: str, cl: str, *, buy_share: str = "0.60") -> Candle:
    start = NOW - timedelta(minutes=15 * (4 - i))
    qv = D("10000")
    return Candle(
        opened_at=start,
        closed_at=start + timedelta(minutes=15),
        open=D(op),
        high=D(hi),
        low=D(lo),
        close=D(cl),
        volume=D("100"),
        quote_volume=qv,
        taker_buy_quote_volume=qv * D(buy_share),
        closed=True,
    )


def _bar_1h(i: int, op: str, hi: str, lo: str, cl: str) -> Candle:
    start = NOW + timedelta(hours=i)
    return Candle(
        opened_at=start,
        closed_at=start + timedelta(hours=1),
        open=D(op),
        high=D(hi),
        low=D(lo),
        close=D(cl),
        volume=D("1000"),
        quote_volume=D("10000"),
        taker_buy_quote_volume=D("5500"),
        closed=True,
    )


def test_missing_overhead_vpvr_bins_do_not_earn_lvn_points() -> None:
    common = dict(
        cvd_zscore_24h=0.55,
        taker_buy_ratio_4h=1.20,
        oi_delta_7d=0.06,
        oi_delta_4h=0.02,
        funding_bps=-2.0,
        low_4h=D("0.95"),
        low_4h_prev=D("0.94"),
        low_4h_prev2=D("0.93"),
        close=D("0.98"),
        ema20_1h=D("0.97"),
        atr14_1h=D("0.02"),
        ret_24h=D("0.03"),
        vah_30d=D("1.00"),
        high_30d=D("1.05"),
        poc_bin_volume=D("20000"),
    )
    score_missing, _, flags_missing = compute_resistance_absorption(vpvr_bins=(), **common)
    score_lvn, _, flags_lvn = compute_resistance_absorption(
        vpvr_bins=[(D("1.02"), D("1000"))],
        **common,
    )
    assert flags_missing["pillar5_vpvr_known"] is False
    assert flags_missing["pillar5_lvn_vacuum"] is False
    assert flags_lvn["pillar5_vpvr_known"] is True
    assert flags_lvn["pillar5_lvn_vacuum"] is True
    assert score_lvn - score_missing == 15.0
    assert (
        assess_overhead_vpvr_status(
            vpvr_bins=(), vah_30d=D("1.00"), high_30d=D("1.05"), poc_bin_volume=D("20000")
        )
        == "UNKNOWN"
    )
    assert (
        assess_overhead_vpvr_status(
            vpvr_bins=[(D("1.02"), D("1000"))],
            vah_30d=D("1.00"),
            high_30d=D("1.05"),
            poc_bin_volume=D("20000"),
        )
        == "LOW_VOLUME_VACUUM"
    )


def test_assess_long_resistance_context_states_and_shelf_room() -> None:
    trig = D("100.0")
    # 1. Approaching resistance with clear headroom to next shelf (+8%)
    ctx_approach = assess_long_resistance_context(
        close=D("98.5"),
        breakout_trigger=trig,
        closed_1h=[_bar_1h(0, "97.5", "98.8", "97.0", "98.0"), _bar_1h(1, "98.0", "98.9", "97.8", "98.5")],
        overhead_shelves=(D("108.0"), D("115.0")),
        vah_30d=D("99.5"),
        high_30d=D("108.0"),
        vpvr_bins=(),
        poc_bin_volume=D("1000"),
    )
    assert ctx_approach.resistance_state == "APPROACHING_RESISTANCE"
    assert ctx_approach.trigger_distance_pct == D("1.52")
    assert ctx_approach.next_overhead_resistance == D("108.0")
    assert ctx_approach.room_to_next_resistance_pct == D("8.00")
    assert ctx_approach.overhead_vpvr_status == "UNKNOWN"

    # 2. Break observed (1 close above trigger)
    ctx_break = assess_long_resistance_context(
        close=D("100.8"),
        breakout_trigger=trig,
        closed_1h=[_bar_1h(0, "98.5", "99.9", "98.0", "99.5"), _bar_1h(1, "99.5", "101.0", "99.4", "100.8")],
        overhead_shelves=(D("106.0"),),
    )
    assert ctx_break.resistance_state == "BREAK_OBSERVED"

    # 3. Holding above resistance (2 closes above trigger)
    ctx_hold = assess_long_resistance_context(
        close=D("101.2"),
        breakout_trigger=trig,
        closed_1h=[_bar_1h(0, "99.5", "101.0", "99.4", "100.8"), _bar_1h(1, "100.8", "101.5", "100.2", "101.2")],
        overhead_shelves=(D("106.0"),),
    )
    assert ctx_hold.resistance_state == "HOLDING_ABOVE_RESISTANCE"

    # 4. Rejected at resistance (wicked trigger, closed weakly below)
    ctx_rej = assess_long_resistance_context(
        close=D("97.2"),
        breakout_trigger=trig,
        closed_1h=[_bar_1h(0, "98.5", "100.2", "98.2", "99.6"), _bar_1h(1, "99.6", "99.8", "96.8", "97.2")],
        overhead_shelves=(D("106.0"),),
    )
    assert ctx_rej.resistance_state == "REJECTED_AT_RESISTANCE"

    # 5. Limited room to next shelf (<1.5%)
    ctx_limited = assess_long_resistance_context(
        close=D("99.5"),
        breakout_trigger=trig,
        closed_1h=[_bar_1h(0, "98.5", "99.6", "98.0", "99.5")],
        overhead_shelves=(D("101.0"),),
    )
    assert ctx_limited.resistance_state == "EXTENDED_OR_LIMITED_ROOM"
    assert ctx_limited.room_to_next_resistance_pct == D("1.00")


def test_confirmed_coil_cross_and_hold_and_futures_native_graduation() -> None:
    trig = D("1.000")
    b0 = _bar_15m(1, "0.992", "0.999", "0.990", "0.997")
    b1 = _bar_15m(2, "0.997", "1.012", "0.996", "1.010", buy_share="0.60")
    b2_hold = _bar_15m(3, "1.010", "1.016", "1.002", "1.012", buy_share="0.55")
    b2_fail = _bar_15m(3, "1.010", "1.011", "0.991", "0.994", buy_share="0.40")

    assert confirmed_coil_cross_and_hold([b0, b1, b2_hold], trig, now=NOW) is True
    assert confirmed_coil_cross_and_hold([b0, b1, b2_fail], trig, now=NOW) is False

    inst = Instrument(
        id=InstrumentId(Venue.BINANCE_USDM, "PERPONLYUSDT"),
        asset_class=AssetClass.CRYPTO,
        market_kind=MarketKind.FUTURES,
        base_asset="PERPONLY",
        quote_asset="USDT",
        trading=True,
        price_tick=D("0.001"),
        quantity_step=D("1"),
        min_quantity=D("1"),
        min_notional=D("5"),
    )
    opp = CryptoOpportunity(
        instrument=inst,
        direction=Direction.LONG,
        regime=CryptoMarketRegime.VOLATILITY_SQUEEZE,
        setup_label=SetupLabel.RANGE_BOTTOM_ACCUMULATION_LONG,
        score=D("85"),
        score_breakdown=CryptoScreenerScoreBreakdown(
            trend_score=D("80"),
            momentum_score=D("80"),
            derivatives_score=D("80"),
            alpha_score=D("80"),
            volume_score=D("80"),
            structure_score=D("80"),
            macro_multiplier=D("1.0"),
            final_composite_score=D("85"),
        ),
        current_price=D("0.997"),
        atr14=D("0.015"),
        suggested_entry=D("0.990"),
        suggested_stop=D("0.950"),
        breakout_stop=D("0.950"),
        breakout_trigger=trig,
        suggested_targets=(D("1.080"), D("1.160"), D("1.240")),
        risk_reward_ratio=D("2.50"),
        btc_beta=D("1.0"),
        residual_return_24h=D("0.02"),
        funding_rate=D("0.00005"),
        oi_change_1h=D("0.01"),
        taker_ratio=D("1.15"),
        rationale=("ok",),
        macro_narrative="Neutral",
        checklist=tuple((f"Gate {i}", True, "ok") for i in range(5)),
        checklist_verification=ChecklistVerification(True, True, True, True, True),
        publication_lane="WATCHLIST_COIL",
    )
    quote = Quote(
        instrument_id=inst.id,
        bid=D("1.011"),
        ask=D("1.013"),
        last=D("1.012"),
        quote_volume_24h=D("5000000"),
        observed_at=NOW - timedelta(seconds=5),
    )

    # Futures-only (no Binance Spot listing) still qualifies on 2-bar hold
    grad_futures = graduate_coil_futures(
        opp, quote, [b0, b1, b2_hold], frozen_trigger=trig, now=NOW, evidence=None, require_hold=True
    )
    assert grad_futures is not None
    assert grad_futures.publication_lane == "ON_RADAR"
    assert grad_futures.resistance_state == "HOLDING_ABOVE_RESISTANCE"
    assert grad_futures.kinetic_reason == "confirmed_15m_hold_futures"

    # Optional supportive Spot evidence upgrades reason attribution
    spot_ev = SpotLeadEvidence(
        available=True,
        reason="spot_aligned",
        window_end=NOW - timedelta(minutes=15),
        observed_at=NOW - timedelta(seconds=10),
        spot_va6=D("1.60"),
        spot_taker_ratio_1h=D("1.25"),
        spot_aggressor_balance_6h=D("0.15"),
    )
    grad_spot = graduate_coil_futures(
        opp, quote, [b0, b1, b2_hold], frozen_trigger=trig, now=NOW, evidence=spot_ev, require_hold=True
    )
    assert grad_spot is not None
    assert grad_spot.kinetic_reason == "confirmed_15m_hold_with_spot"

    # 1-bar fakeout rejected
    assert (
        graduate_coil_futures(
            opp, quote, [b0, b1, b2_fail], frozen_trigger=trig, now=NOW, evidence=None, require_hold=True
        )
        is None
    )


def test_watchlist_prunes_gmx_style_resistance_rejection_and_exposes_trigger_distance() -> None:
    """Reproduces Dec 1 GMXUSDT resistance rejection: tested $8.875 (> $8.858 trigger), closed $8.453, live $8.488."""
    pub = datetime(2026, 12, 1, 13, 2, tzinfo=UTC)
    ep = AutoWatchEpisode(
        episode_id="gmx-rej-test",
        symbol="GMXUSDT",
        direction="long",
        setup_label="VCP_COMPRESSION_LONG",
        execution_mode="CEILING_BREAKOUT",
        score=D("98.3"),
        tick_size=D("0.001"),
        published_at=pub,
        expires_at=pub + timedelta(hours=48),
        signal_price=D("8.8395"),
        entry_price=D("8.858"),
        trigger_price=D("8.858"),
        stop_price=D("8.247"),
        target_1=D("9.342"),
        target_2=D("10.205"),
        target_3=D("11.012"),
        poc_price=D("8.475"),
        vah_price=D("8.814"),
        val_price=D("7.394"),
        status=AutoWatchStatus.WATCHLIST,
        radar_presence=RadarPresence.EVICTED_FROM_RADAR,
        eviction_reason="radar_gates_degraded",
        checklist=tuple(
            {"title": t, "passed": True, "status": "passed", "detail": "ok"}
            for t in (
                "Trend Baseline",
                "Anti-Chasing Validated",
                "Value Acceptance",
                "Volatility Compression",
                "Smart Money Absorption",
            )
        ),
        last_price=D("8.8395"),
    )
    # Trigger distance & room serialization
    wire = ep.as_dict(now=pub + timedelta(minutes=5))
    assert wire["dist_to_trigger_pct"] == 0.21
    assert wire["room_trigger_to_t1_pct"] == 5.46

    # Post-publication bars reproducing GMXUSDT Dec 1 13:00-16:00 UTC resistance crash
    c_13 = Candle(
        opened_at=datetime(2026, 12, 1, 13, 0, tzinfo=UTC),
        closed_at=datetime(2026, 12, 1, 14, 0, tzinfo=UTC),
        open=D("8.829"),
        high=D("8.875"),
        low=D("8.782"),
        close=D("8.808"),
        volume=D("1000"),
        quote_volume=D("8800"),
        taker_buy_quote_volume=D("4500"),
        closed=True,
    )
    c_14 = Candle(
        opened_at=datetime(2026, 12, 1, 14, 0, tzinfo=UTC),
        closed_at=datetime(2026, 12, 1, 15, 0, tzinfo=UTC),
        open=D("8.809"),
        high=D("8.812"),
        low=D("8.582"),
        close=D("8.675"),
        volume=D("1000"),
        quote_volume=D("8600"),
        taker_buy_quote_volume=D("3500"),
        closed=True,
    )
    c_15 = Candle(
        opened_at=datetime(2026, 12, 1, 15, 0, tzinfo=UTC),
        closed_at=datetime(2026, 12, 1, 16, 0, tzinfo=UTC),
        open=D("8.673"),
        high=D("8.706"),
        low=D("8.442"),
        close=D("8.453"),
        volume=D("1000"),
        quote_volume=D("8500"),
        taker_buy_quote_volume=D("3600"),
        closed=True,
    )
    ref_now = datetime(2026, 12, 1, 16, 2, tzinfo=UTC)
    updated = evaluate_auto_watch_episode(
        ep,
        candles=[c_13, c_14, c_15],
        live_price=D("8.488"),
        live_observed_at=ref_now - timedelta(seconds=5),
        now=ref_now,
    )
    assert updated.status is AutoWatchStatus.HARD_INVALIDATED
    assert updated.resolution_reason == "failed_breakout_rejection"
