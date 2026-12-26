"""Tests for PBU Batch 2 shadow challengers:

1. Breadth counterfactuals (50% / 55% / 65% on identical decisions + logging candidates
   blocked solely by `broad_market_rally_guard` that pass full retest & quote/bracket checks).
2. Secondary shadow feature: strictly closed 4H EMA50 (`below_closed_4h_ema50`), including
   incremental contribution measurement over the 1H EMA20 <= 6% distance cap.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from algotrader.application.post_blowoff_unwind_watch import PostBlowoffUnwindWatchService
from algotrader.config import Settings
from algotrader.domain.models import (
    AssetClass,
    Candle,
    Instrument,
    InstrumentId,
    MarketKind,
    Quote,
    Venue,
)
from algotrader.domain.post_blowoff_unwind_watch import (
    DEFAULT_PBU_POLICY,
    POLICY_VERSION,
    PbuBreakdownSourceBar,
    PbuBreakdownTrigger,
    PbuEnrollmentDerivatives,
    PbuTrack,
    PbuWatchEpisode,
    PbuWatchState,
    advance_pbu_episode,
    build_pbu_episode_checklist,
    build_pbu_stage_checklist,
    compute_pbu_btc_closed_1h_ema20_state,
    compute_pbu_closed_4h_ema50_state,
    evaluate_pbu_radar_graduation,
    has_verified_pbu_net_pump,
    is_actionable_pbu_watchlist_stage,
    passes_pbu_breadth_cap,
    summarize_pbu_episodes,
)
from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore
from scripts.research_pbu_m3_scorecard import build_m3_scorecard


def _make_4h_series(
    now: datetime,
    *,
    count: int = 60,
    start_price: float = 120.0,
    step: float = -0.2,
    include_open_tail: bool = False,
) -> list[Candle]:
    last_close = now.replace(minute=0, second=0, microsecond=0)
    last_close = last_close - timedelta(hours=last_close.hour % 4)
    bars: list[Candle] = []
    for i in range(count):
        closed_at = last_close - timedelta(hours=4 * (count - 1 - i))
        opened_at = closed_at - timedelta(hours=4)
        px = Decimal(f"{start_price + step * i:.4f}")
        bars.append(
            Candle(
                opened_at=opened_at,
                closed_at=closed_at,
                open=px,
                high=px * Decimal("1.01"),
                low=px * Decimal("0.99"),
                close=px,
                volume=Decimal("1000"),
                quote_volume=Decimal("100000"),
                closed=True,
            )
        )
    if include_open_tail:
        # Unclosed/future 4H bar MUST be ignored by strictly causal closed-4H EMA50 computation.
        bars.append(
            Candle(
                opened_at=last_close,
                closed_at=last_close + timedelta(hours=4),
                open=Decimal("500"),
                high=Decimal("500"),
                low=Decimal("500"),
                close=Decimal("500"),
                volume=Decimal("1000"),
                quote_volume=Decimal("100000"),
                closed=False,
            )
        )
    return bars


def test_closed_4h_ema50_strictly_causal_and_validates_freshness() -> None:
    now = datetime(2026, 12, 7, 4, 2, tzinfo=UTC)
    bars = _make_4h_series(now, count=60, start_price=120.0, step=-0.2, include_open_tail=True)
    # Closed 4H series ends around 108.2; EMA50 is around ~111.5.
    ema50_a, below_a, reason_a = compute_pbu_closed_4h_ema50_state(
        entry_price=Decimal("100.0"), candles_4h=bars, now=now
    )
    assert reason_a is None
    assert ema50_a is not None
    assert Decimal("105") < ema50_a < Decimal("120")  # Unclosed 500 bar ignored!
    assert below_a is True

    _, below_b, reason_b = compute_pbu_closed_4h_ema50_state(
        entry_price=Decimal("130.0"), candles_4h=bars, now=now
    )
    assert reason_b is None
    assert below_b is False

    # Stale 4H series (> 4h05m old) returns explicit missing_reason rather than guessing.
    stale_ema, stale_below, stale_reason = compute_pbu_closed_4h_ema50_state(
        entry_price=Decimal("100.0"),
        candles_4h=bars,
        now=now + timedelta(hours=5),
    )
    assert stale_ema is None
    assert stale_below is None
    assert stale_reason == "stale_closed_4h_bars"

    # Insufficient bars (< 50) returns explicit missing_reason.
    short_ema, short_below, short_reason = compute_pbu_closed_4h_ema50_state(
        entry_price=Decimal("100.0"), candles_4h=bars[:30], now=now
    )
    assert short_ema is None
    assert short_below is None
    assert short_reason == "insufficient_closed_4h_bars"


def test_breadth_cap_helper_and_store_roundtrip_backward_compatibility(tmp_path: Path) -> None:
    assert passes_pbu_breadth_cap(Decimal("49.99"), max_pct=Decimal("50.0")) is True
    assert passes_pbu_breadth_cap(Decimal("50.00"), max_pct=Decimal("50.0")) is True
    assert passes_pbu_breadth_cap(Decimal("50.01"), max_pct=Decimal("50.0")) is False
    assert passes_pbu_breadth_cap(None, max_pct=Decimal("50.0")) is None

    store = PostBlowoffUnwindWatchStore(tmp_path / "pbu_b2.sqlite")
    t0 = datetime(2026, 12, 7, 4, 0, tzinfo=UTC)
    ep = PbuWatchEpisode(
        episode_id="ep-b2-1",
        symbol="B2USDT",
        base_asset="B2",
        state=PbuWatchState.WATCHING,
        enrolled_at=t0,
        expires_at=t0 + timedelta(hours=24),
        updated_at=t0,
        entry_price=Decimal("100"),
        stop_price=Decimal("110"),
        target_price=Decimal("80"),
        atr_1h=Decimal("3"),
        risk_fraction=Decimal("0.10"),
        range_48h_pct=Decimal("45"),
        drawdown_from_peak_pct=Decimal("-20"),
        pos_in_range_48h=Decimal("0.30"),
        quote_volume_24h=Decimal("40000000"),
        latest_price=Decimal("100"),
        track=PbuTrack.HTF_DOWNTREND_FAILED_RETEST,
        pre_peak_pump_pct=Decimal("55"),
        conviction_tier="tier_a",
        rel_ret_6h_vs_btc=Decimal("-4.0"),
        dist_below_1h_ema20_pct=Decimal("3.2000"),
        enrollment_market_breadth_24h_pct=Decimal("48.50"),
        ema50_4h=Decimal("112.40"),
        below_closed_4h_ema50=True,
        closed_4h_ema50_missing_reason=None,
    )
    store.save_cycle({"cycle_id": "c1", "evaluated_at": t0.isoformat(), "status": "ok"}, [ep])
    loaded = store.get_episode("ep-b2-1")
    assert loaded is not None
    assert loaded.enrollment_market_breadth_24h_pct == Decimal("48.50")
    assert loaded.ema50_4h == Decimal("112.40")
    assert loaded.below_closed_4h_ema50 is True
    assert loaded.as_dict()["breadth_le_50"] is True
    assert loaded.as_dict()["breadth_le_55"] is True

    # Legacy JSON missing Batch 2 fields deserializes cleanly as None.
    raw = json.loads(store._serialize_episode(loaded))
    for k in (
        "enrollment_market_breadth_24h_pct",
        "ema50_4h",
        "below_closed_4h_ema50",
        "closed_4h_ema50_missing_reason",
    ):
        raw.pop(k, None)
    legacy = store._deserialize_episode(json.dumps(raw))
    assert legacy.enrollment_market_breadth_24h_pct is None
    assert legacy.ema50_4h is None
    assert legacy.below_closed_4h_ema50 is None


@pytest.mark.asyncio
async def test_service_logs_breadth_above_65_counterfactual_and_captures_4h_ema50(tmp_path: Path) -> None:
    from tests.test_post_blowoff_unwind_watch import _blowoff_unwind_candles

    t0 = datetime(2026, 12, 7, 4, 0, tzinfo=UTC)
    c_qual = _blowoff_unwind_candles(t0, peak=1.60, low_base=1.00, final_close=1.12)
    c_quiet = _blowoff_unwind_candles(t0, peak=1.05, low_base=1.00, final_close=1.04)
    c_4h = _make_4h_series(t0, count=60, start_price=1.40, step=-0.002)

    def _inst(sym: str) -> Instrument:
        return Instrument(
            id=InstrumentId(Venue.BINANCE_USDM, sym),
            base_asset=sym.removesuffix("USDT"),
            quote_asset="USDT",
            asset_class=AssetClass.CRYPTO,
            market_kind=MarketKind.FUTURES,
            trading=True,
            price_tick=Decimal("0.0001"),
            quantity_step=Decimal("1"),
            min_quantity=Decimal("1"),
            min_notional=Decimal("5"),
        )

    def _q(sym: str, px: str, chg: str) -> Quote:
        p = Decimal(px)
        return Quote(
            instrument_id=InstrumentId(Venue.BINANCE_USDM, sym),
            bid=p,
            ask=p * Decimal("1.0002"),
            last=p,
            quote_volume_24h=Decimal("45000000"),
            price_change_pct_24h=Decimal(chg),
            observed_at=t0,
            received_at=t0,
            exchange_observed_at=t0,
            book_observed_at=t0,
            ticker_observed_at=t0,
        )

    # Case 1: Broad market rally (80% breadth -> 4 of 5 quotes green) blocks BLURUSDT live,
    # but logs it cleanly in `breadth_counterfactual_challenger.would_qualify_above_65_this_cycle`!
    insts_rally = [_inst("BLURUSDT"), _inst("G1USDT"), _inst("G2USDT"), _inst("G3USDT"), _inst("G4USDT"), _inst("BTCUSDT")]
    quotes_rally = [
        _q("BLURUSDT", "1.1200", "-20"),
        _q("G1USDT", "1.0", "5"),
        _q("G2USDT", "1.0", "5"),
        _q("G3USDT", "1.0", "5"),
        _q("G4USDT", "1.0", "5"),
        _q("BTCUSDT", "90000", "1"),
    ]

    class _Market:
        def __init__(self, insts: list[Instrument], quotes: list[Quote]) -> None:
            self._insts = insts
            self._quotes = quotes

        async def instruments(self) -> list[Instrument]:
            return self._insts

        async def quotes(self, instruments: list[Instrument]) -> list[Quote]:
            return self._quotes

        async def candles(self, instrument: Instrument, timeframe: str, limit: int) -> list[Candle]:
            if timeframe == "4h":
                return c_4h
            if instrument.id.symbol == "BLURUSDT":
                return c_qual
            return c_quiet

    store1 = PostBlowoffUnwindWatchStore(tmp_path / "rally.sqlite")
    svc1 = PostBlowoffUnwindWatchService(
        store1,
        Settings(pbu_minute_outcomes_enabled=False, pbu_v5_high_conviction_htf_enabled=False),
    )
    cyc_rally = await svc1.run_cycle(_Market(insts_rally, quotes_rally), evaluated_at=t0, capture_4h_ema50=True)  # type: ignore[arg-type]

    assert cyc_rally["enrolled_count"] == 0
    assert cyc_rally["rejection_counts"].get("broad_market_rally_guard", 0) >= 1
    cf = cyc_rally["breadth_counterfactual_challenger"]
    assert cf["live_max_breadth_pct"] == 65.0
    assert cf["would_qualify_above_65_count_this_cycle"] == 1
    assert cf["would_qualify_above_65_this_cycle"][0]["symbol"] == "BLURUSDT"

    # Case 2: Normal breadth (40% -> <= 50%) enrolls BLURUSDT and captures closed 4H EMA50 + enrollment breadth!
    quotes_bear = [
        _q("BLURUSDT", "1.1200", "-20"),
        _q("G1USDT", "1.0", "-5"),
        _q("G2USDT", "1.0", "-5"),
        _q("G3USDT", "1.0", "5"),
        _q("G4USDT", "1.0", "5"),
        _q("BTCUSDT", "90000", "-1"),
    ]
    store2 = PostBlowoffUnwindWatchStore(tmp_path / "bear.sqlite")
    svc2 = PostBlowoffUnwindWatchService(
        store2,
        Settings(pbu_minute_outcomes_enabled=False, pbu_v5_high_conviction_htf_enabled=False),
    )
    cyc_bear = await svc2.run_cycle(_Market(insts_rally, quotes_bear), evaluated_at=t0, capture_4h_ema50=True)  # type: ignore[arg-type]

    assert cyc_bear["enrolled_count"] == 1
    assert cyc_bear["breadth_counterfactual_challenger"]["enrolled_le_50_this_cycle"] == 1
    assert cyc_bear["closed_4h_ema50_challenger"]["captured_this_cycle"] == 1
    assert cyc_bear["closed_4h_ema50_challenger"]["below_4h_ema50_this_cycle"] == 1
    ep = store2.active_episodes()[0]
    assert ep.enrollment_market_breadth_24h_pct is not None
    assert ep.enrollment_market_breadth_24h_pct <= Decimal("50.0")
    assert ep.below_closed_4h_ema50 is True
    assert ep.ema50_4h is not None


@pytest.mark.asyncio
async def test_m3_scorecard_batch2_breadth_and_incremental_4h_ema50_slices() -> None:
    t0 = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)

    def _ep(
        idx: int,
        *,
        dist: float | None,
        breadth: float | None,
        below_4h: bool | None,
        r: float,
        miss_4h: str | None = None,
    ) -> dict[str, Any]:
        enr = t0 + timedelta(hours=idx)
        return {
            "episode_id": f"b2-{idx}",
            "symbol": f"B{idx}USDT",
            "policy_version": DEFAULT_PBU_POLICY.version,
            "state": "target_reached" if r > 0 else "stop_breached",
            "enrolled_at": enr.isoformat(),
            "resolved_at": (enr + timedelta(hours=4)).isoformat(),
            "conviction_tier": "tier_a",
            "pre_peak_pump_pct": 55.0,
            "rel_ret_6h_vs_btc": -4.0,
            "hours_since_peak": 8,
            "rsi_1h": 42.0,
            "risk_pct": 10.0,
            "dist_below_1h_ema20_pct": dist,
            "enrollment_market_breadth_24h_pct": breadth,
            "below_closed_4h_ema50": below_4h,
            "closed_4h_ema50_missing_reason": miss_4h,
            "realized_r": r,
            "be_simulated_r": r,
            "partial_t1_be_simulated_r": r,
            "partial_t1_075r_be_simulated_r": r,
        }

    rows = [
        _ep(1, dist=3.0, breadth=42.0, below_4h=True, r=1.98),
        _ep(2, dist=4.5, breadth=53.0, below_4h=False, r=1.50),
        _ep(3, dist=8.0, breadth=61.0, below_4h=False, r=-1.01),
        _ep(4, dist=5.0, breadth=48.0, below_4h=None, r=1.00, miss_4h="stale_closed_4h_bars"),
        # Untracked legacy episode (all Batch 2 fields None)
        _ep(5, dist=None, breadth=None, below_4h=None, r=1.20),
    ]
    report = await build_m3_scorecard(rows, archive_dir=None)
    m3a = report["m3a_exit_selection"]
    # Baseline primary untouched (all 5 episodes).
    assert m3a["primary"]["paired_measured_count"] == 5

    br = m3a["breadth_challenger_read_only"]
    assert br["recorded_tier_a_count"] == 4
    assert br["untracked_legacy_tier_a_count"] == 1
    assert br["breadth_le_50"]["resolved_count"] == 2
    assert br["breadth_le_55"]["resolved_count"] == 3
    assert br["breadth_le_65"]["resolved_count"] == 4
    assert br["breadth_50_to_65_excluded_slice"]["resolved_count"] == 2

    h4 = m3a["closed_4h_ema50_challenger_read_only"]
    assert h4["recorded_tier_a_count"] == 3
    assert h4["untracked_legacy_tier_a_count"] == 1
    assert h4["missing_reason_counts"] == {"stale_closed_4h_bars": 1}
    assert h4["standalone"]["below_closed_4h_ema50"]["resolved_count"] == 1
    assert h4["standalone"]["above_or_eq_closed_4h_ema50"]["resolved_count"] == 2
    # Incremental lift strictly inside EMA20 <= 6% cohort: row 1 (True) vs row 2 (False); row 4 missing.
    inc = h4["incremental_over_ema20_dist_le_6"]
    assert inc["ema20_le_6_and_below_4h_ema50"]["resolved_count"] == 1
    assert inc["ema20_le_6_and_above_or_eq_4h_ema50"]["resolved_count"] == 1


@pytest.mark.asyncio
async def test_dead_cat_bounce_filtered_from_watchlist_and_tracked_in_scorecard(tmp_path: Path) -> None:
    assert has_verified_pbu_net_pump(Decimal("15.0")) is True
    assert has_verified_pbu_net_pump(Decimal("45.5")) is True
    assert has_verified_pbu_net_pump(Decimal("-39.7")) is False
    assert has_verified_pbu_net_pump(Decimal("-69.3")) is False
    assert has_verified_pbu_net_pump(None) is None

    # Staged card: EVAA-like dead-cat bounce (+97.3% off crash wick, -69.3% vs 72h open) MUST be blocked from Watchlist.
    base_stage = {
        "symbol": "EVAAUSDT",
        "stage": "exhaustion_staging",
        "reason": "awaiting_ordered_ema20_retest",
        "conviction_tier": "tier_a",
        "pre_peak_pump_pct": 97.3,
        "below_ema80": True,
        "volume_decay_ratio": 0.37,
        "rsi_1h": 37.8,
        "drawdown_from_peak_pct": -28.7,
        "rel_ret_6h_vs_btc": -6.2,
        "last_price": 0.434,
        "ema20_1h": 0.445,
    }
    assert is_actionable_pbu_watchlist_stage({**base_stage, "net_pump_vs_72h_open_pct": -69.3}) is False
    assert is_actionable_pbu_watchlist_stage({**base_stage, "net_pump_vs_72h_open_pct": 42.0}) is True
    # Legacy staged row (None) stays backward-compatible.
    assert is_actionable_pbu_watchlist_stage(base_stage) is True

    stage_checks = build_pbu_stage_checklist({**base_stage, "net_pump_vs_72h_open_pct": -69.3})
    assert stage_checks[2]["passed"] is False
    assert "Dead-cat bounce" in stage_checks[2]["detail"]

    # Active episode: XPL-like dead-cat bounce (+20.9% off crash wick, -39.7% vs 72h open) -> SHADOW_ONLY lane.
    t0 = datetime(2026, 12, 7, 13, 0, tzinfo=UTC)
    trig = PbuBreakdownTrigger(
        price=Decimal("0.0228"),
        price_tick=Decimal("0.0001"),
        retest_ema20=Decimal("0.0242"),
        source_bars=(
            PbuBreakdownSourceBar(
                opened_at=t0 - timedelta(hours=1),
                closed_at=t0,
                open=Decimal("0.0240"),
                high=Decimal("0.0245"),
                low=Decimal("0.0228"),
                close=Decimal("0.0230"),
            ),
        ),
        frozen_at=t0,
    )
    ep_xpl = PbuWatchEpisode(
        episode_id="ep-xpl-dcb",
        symbol="XPLUSDT",
        base_asset="XPL",
        state=PbuWatchState.WATCHING,
        enrolled_at=t0,
        expires_at=t0 + timedelta(hours=24),
        updated_at=t0,
        entry_price=Decimal("0.0230"),
        stop_price=Decimal("0.0259"),
        target_price=Decimal("0.0172"),
        atr_1h=Decimal("0.0008"),
        risk_fraction=Decimal("0.126"),
        range_48h_pct=Decimal("22.5"),
        drawdown_from_peak_pct=Decimal("-17.1"),
        pos_in_range_48h=Decimal("0.10"),
        quote_volume_24h=Decimal("40000000"),
        latest_price=Decimal("0.0230"),
        track=PbuTrack.HTF_DOWNTREND_FAILED_RETEST,
        pre_peak_pump_pct=Decimal("20.9"),
        net_pump_vs_72h_open_pct=Decimal("-39.70"),
        peak_vs_98h_high_ratio=Decimal("0.5600"),
        conviction_tier="tier_a",
        rel_ret_6h_vs_btc=Decimal("-0.3"),
        below_ema80=True,
        breakdown_trigger=trig,
    )
    lane, reason, _ = evaluate_pbu_radar_graduation(
        ep_xpl, current_policy_version=DEFAULT_PBU_POLICY.version, now=t0 + timedelta(minutes=5)
    )
    assert lane == "SHADOW_ONLY"
    assert reason == "dead_cat_bounce_below_net_72h_pump"
    ep_checks = build_pbu_episode_checklist(
        ep_xpl, current_policy_version=DEFAULT_PBU_POLICY.version, now=t0 + timedelta(minutes=5)
    )
    assert ep_checks[2]["passed"] is False
    assert "Dead-cat bounce" in ep_checks[2]["detail"]

    # SQLite roundtrip preserves net_pump_vs_72h_open_pct and peak_vs_98h_high_ratio cleanly.
    store = PostBlowoffUnwindWatchStore(tmp_path / "pbu_dcb.sqlite")
    store.save_cycle({"cycle_id": "dcb1", "evaluated_at": t0.isoformat(), "status": "ok"}, [ep_xpl])
    loaded = store.get_episode("ep-xpl-dcb")
    assert loaded is not None
    assert loaded.net_pump_vs_72h_open_pct == Decimal("-39.70")
    assert loaded.peak_vs_98h_high_ratio == Decimal("0.5600")

    # Scorecard tracks true net pump (>=15%) vs DCB (<15%) without altering primary paired count.
    rows = [
        {
            "episode_id": "np-1",
            "symbol": "TRUEUSDT",
            "policy_version": DEFAULT_PBU_POLICY.version,
            "state": "target_reached",
            "enrolled_at": t0.isoformat(),
            "resolved_at": (t0 + timedelta(hours=5)).isoformat(),
            "conviction_tier": "tier_a",
            "pre_peak_pump_pct": 45.0,
            "net_pump_vs_72h_open_pct": 32.0,
            "peak_vs_98h_high_ratio": 1.0,
            "dist_below_1h_ema20_pct": 3.5,
            "rel_ret_6h_vs_btc": -4.0,
            "hours_since_peak": 10,
            "rsi_1h": 42.0,
            "risk_pct": 10.0,
            "realized_r": 1.98,
            "be_simulated_r": 1.98,
            "partial_t1_be_simulated_r": 1.50,
            "partial_t1_075r_be_simulated_r": 1.56,
        },
        {
            "episode_id": "np-2",
            "symbol": "DCBUSDT",
            "policy_version": DEFAULT_PBU_POLICY.version,
            "state": "stop_breached",
            "enrolled_at": (t0 + timedelta(hours=1)).isoformat(),
            "resolved_at": (t0 + timedelta(hours=4)).isoformat(),
            "conviction_tier": "tier_a",
            "pre_peak_pump_pct": 21.0,
            "net_pump_vs_72h_open_pct": -39.7,
            "peak_vs_98h_high_ratio": 0.56,
            "dist_below_1h_ema20_pct": 2.0,
            "rel_ret_6h_vs_btc": -1.0,
            "hours_since_peak": 47,
            "rsi_1h": 38.0,
            "risk_pct": 12.0,
            "realized_r": -1.01,
            "be_simulated_r": -1.01,
            "partial_t1_be_simulated_r": -1.01,
            "partial_t1_075r_be_simulated_r": -1.01,
        },
    ]
    report = await build_m3_scorecard(rows, archive_dir=None)
    m3a = report["m3a_exit_selection"]
    assert m3a["primary"]["paired_measured_count"] == 2
    np_sec = m3a["net_pump_challenger_read_only"]
    assert np_sec["recorded_tier_a_count"] == 2
    assert np_sec["tier_a_net_pump_ge_15"]["resolved_count"] == 1
    assert np_sec["tier_a_net_pump_lt_15_dcb"]["resolved_count"] == 1
    assert np_sec["tier_a_peak_vs_98h_ge_090"]["resolved_count"] == 1
    assert np_sec["tier_a_net_pump_ge_15_and_ema20_le_6"]["resolved_count"] == 1


def test_net_72h_pump_and_98h_peak_ratio_require_full_contiguous_lookback() -> None:
    from algotrader.domain.post_blowoff_unwind_watch import evaluate_pbu_candidate
    from tests.test_post_blowoff_unwind_watch import _blowoff_unwind_candles

    t0 = datetime(2026, 12, 7, 14, 0, tzinfo=UTC)
    q = Quote(
        instrument_id=InstrumentId(Venue.BINANCE_USDM, "NEWUSDT"),
        bid=Decimal("1.1200"),
        ask=Decimal("1.1202"),
        last=Decimal("1.1200"),
        quote_volume_24h=Decimal("45000000"),
        price_change_pct_24h=Decimal("-18.0"),
        observed_at=t0,
        received_at=t0,
        exchange_observed_at=t0,
        book_observed_at=t0,
        ticker_observed_at=t0,
    )
    # 60 closed 1H bars (< 72h, < 98h): both labeled metrics MUST stay None (unknown).
    c60 = _blowoff_unwind_candles(t0, peak=1.60, low_base=1.00, final_close=1.12, bars_count=60)
    ev60 = evaluate_pbu_candidate(
        "NEWUSDT", c60, now=t0, quote=q, tick_size=Decimal("0.0001"),
        market_breadth_24h_pct=Decimal("45.0"), btc_ret_6h_pct=Decimal("-1.0"),
    )
    assert ev60.net_pump_vs_72h_open_pct is None
    assert ev60.peak_vs_98h_high_ratio is None

    # 80 closed 1H bars (>= 72h, < 98h): net_72h populated, 98h ratio stays None.
    c80 = _blowoff_unwind_candles(t0, peak=1.60, low_base=1.00, final_close=1.12, bars_count=80)
    ev80 = evaluate_pbu_candidate(
        "NEWUSDT", c80, now=t0, quote=q, tick_size=Decimal("0.0001"),
        market_breadth_24h_pct=Decimal("45.0"), btc_ret_6h_pct=Decimal("-1.0"),
    )
    assert ev80.net_pump_vs_72h_open_pct is not None
    assert ev80.peak_vs_98h_high_ratio is None

    # 98 closed 1H bars (full coverage): BOTH metrics populated.
    c98 = _blowoff_unwind_candles(t0, peak=1.60, low_base=1.00, final_close=1.12, bars_count=98)
    ev98 = evaluate_pbu_candidate(
        "NEWUSDT", c98, now=t0, quote=q, tick_size=Decimal("0.0001"),
        market_breadth_24h_pct=Decimal("45.0"), btc_ret_6h_pct=Decimal("-1.0"),
    )
    assert ev98.net_pump_vs_72h_open_pct is not None
    assert ev98.peak_vs_98h_high_ratio is not None


@pytest.mark.asyncio
async def test_v42_rebound_veto_enrollment_and_unified_tier_b_blowoff_watchlist(tmp_path: Path) -> None:
    from dataclasses import replace as dc_replace

    from algotrader.domain.post_blowoff_unwind_watch import (
        POLICY_VERSION,
        create_pbu_episode,
        evaluate_pbu_candidate,
        evaluate_pbu_radar_graduation,
        summarize_pbu_episodes,
    )
    from tests.test_post_blowoff_unwind_watch import _blowoff_unwind_candles

    t0 = datetime(2026, 12, 17, 5, 0, tzinfo=UTC)
    raw = _blowoff_unwind_candles(t0, peak=1.90, low_base=1.00, final_close=1.12, bars_count=98)
    # High recent volume -> volume_decay > 0.70 -> tier_b blow-off
    tb_bars = [
        dc_replace(bar, volume=Decimal("2000000")) if idx >= 92 else bar
        for idx, bar in enumerate(raw)
    ]
    q = Quote(
        instrument_id=InstrumentId(Venue.BINANCE_USDM, "SKYAIUSDT"),
        bid=Decimal("1.1200"),
        ask=Decimal("1.1202"),
        last=Decimal("1.1200"),
        quote_volume_24h=Decimal("45000000"),
        price_change_pct_24h=Decimal("-18.0"),
        observed_at=t0,
        received_at=t0,
        exchange_observed_at=t0,
        book_observed_at=t0,
        ticker_observed_at=t0,
    )

    # 1. Rebound veto (>= +3pp vs BTC) is enforced at enrollment in v4.2!
    ev_rebound = evaluate_pbu_candidate(
        "SKYAIUSDT",
        tb_bars,
        now=t0,
        quote=q,
        tick_size=Decimal("0.0001"),
        market_breadth_24h_pct=Decimal("45.0"),
        btc_ret_6h_pct=Decimal("-10.0"),  # coin ret_6h > -7% -> rel_6h >= +3pp
    )
    assert ev_rebound.qualified is False
    assert ev_rebound.reason == "rebound_veto_rel6h_above_3pp"

    # 2. Clean TIER B blow-off qualifies and graduates directly to WATCHLIST under v4.2!
    ev_ok = evaluate_pbu_candidate(
        "SKYAIUSDT",
        tb_bars,
        now=t0,
        quote=q,
        tick_size=Decimal("0.0001"),
        market_breadth_24h_pct=Decimal("45.0"),
        btc_ret_6h_pct=Decimal("5.0"),
    )
    assert ev_ok.qualified is True
    assert ev_ok.conviction_tier == "tier_b"
    ep = create_pbu_episode(symbol="SKYAIUSDT", base_asset="SKYAI", evaluation=ev_ok, now=t0)
    lane, reason, _ = evaluate_pbu_radar_graduation(
        ep, current_policy_version=POLICY_VERSION, now=t0 + timedelta(minutes=5)
    )
    assert lane == "WATCHLIST"
    assert reason == "awaiting_closed_bar_breakdown"
    s = summarize_pbu_episodes([ep])
    assert s["by_quality"]["unified_blowoff"]["total_episodes"] == 1
    assert s["by_quality"]["tier_b_blowoff"]["total_episodes"] == 1
    assert s["by_quality"]["unified_blowoff_breadth_ge_25"]["total_episodes"] == 1
    assert s["graduation_readiness"]["cohort"] == "unified_blowoff"


@pytest.mark.asyncio
async def test_v42_parabolic_new_peak_resets_stop_breached_cooldown(tmp_path: Path) -> None:
    """POWERUSDT regression: STOP_BREACHED cooldown resets when a fresh parabolic peak >= 1.15x old peak forms."""
    from tests.test_post_blowoff_unwind_watch import (
        _blowoff_unwind_candles,
        _FakePbuMarket,
        _inst,
        _quote,
    )

    t0 = datetime(2026, 12, 17, 5, 0, tzinfo=UTC)
    db = tmp_path / "power_cooldown.sqlite3"
    store = PostBlowoffUnwindWatchStore(db)
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        state_db_path=db,
        post_blowoff_unwind_watch_enabled=True,
        pbu_v5_high_conviction_htf_enabled=False,
    )
    svc = PostBlowoffUnwindWatchService(store, settings)

    # Seed two recently resolved episodes inside 48h cooldown (12h ago):
    # - POWERUSDT: STOP_BREACHED at old peak 1.00 -> now ripped to 1.90 (>= 1.15x!) -> cooldown MUST reset!
    # - NORMALUSDT: STOP_BREACHED at old peak 1.80 -> new peak 1.90 (< 1.15x) -> cooldown MUST hold!
    # - EXPIREDUSDT: EXPIRED_24H at old peak 1.00 -> new peak 1.90 -> cooldown MUST hold (not STOP_BREACHED)!
    def _seed(sym: str, base: str, state: PbuWatchState, peak: str) -> PbuWatchEpisode:
        return PbuWatchEpisode(
            episode_id=f"seed-{sym}",
            symbol=sym,
            base_asset=base,
            state=state,
            enrolled_at=t0 - timedelta(hours=12),
            expires_at=t0 + timedelta(hours=12),
            updated_at=t0 - timedelta(hours=10),
            entry_price=Decimal("0.80"),
            stop_price=Decimal("0.92"),
            target_price=Decimal("0.56"),
            atr_1h=Decimal("0.03"),
            risk_fraction=Decimal("0.15"),
            range_48h_pct=Decimal("40.0"),
            drawdown_from_peak_pct=Decimal("-20.0"),
            pos_in_range_48h=Decimal("0.25"),
            quote_volume_24h=Decimal("50000000"),
            latest_price=Decimal("0.93"),
            peak_price=Decimal(peak),
            pre_peak_pump_pct=Decimal("30.0"),
            rel_ret_6h_vs_btc=Decimal("-2.0"),
            resolved_at=t0 - timedelta(hours=10),
            resolved_price=Decimal("0.93"),
            realized_r=Decimal("-1.013"),
        )

    store.save_cycle(
        {"cycle_id": "seed-cd", "evaluated_at": (t0 - timedelta(hours=10)).isoformat()},
        [
            _seed("POWERUSDT", "POWER", PbuWatchState.STOP_BREACHED, "1.00"),
            _seed("NORMALUSDT", "NORMAL", PbuWatchState.STOP_BREACHED, "1.80"),
            _seed("EXPIREDUSDT", "EXPIRED", PbuWatchState.EXPIRED_24H, "1.00"),
        ],
    )

    new_bars = _blowoff_unwind_candles(t0, peak=1.90, low_base=1.00, final_close=1.12, bars_count=98)
    btc_bars = _blowoff_unwind_candles(t0, peak=62000.0, low_base=61000.0, final_close=61800.0, bars_count=98)
    market = _FakePbuMarket(
        [_inst("BTCUSDT"), _inst("POWERUSDT", "POWER"), _inst("NORMALUSDT", "NORMAL"), _inst("EXPIREDUSDT", "EXPIRED")],
        [
            _quote("BTCUSDT", "61800", now=t0, vol_24h="5000000000", chg_24h="0.5"),
            _quote("POWERUSDT", "1.1200", now=t0, vol_24h="80000000", chg_24h="-24.0"),
            _quote("NORMALUSDT", "1.1200", now=t0, vol_24h="80000000", chg_24h="-18.0"),
            _quote("EXPIREDUSDT", "1.1200", now=t0, vol_24h="80000000", chg_24h="-18.0"),
        ],
        {"BTCUSDT": btc_bars, "POWERUSDT": new_bars, "NORMALUSDT": new_bars, "EXPIREDUSDT": new_bars},
    )
    cyc = await svc.run_cycle(market, evaluated_at=t0)
    assert cyc["cooldown_reset_new_peak_symbols"] == ["POWERUSDT"]
    assert cyc["rejection_counts"].get("cooldown_active") == 2
    assert [ep.symbol for ep in store.active_episodes()] == ["POWERUSDT"]


def test_v42_snapshot_computes_full_summary_beyond_100_episodes(tmp_path: Path) -> None:
    """Ensure snapshot() summarizes all stored episodes (>100) without silently truncating at 100."""
    t0 = datetime(2026, 12, 17, 5, 0, tzinfo=UTC)
    db = tmp_path / "over100.sqlite3"
    store = PostBlowoffUnwindWatchStore(db)
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        state_db_path=db,
        post_blowoff_unwind_watch_enabled=True,
    )
    svc = PostBlowoffUnwindWatchService(store, settings)
    eps = [
        PbuWatchEpisode(
            episode_id=f"ep-{i:03d}",
            symbol=f"T{i:03d}USDT",
            base_asset=f"T{i:03d}",
            state=PbuWatchState.TARGET_REACHED if i % 2 == 0 else PbuWatchState.STOP_BREACHED,
            enrolled_at=t0 - timedelta(hours=200 - i),
            expires_at=t0 - timedelta(hours=176 - i),
            updated_at=t0 - timedelta(hours=176 - i),
            entry_price=Decimal("1.00"),
            stop_price=Decimal("1.10"),
            target_price=Decimal("0.80"),
            atr_1h=Decimal("0.03"),
            risk_fraction=Decimal("0.10"),
            range_48h_pct=Decimal("45.0"),
            drawdown_from_peak_pct=Decimal("-20.0"),
            pos_in_range_48h=Decimal("0.25"),
            quote_volume_24h=Decimal("50000000"),
            latest_price=Decimal("0.80") if i % 2 == 0 else Decimal("1.10"),
            pre_peak_pump_pct=Decimal("45.0"),
            rel_ret_6h_vs_btc=Decimal("-2.0"),
            resolved_at=t0 - timedelta(hours=176 - i),
            resolved_price=Decimal("0.80") if i % 2 == 0 else Decimal("1.10"),
            resolved_return_pct=Decimal("20.0") if i % 2 == 0 else Decimal("-10.0"),
            realized_r=Decimal("1.98") if i % 2 == 0 else Decimal("-1.02"),
        )
        for i in range(115)
    ]
    store.save_cycle({"cycle_id": "bulk", "evaluated_at": t0.isoformat()}, eps)
    snap = svc.snapshot()
    assert snap["summary"]["measured_count"] == 115
    assert snap["summary"]["by_quality"]["unified_blowoff"]["measured_count"] == 115
    assert len(snap["resolved"]) == 115
    snap_capped = svc.snapshot(resolved_limit=50)
    assert snap_capped["summary"]["measured_count"] == 115
    assert len(snap_capped["resolved"]) == 50


def _make_1h_btc_series(
    now: datetime,
    *,
    closes: list[float],
    include_open_tail: bool = False,
    gap_index: int | None = None,
    stale_hours: int = 0,
) -> list[Candle]:
    last_close = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=stale_hours)
    bars: list[Candle] = []
    n = len(closes)
    for i, px in enumerate(closes):
        offset_from_end = n - 1 - i
        if gap_index is not None and i <= gap_index:
            offset_from_end += 1
        closed_at = last_close - timedelta(hours=offset_from_end)
        opened_at = closed_at - timedelta(hours=1)
        p = Decimal(f"{px:.2f}")
        bars.append(
            Candle(
                opened_at=opened_at,
                closed_at=closed_at,
                open=p,
                high=p + Decimal("50"),
                low=p - Decimal("50"),
                close=p,
                volume=Decimal("100"),
                closed=True,
            )
        )
    if include_open_tail:
        bars.append(
            Candle(
                opened_at=last_close,
                closed_at=last_close + timedelta(hours=1),
                open=Decimal("10000"),
                high=Decimal("10000"),
                low=Decimal("10000"),
                close=Decimal("10000"),
                volume=Decimal("10"),
                closed=False,
            )
        )
    return bars


def test_btc_closed_1h_ema20_shadow_helper_validation() -> None:
    t0 = datetime(2026, 12, 19, 10, 15, tzinfo=UTC)
    assert compute_pbu_btc_closed_1h_ema20_state([], now=t0) == (None, None, "missing_btc_1h_bars")

    short_bars = _make_1h_btc_series(t0, closes=[95000.0] * 19)
    assert compute_pbu_btc_closed_1h_ema20_state(short_bars, now=t0) == (
        None,
        None,
        "insufficient_closed_1h_bars",
    )

    down_bars = _make_1h_btc_series(
        t0,
        closes=[98000.0 - i * 120.0 for i in range(40)],
        include_open_tail=True,
    )
    ema20, below, miss = compute_pbu_btc_closed_1h_ema20_state(down_bars, now=t0)
    assert miss is None
    assert ema20 is not None
    assert below is True

    up_bars = _make_1h_btc_series(t0, closes=[92000.0 + i * 120.0 for i in range(40)])
    ema20_u, below_u, miss_u = compute_pbu_btc_closed_1h_ema20_state(up_bars, now=t0)
    assert miss_u is None
    assert ema20_u is not None
    assert below_u is False

    stale_bars = _make_1h_btc_series(t0, closes=[95000.0] * 30, stale_hours=2)
    assert compute_pbu_btc_closed_1h_ema20_state(stale_bars, now=t0) == (
        None,
        None,
        "stale_closed_1h_bars",
    )

    gapped_bars = _make_1h_btc_series(t0, closes=[95000.0] * 30, gap_index=20)
    assert compute_pbu_btc_closed_1h_ema20_state(gapped_bars, now=t0) == (
        None,
        None,
        "non_contiguous_1h_bars",
    )


def _make_bar(start: datetime, *, open_px: str, high_px: str, low_px: str, close_px: str) -> Candle:
    return Candle(
        opened_at=start,
        closed_at=start + timedelta(hours=1),
        open=Decimal(open_px),
        high=Decimal(high_px),
        low=Decimal(low_px),
        close=Decimal(close_px),
        volume=Decimal("1000"),
        closed=True,
    )


def test_p33_075r_trail_causal_next_bar_ratchet_and_stop_first(tmp_path: Path) -> None:
    """Verify causal activation, next-bar ratchet (no look-ahead), stop-first tie-break, and store round-trip."""
    t0 = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)
    # Entry=100, risk_fraction=0.10 -> stop=110, target(2R)=80, T1(0.75R)=92.5, trail_offset=7.5.
    base_ep = PbuWatchEpisode(
        episode_id="ep-trail-1",
        symbol="TRAILUSDT",
        base_asset="TRAIL",
        state=PbuWatchState.WATCHING,
        enrolled_at=t0,
        expires_at=t0 + timedelta(hours=24),
        updated_at=t0,
        entry_price=Decimal("100"),
        stop_price=Decimal("110"),
        target_price=Decimal("80"),
        atr_1h=Decimal("2.85"),
        risk_fraction=Decimal("0.10"),
        range_48h_pct=Decimal("55.0"),
        drawdown_from_peak_pct=Decimal("-18.0"),
        pos_in_range_48h=Decimal("0.30"),
        quote_volume_24h=Decimal("60000000"),
        latest_price=Decimal("100"),
        pre_peak_pump_pct=Decimal("60.0"),
        rel_ret_6h_vs_btc=Decimal("-4.0"),
        btc_ema20_1h=Decimal("95000"),
        btc_below_1h_ema20=True,
        entry_bid_price=Decimal("99.90"),
        entry_spread_bps=Decimal("20.00"),
    )

    # Bar 1: high=103 (below 110 stop, ABOVE next-bar stop 98.5), low=91 (<= 92.5 T1).
    # Must arm without stopping on bar 1, setting best_low=91 and next-bar trail_stop=98.5.
    b1 = _make_bar(t0, open_px="100", high_px="103", low_px="91", close_px="93")
    after_b1 = advance_pbu_episode(base_ep, now=t0 + timedelta(hours=1), quote=None, closed_1h_bars=[b1])
    assert after_b1.state is PbuWatchState.WATCHING
    assert after_b1.partial_t1_075r_trail_armed is True
    assert after_b1.partial_t1_075r_trail_best_low == Decimal("91")
    assert after_b1.partial_t1_075r_trail_stop_price == Decimal("98.500")
    assert after_b1.partial_t1_075r_trail_simulated_r is None

    # Bar 2: stays below 98.5 (high=96), flushes to low=85 (+1.5R) -> ratchets next-bar stop to 92.5 (+0.75R).
    b2 = _make_bar(t0 + timedelta(hours=1), open_px="93", high_px="96", low_px="85", close_px="87")
    # Bar 3: bounces to high=94 (>= 92.5 trail stop, < 100 BE stop) -> trail locks +0.75R on runner!
    b3 = _make_bar(t0 + timedelta(hours=2), open_px="87", high_px="94", low_px="86", close_px="93")
    # Bar 4: squeezes all the way to 111 -> baseline hits -1R stop, P33 BE exits at BE (100).
    b4 = _make_bar(t0 + timedelta(hours=3), open_px="93", high_px="111", low_px="93", close_px="110")
    resolved = advance_pbu_episode(
        base_ep, now=t0 + timedelta(hours=4), quote=None, closed_1h_bars=[b1, b2, b3, b4]
    )
    assert resolved.state is PbuWatchState.STOP_BREACHED
    assert resolved.realized_r is not None and resolved.realized_r < Decimal("-0.9")
    assert resolved.partial_t1_075r_be_simulated_r is not None
    assert resolved.partial_t1_075r_trail_simulated_r is not None
    # Trail locked +0.75R on remaining 67% (vs BE 0R on P33 BE), so trail strictly beats P33 BE!
    assert resolved.partial_t1_075r_trail_simulated_r > resolved.partial_t1_075r_be_simulated_r
    assert resolved.partial_t1_075r_trail_simulated_r > Decimal("0.70")
    assert resolved.as_dict()["first_bid_net_rr"] is not None

    # Stop-first intrabar tie-break: bar hits BOTH stop (111) and T1/target (79) on bar 1 -> full stop.
    b_tie = _make_bar(t0, open_px="100", high_px="111", low_px="79", close_px="85")
    tie_res = advance_pbu_episode(base_ep, now=t0 + timedelta(hours=1), quote=None, closed_1h_bars=[b_tie])
    assert tie_res.state is PbuWatchState.STOP_BREACHED
    assert tie_res.partial_t1_075r_trail_armed is False
    assert tie_res.partial_t1_075r_trail_simulated_r == tie_res.realized_r

    # Invalidation clears partial_t1_075r_trail_simulated_r to None.
    inv_res = advance_pbu_episode(base_ep, now=t0 + timedelta(hours=25), quote=None, closed_1h_bars=[])
    assert inv_res.state is PbuWatchState.INVALIDATED
    assert inv_res.partial_t1_075r_trail_simulated_r is None

    # SQLite persistence round-trip for all new shadow fields.
    store = PostBlowoffUnwindWatchStore(tmp_path / "trail_roundtrip.sqlite3")
    store.save_cycle({"cycle_id": "rt-1", "evaluated_at": (t0 + timedelta(hours=4)).isoformat()}, [resolved])
    loaded = store.list_episodes()[0]
    assert loaded.btc_ema20_1h == Decimal("95000")
    assert loaded.btc_below_1h_ema20 is True
    assert loaded.entry_bid_price == Decimal("99.90")
    assert loaded.entry_spread_bps == Decimal("20.00")
    assert loaded.partial_t1_075r_trail_armed is True
    assert loaded.partial_t1_075r_trail_best_low == Decimal("85")
    assert loaded.partial_t1_075r_trail_stop_price == Decimal("92.500")
    assert loaded.partial_t1_075r_trail_simulated_r == resolved.partial_t1_075r_trail_simulated_r


@pytest.mark.asyncio
async def test_v42_shadow_instrumentation_live_cycle_and_10_cohorts_without_policy_reset(
    tmp_path: Path,
) -> None:
    """Verify shadow BTC EMA20 + first-bid capture in run_cycle, 10 new cohorts, and unchanged v4.2 policy."""
    from dataclasses import replace as dc_replace

    from tests.test_post_blowoff_unwind_watch import (
        _blowoff_unwind_candles,
        _FakePbuMarket,
        _inst,
        _quote,
    )

    assert POLICY_VERSION == "pbu-shadow-watch-v5.0-unified-preloser"
    t0 = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    db = tmp_path / "shadow_v42.sqlite3"
    store = PostBlowoffUnwindWatchStore(db)
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        state_db_path=db,
        post_blowoff_unwind_watch_enabled=True,
        pbu_minute_outcomes_enabled=False,
        pbu_v5_high_conviction_htf_enabled=False,
    )
    svc = PostBlowoffUnwindWatchService(store, settings)
    token_bars = _blowoff_unwind_candles(t0, peak=2.00, low_base=1.00, final_close=1.18, bars_count=98)
    btc_bars = _make_1h_btc_series(t0, closes=[98000.0 - i * 80.0 for i in range(60)])
    market = _FakePbuMarket(
        [_inst("BTCUSDT"), _inst("BLOWUSDT", "BLOW")],
        [
            _quote("BTCUSDT", "93280", now=t0, vol_24h="5000000000", chg_24h="-2.0"),
            dc_replace(
                _quote("BLOWUSDT", "1.1800", now=t0, vol_24h="80000000", chg_24h="-18.0"),
                bid=Decimal("1.1790"),
                ask=Decimal("1.1810"),
            ),
        ],
        {"BTCUSDT": btc_bars, "BLOWUSDT": token_bars},
    )
    cyc = await svc.run_cycle(market, evaluated_at=t0)
    assert cyc["policy_version"] == "pbu-shadow-watch-v5.0-unified-preloser"
    assert cyc["enrolled_count"] == 1
    assert cyc["btc_1h_ema20_challenger"]["btc_below_1h_ema20"] is True
    assert cyc["btc_1h_ema20_challenger"]["enrolled_below_this_cycle"] == 1
    ep = store.active_episodes()[0]
    assert ep.btc_below_1h_ema20 is True
    assert ep.btc_ema20_1h is not None
    assert ep.entry_bid_price == Decimal("1.1790")
    assert ep.entry_spread_bps is not None and ep.entry_spread_bps > Decimal("0")
    assert ep.as_dict()["first_bid_net_rr"] is not None

    # Verify all 10 additive shadow cohorts + paired trail preservation without shrinking existing 4-arm count.
    ep_a = PbuWatchEpisode(
        episode_id="coh-a",
        symbol="AUSDT",
        base_asset="A",
        state=PbuWatchState.TARGET_REACHED,
        enrolled_at=t0 - timedelta(hours=30),
        expires_at=t0 - timedelta(hours=6),
        updated_at=t0 - timedelta(hours=6),
        entry_price=Decimal("1.00"),
        stop_price=Decimal("1.10"),
        target_price=Decimal("0.80"),
        atr_1h=Decimal("0.03"),
        risk_fraction=Decimal("0.10"),
        range_48h_pct=Decimal("50.0"),
        drawdown_from_peak_pct=Decimal("-20.0"),
        pos_in_range_48h=Decimal("0.20"),
        quote_volume_24h=Decimal("50000000"),
        latest_price=Decimal("0.80"),
        pre_peak_pump_pct=Decimal("60.0"),
        net_pump_vs_72h_open_pct=Decimal("35.0"),
        peak_vs_98h_high_ratio=Decimal("0.98"),
        rel_ret_6h_vs_btc=Decimal("-5.0"),
        btc_below_1h_ema20=True,
        prior_staging_cycles=1,
        resolved_at=t0 - timedelta(hours=6),
        resolved_price=Decimal("0.80"),
        resolved_return_pct=Decimal("20.0"),
        realized_r=Decimal("1.98"),
        be_simulated_r=Decimal("1.98"),
        partial_t1_be_simulated_r=Decimal("1.48"),
        partial_t1_075r_be_simulated_r=Decimal("1.56"),
        partial_t1_075r_trail_simulated_r=Decimal("1.56"),
        enrollment_derivatives=PbuEnrollmentDerivatives(
            captured_at=t0 - timedelta(hours=30),
            funding_rate=Decimal("-0.0008"),
            taker_buy_sell_ratio_1h=Decimal("0.85"),
        ),
    )
    ep_b = PbuWatchEpisode(
        episode_id="coh-b",
        symbol="BUSDT",
        base_asset="B",
        state=PbuWatchState.STOP_BREACHED,
        enrolled_at=t0 - timedelta(hours=28),
        expires_at=t0 - timedelta(hours=4),
        updated_at=t0 - timedelta(hours=4),
        entry_price=Decimal("1.00"),
        stop_price=Decimal("1.10"),
        target_price=Decimal("0.80"),
        atr_1h=Decimal("0.03"),
        risk_fraction=Decimal("0.10"),
        range_48h_pct=Decimal("50.0"),
        drawdown_from_peak_pct=Decimal("-20.0"),
        pos_in_range_48h=Decimal("0.20"),
        quote_volume_24h=Decimal("50000000"),
        latest_price=Decimal("1.10"),
        pre_peak_pump_pct=Decimal("40.0"),
        net_pump_vs_72h_open_pct=Decimal("-10.0"),
        peak_vs_98h_high_ratio=Decimal("0.72"),
        rel_ret_6h_vs_btc=Decimal("-2.0"),
        btc_below_1h_ema20=False,
        prior_staging_cycles=4,
        resolved_at=t0 - timedelta(hours=4),
        resolved_price=Decimal("1.10"),
        resolved_return_pct=Decimal("-10.0"),
        realized_r=Decimal("-1.02"),
        be_simulated_r=Decimal("-1.02"),
        partial_t1_be_simulated_r=Decimal("-1.02"),
        partial_t1_075r_be_simulated_r=Decimal("-1.02"),
        partial_t1_075r_trail_simulated_r=None,  # legacy row without trail arm
        enrollment_derivatives=PbuEnrollmentDerivatives(
            captured_at=t0 - timedelta(hours=28),
            funding_rate=Decimal("0.0001"),
            taker_buy_sell_ratio_1h=Decimal("1.12"),
        ),
    )
    summary = summarize_pbu_episodes([ep_a, ep_b])
    ub = summary["by_quality"]["unified_blowoff"]
    # Existing 4-arm paired count stays 2; nested trail paired count is strictly 1.
    assert ub["paired_exits"]["paired_measured_count"] == 2
    assert ub["paired_exits"]["partial33_t1_075r_trail_paired"]["paired_measured_count"] == 1
    assert ub["paired_exits"]["partial33_t1_075r_trail_paired"]["episode_ids"] == ["coh-a"]
    bq = summary["by_quality"]
    assert bq["unified_blowoff_btc_below_1h_ema20"]["measured_count"] == 1
    assert bq["unified_blowoff_btc_at_or_above_1h_ema20"]["measured_count"] == 1
    assert bq["unified_blowoff_staged_le_2"]["measured_count"] == 1
    assert bq["unified_blowoff_staged_ge_3"]["measured_count"] == 1
    assert bq["unified_blowoff_pk98_ge_090"]["measured_count"] == 1
    assert bq["unified_blowoff_pk98_lt_090"]["measured_count"] == 1
    assert bq["unified_blowoff_net_pump_ge_15"]["measured_count"] == 1
    assert bq["unified_blowoff_funding_le_0"]["measured_count"] == 1
    assert bq["unified_blowoff_funding_lt_neg_5bps"]["measured_count"] == 1
    assert bq["unified_blowoff_seller_taker_1h"]["measured_count"] == 1
