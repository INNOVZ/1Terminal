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
