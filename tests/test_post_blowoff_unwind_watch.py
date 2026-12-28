"""Unit, integration, ASGI, and performance tests for Shadow PBU Watch and lifecycle hygiene fixes."""

from __future__ import annotations

import os
import time
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from algotrader.api import portal
from algotrader.api.portal_app import create_app
from algotrader.application.auto_watchlist_service import AutoWatchlistService
from algotrader.application.post_blowoff_unwind_watch import PostBlowoffUnwindWatchService
from algotrader.config import Settings
from algotrader.domain.auto_watchlist import (
    AutoWatchEpisode,
    AutoWatchStatus,
    RadarPresence,
    classify_radar_eviction,
    evaluate_auto_watch_episode,
)
from algotrader.domain.models import (
    AssetClass,
    Candle,
    Instrument,
    InstrumentId,
    MarketKind,
    Quote,
    Venue,
)
from algotrader.domain.pbu_outcome_minutes import MINUTE_OUTCOME_VERSION
from algotrader.domain.post_blowoff_unwind_watch import (
    PbuFunnelStage,
    PbuTrack,
    PbuWatchPolicy,
    PbuWatchState,
    advance_pbu_episode,
    create_pbu_episode,
    evaluate_pbu_candidate,
    select_pbu_stage0_instruments,
)
from algotrader.domain.radar_lifecycle import should_preserve_in_profit_same_direction_thesis
from algotrader.domain.top_gainer_short_watch import TopGainerWatchEpisode, TopGainerWatchState
from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore
from algotrader.infrastructure.top_gainer_short_watch import TopGainerShortWatchStore

D = Decimal
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _inst(symbol: str, base: str | None = None, quote: str = "USDT", tick: str = "0.0001") -> Instrument:
    base_asset = base or symbol.removesuffix(quote)
    return Instrument(
        id=InstrumentId(Venue.BINANCE_USDM, symbol),
        base_asset=base_asset,
        quote_asset=quote,
        asset_class=AssetClass.CRYPTO,
        market_kind=MarketKind.FUTURES,
        trading=True,
        price_tick=D(tick),
        quantity_step=D("1"),
        min_quantity=D("1"),
        min_notional=D("5"),
    )


def _quote(
    symbol: str,
    last: str,
    *,
    now: datetime = T0,
    vol_24h: str = "35000000",
    chg_24h: str = "-18.5",
    spread_bps: str = "5",
) -> Quote:
    px = D(last)
    half = px * D(spread_bps) / D("20000")
    return Quote(
        instrument_id=InstrumentId(Venue.BINANCE_USDM, symbol),
        bid=px - half,
        ask=px + half,
        last=px,
        quote_volume_24h=D(vol_24h),
        price_change_pct_24h=D(chg_24h),
        observed_at=now,
    )


def _blowoff_unwind_candles(
    now: datetime,
    *,
    peak: float = 1.60,
    low_base: float = 1.00,
    final_close: float = 1.12,
    ret4_positive: bool = False,
    bars_count: int = 56,
) -> list[Candle]:
    """Generate contiguous closed 1H candles ending at `now` with a v3 HTF downtrend + failed EMA20 retest.

    Structure (when `ret4_positive=False`):
      - Early elevated distribution plateau peaking at `peak` (establishes high 1H EMA50 & 24h VWAP)
      - Controlled stair-step unwind into a bearish stack (`EMA20 < EMA50`, `RSI(14) ~ 38-48`, `ret_24h < 0`)
      - Dead-cat green bounce in the prior 2 bars tagging `1H EMA20`
      - Final closed bar rejects red (`close < open`, `close < prev_close`, `< EMA20`, `< 24h VWAP`)
    """
    candles: list[Candle] = []
    start = now - timedelta(hours=bars_count)
    peak_idx = bars_count - 26  # peaked 25h ago -> inside 48h window, 24h ago close is still elevated
    for i in range(bars_count):
        opened = start + timedelta(hours=i)
        closed = opened + timedelta(hours=1) - timedelta(milliseconds=1)
        if i < peak_idx:
            # Elevated base building toward peak so EMA50 stays well above final_close
            frac = i / max(1, peak_idx)
            mid = (low_base + peak) * 0.52 + (peak * 0.94 - (low_base + peak) * 0.52) * frac
            o, c = mid * 0.992, mid * 1.008
            h, lo = max(o, c) * 1.01, min(o, c) * 0.99
        elif i == peak_idx:
            o, c, h, lo = peak * 0.95, peak * 0.97, peak, peak * 0.94
        elif i < bars_count - 14:
            # Initial unwind from peak down toward lower shelf
            steps = max(1, (bars_count - 14) - peak_idx)
            frac = (i - peak_idx) / steps
            base_px = peak * 0.93 + (final_close * 1.03 - peak * 0.93) * frac
            o, c = base_px * 1.01, base_px * 0.992
            h, lo = max(o, c) * 1.01, min(o, c) * 0.99
        elif i < bars_count - 4:
            # Choppy sideways distribution below EMA50 (keeps 1H RSI in 38-48 band, not oversold!)
            wobble = 1.02 if i % 2 == 0 else 0.99
            base_px = final_close * 1.01 * wobble
            if i % 2 == 0:
                o, c = base_px * 0.985, base_px * 1.012
            else:
                o, c = base_px * 1.010, base_px * 0.990
            h, lo = max(o, c) * 1.01, min(o, c) * 0.99
        elif i == bars_count - 4:
            # Pullback base before dead-cat bounce
            o, c = final_close * 1.01, final_close * 1.00
            h, lo = o * 1.008, c * 0.992
        elif i == bars_count - 3:
            # Green bounce bar #1
            o, c = final_close * 1.00, final_close * 1.035
            h, lo = c * 1.012, o * 0.995
        elif i == bars_count - 2:
            # Green bounce bar #2 tagging 1H EMA20 resistance (high reaches ~1.12 * final_close)
            o, c = final_close * 1.035, final_close * 1.06
            h, lo = final_close * 1.14, o * 0.995
        else:
            # Final bar: clean red rejection back below EMA20 & 24h VWAP (or continuing green if ret4_positive)
            if ret4_positive:
                o, c = final_close * 0.985, final_close
                h, lo = c * 1.01, o * 0.995
            else:
                o, c = final_close * 1.055, final_close
                h, lo = final_close * 1.09, final_close * 0.992
        if i == max(10, bars_count - 60):
            lo = min(lo, low_base)
        candles.append(
            Candle(
                opened_at=opened,
                closed_at=closed,
                open=D(f"{o:.6f}"),
                high=D(f"{h:.6f}"),
                low=D(f"{lo:.6f}"),
                close=D(f"{c:.6f}"),
                volume=D("500000"),
                closed=True,
            )
        )
    return candles


# ---------------------------------------------------------------------------
# 1. Domain Unit Tests: Shadow Short Watchlist -> Confirmed Short (`v3` & `v2`)
# ---------------------------------------------------------------------------


def test_pbu_candidate_qualifies_and_builds_tick_normalized_wide_atr_bracket() -> None:
    candles = _blowoff_unwind_candles(T0, peak=1.60, low_base=1.00, final_close=1.12)
    q = _quote("BLURUSDT", "1.1200", now=T0, vol_24h="45000000")
    ev = evaluate_pbu_candidate(
        "BLURUSDT",
        candles,
        now=T0,
        quote=q,
        tick_size=D("0.0001"),
        market_breadth_24h_pct=D("40.0"),
        btc_ret_6h_pct=D("1.0"),
    )

    assert ev.qualified is True
    assert ev.stage is PbuFunnelStage.CONFIRMED_SHORT
    assert ev.track is PbuTrack.HTF_DOWNTREND_FAILED_RETEST
    assert ev.conviction_tier in ("tier_a", "tier_b")
    assert ev.rel_ret_6h_vs_btc is not None
    assert ev.bracket is not None
    assert ev.range_48h_pct is not None and ev.range_48h_pct >= D("20.0")
    assert ev.rsi_1h is not None and ev.rsi_1h >= D("30.0")
    assert ev.ema20_1h is not None and ev.ema50_1h is not None and ev.ema20_1h < ev.ema50_1h
    assert ev.bracket.target_price < ev.bracket.entry_price < ev.bracket.stop_price
    # Risk clamped between 4% and 15% (+ tick rounding tolerance)
    assert D("0.04") <= ev.bracket.risk_fraction <= D("0.151")


def _custom_series_candles(now: datetime, closes_oh: Sequence[tuple[float, float, float, float]]) -> list[Candle]:
    start = now - timedelta(hours=len(closes_oh))
    out: list[Candle] = []
    for i, (o, h, lo, c) in enumerate(closes_oh):
        opened = start + timedelta(hours=i)
        closed = opened + timedelta(hours=1) - timedelta(milliseconds=1)
        out.append(
            Candle(
                opened_at=opened,
                closed_at=closed,
                open=D(f"{o:.6f}"),
                high=D(f"{h:.6f}"),
                low=D(f"{lo:.6f}"),
                close=D(f"{c:.6f}"),
                volume=D("500000"),
                quote_volume=D(f"{c * 500000:.2f}"),
                closed=True,
            )
        )
    return out


def test_pbu_track1_fast_blowoff_failure_and_track2_failed_lh_12h_breakdown_and_staging() -> None:
    legacy_policy = PbuWatchPolicy(
        confirmation_mode="legacy_pbu_3track",
        require_macd_1h_falling=True,
    )
    # 1. Track 1 — Fast Blow-Off Failure: pumped 1.00 -> 1.80, peaked 4h ago, snapped -18% below EMA20 & Peak-AVWAP
    seq_t1: list[tuple[float, float, float, float]] = []
    for i in range(60):
        if i < 45:
            seq_t1.append((1.00, 1.02, 0.99, 1.01))
        elif i < 55:
            px = 1.01 + (i - 44) * 0.075
            seq_t1.append((px - 0.03, px + 0.02, px - 0.04, px))
        elif i == 55:
            # Peak 4h ago (idx 55 of 60 -> hours_since_peak = 4)
            seq_t1.append((1.72, 1.80, 1.70, 1.74))
        elif i == 56:
            seq_t1.append((1.74, 1.75, 1.62, 1.64))
        elif i == 57:
            seq_t1.append((1.64, 1.65, 1.54, 1.56))
        elif i == 58:
            seq_t1.append((1.56, 1.57, 1.48, 1.50))
        else:
            seq_t1.append((1.50, 1.51, 1.38, 1.40))  # -22.2% off 1.80 peak, < EMA20 & Peak-AVWAP
    c_t1 = _custom_series_candles(T0, seq_t1)
    ev1 = evaluate_pbu_candidate(
        "FASTUSDT",
        c_t1,
        now=T0,
        quote=_quote("FASTUSDT", "1.4000", chg_24h="38.0"),
        tick_size=D("0.0001"),
        policy=legacy_policy,
    )
    assert ev1.qualified is True
    assert ev1.track is PbuTrack.FAST_BLOWOFF_FAILURE
    assert ev1.stage is PbuFunnelStage.CONFIRMED_SHORT
    assert ev1.hours_since_peak == 4

    # Under default v3 Watchlist->Retest policy, FASTUSDT (still above EMA50) stays in EARLY_WATCH!
    ev1_v3 = evaluate_pbu_candidate(
        "FASTUSDT",
        c_t1,
        now=T0,
        quote=_quote("FASTUSDT", "1.4000", chg_24h="38.0"),
        tick_size=D("0.0001"),
    )
    assert ev1_v3.qualified is False
    assert ev1_v3.stage is PbuFunnelStage.EARLY_WATCH
    assert ev1_v3.reason == "early_watch_above_htf_trend"

    # 2. Track 2 — Failed Lower-High + 12h Swing-Low Breakdown (>=8h off peak, < 1H EMA50)
    seq_t2: list[tuple[float, float, float, float]] = []
    for i in range(64):
        if i < 36:
            seq_t2.append((1.00, 1.02, 0.99, 1.01))
        elif i < 46:
            px = 1.02 + (i - 35) * 0.06
            seq_t2.append((px - 0.02, px + 0.02, px - 0.03, px))
        elif i == 46:
            # Peak 17h ago (idx 46 of 64 -> hours_since_peak = 17)
            seq_t2.append((1.60, 1.70, 1.58, 1.62))
        elif i < 59:
            # Pullback & consolidation holding support at 1.24
            seq_t2.append((1.30, 1.36, 1.24, 1.28))
        elif i < 63:
            # Lower-high bounce peaking at 1.38 (-18.8% below 1.70 peak) then rolling
            seq_t2.append((1.34, 1.38, 1.26, 1.28))
        else:
            # Breaks below 12h swing low (1.24) and below 1H EMA50 (~1.23) -> 1.15 (-32.4% off peak)
            seq_t2.append((1.25, 1.26, 1.14, 1.15))
    c_t2 = _custom_series_candles(T0, seq_t2)
    ev2 = evaluate_pbu_candidate(
        "LHBRKUSDT",
        c_t2,
        now=T0,
        quote=_quote("LHBRKUSDT", "1.1500", chg_24h="-18.0"),
        tick_size=D("0.0001"),
        policy=legacy_policy,
    )
    assert ev2.qualified is True
    assert ev2.track is PbuTrack.FAILED_LH_12H_BREAKDOWN
    assert ev2.stage is PbuFunnelStage.CONFIRMED_SHORT
    assert ev2.hours_since_peak == 17

    # 3. Stage 1 — EXHAUSTION_STAGING (Watchlist only: >=4h off peak, -13% dd, < EMA20 & 24h VWAP, bouncing slightly so not confirmed)
    seq_stg: list[tuple[float, float, float, float]] = []
    for i in range(60):
        if i < 25:
            seq_stg.append((1.00, 1.02, 0.99, 1.01))
        elif i < 36:
            px = 1.02 + (i - 24) * 0.055
            seq_stg.append((px - 0.02, px + 0.02, px - 0.03, px))
        elif i < 50:
            # Elevated distribution plateau inside 24h window so 24h VWAP ~ 1.56
            seq_stg.append((1.58, 1.64, 1.54, 1.60))
        elif i == 50:
            seq_stg.append((1.62, 1.70, 1.60, 1.64))  # peak 9h ago
        elif i < 58:
            seq_stg.append((1.54, 1.56, 1.46, 1.49))
        elif i == 58:
            seq_stg.append((1.48, 1.49, 1.44, 1.45))
        else:
            # Mild green tick at 1.47 (-13.5% dd, < 24h VWAP & EMA20, still above 12h low 1.44 -> staging only!)
            seq_stg.append((1.45, 1.48, 1.44, 1.47))
    c_stg = _custom_series_candles(T0, seq_stg)
    ev_stg = evaluate_pbu_candidate(
        "STAGEUSDT",
        c_stg,
        now=T0,
        quote=_quote("STAGEUSDT", "1.4700", chg_24h="22.0"),
        tick_size=D("0.0001"),
        policy=legacy_policy,
    )
    assert ev_stg.qualified is False
    assert ev_stg.stage is PbuFunnelStage.EXHAUSTION_STAGING
    assert ev_stg.reason == "staging_below_vwap24_and_ema20"
    assert ev_stg.breakdown_rvol_12h is not None and ev_stg.volume_decay_ratio is not None
    assert ev_stg.rsi_1h is not None and ev_stg.rsi_drop_from_peak_48h is not None


def test_pbu_macd_1h_falling_gate_and_telemetry_persistence(tmp_path: Path) -> None:
    # Construct a sequence that matches PBU structurally on the final bar, EXCEPT 1H MACD histogram
    # is rebounding/rising (sharp dump earlier, flattening/slowing deceleration at the end).
    seq: list[tuple[float, float, float, float]] = []
    for i in range(60):
        if i < 30:
            seq.append((1.00, 1.02, 0.99, 1.01))
        elif i < 42:
            px = 1.02 + (i - 29) * 0.06
            seq.append((px - 0.02, px + 0.02, px - 0.03, px))
        elif i == 42:
            seq.append((1.72, 1.80, 1.70, 1.74))  # peak 17h ago
        elif i < 50:
            # Steep dump -> deeply negative MACD histogram
            px = 1.70 - (i - 42) * 0.075
            seq.append((px + 0.02, px + 0.03, px - 0.02, px))
        elif i < 55:
            # Flat pause -> MACD histogram rises toward zero
            seq.append((1.14, 1.16, 1.12, 1.14))
        else:
            # Gentle tiny drift downward (ret4 < 0, ret1 < 0) while MACD hist is still rising!
            px = 1.135 - (i - 54) * 0.002
            seq.append((px + 0.002, px + 0.004, px - 0.002, px))

    c_rising_macd = _custom_series_candles(T0, seq)
    q = _quote("MACDUSDT", f"{seq[-1][3]:.4f}", now=T0, vol_24h="45000000", chg_24h="-22.0")

    # With optional require_macd_1h_falling=True in legacy_pbu_3track -> held in EXHAUSTION_STAGING
    ev_blocked = evaluate_pbu_candidate(
        "MACDUSDT",
        c_rising_macd,
        now=T0,
        quote=q,
        tick_size=D("0.0001"),
        policy=PbuWatchPolicy(confirmation_mode="legacy_pbu_3track", require_macd_1h_falling=True),
    )
    assert ev_blocked.macd_1h_falling is False
    assert ev_blocked.qualified is False
    assert ev_blocked.stage is PbuFunnelStage.EXHAUSTION_STAGING
    assert ev_blocked.reason == "macd_1h_not_falling"

    # With require_macd_1h_falling=False -> same bar qualifies and populates all 5 telemetry fields
    ev_open = evaluate_pbu_candidate(
        "MACDUSDT",
        c_rising_macd,
        now=T0,
        quote=q,
        tick_size=D("0.0001"),
        policy=PbuWatchPolicy(confirmation_mode="legacy_pbu_3track", require_macd_1h_falling=False),
    )
    assert ev_open.qualified is True
    ep = create_pbu_episode(
        symbol="MACDUSDT",
        base_asset="MACD",
        evaluation=ev_open,
        now=T0,
        policy=PbuWatchPolicy(confirmation_mode="legacy_pbu_3track", require_macd_1h_falling=False),
    )
    store = PostBlowoffUnwindWatchStore(tmp_path / "telemetry.sqlite3")
    store.save_cycle({"cycle_id": "c-tel", "evaluated_at": T0.isoformat(), "status": "ok"}, [ep])
    reloaded = store.active_episodes()[0]
    assert reloaded.breakdown_rvol_12h == ep.breakdown_rvol_12h
    assert reloaded.volume_decay_ratio == ep.volume_decay_ratio
    assert reloaded.rsi_1h == ep.rsi_1h
    assert reloaded.rsi_drop_from_peak_48h == ep.rsi_drop_from_peak_48h
    assert reloaded.macd_hist_1h == ep.macd_hist_1h
    d_out = reloaded.as_dict()
    for key in ("breakdown_rvol_12h", "volume_decay_ratio", "rsi_1h", "rsi_drop_from_peak_48h", "macd_hist_1h"):
        assert d_out[key] is not None

    # Verify backward-compatible deserialization of a legacy v2 SQLite row lacking the 5 telemetry keys
    import contextlib
    import json
    import sqlite3

    with contextlib.closing(sqlite3.connect(tmp_path / "telemetry.sqlite3")) as conn:
        row = conn.execute(
            "SELECT payload FROM pbu_shadow_episodes WHERE episode_id = ?", (ep.episode_id,)
        ).fetchone()
        assert row is not None
        legacy_payload = json.loads(row[0])
        for key in ("breakdown_rvol_12h", "volume_decay_ratio", "rsi_1h", "rsi_drop_from_peak_48h", "macd_hist_1h"):
            legacy_payload.pop(key, None)
        legacy_payload.pop("breakdown_trigger", None)
        legacy_payload.pop("breakdown_observation", None)
        conn.execute(
            "UPDATE pbu_shadow_episodes SET payload = ? WHERE episode_id = ?",
            (json.dumps(legacy_payload), ep.episode_id),
        )
        conn.commit()
    legacy_reloaded = store.active_episodes()[0]
    assert legacy_reloaded.episode_id == ep.episode_id
    assert legacy_reloaded.breakdown_rvol_12h is None
    assert legacy_reloaded.volume_decay_ratio is None
    assert legacy_reloaded.rsi_1h is None
    assert legacy_reloaded.rsi_drop_from_peak_48h is None
    assert legacy_reloaded.macd_hist_1h is None
    assert legacy_reloaded.breakdown_trigger is None
    assert legacy_reloaded.breakdown_observation is None


def test_pbu_rejects_quiet_range_illiquid_and_non_rolling_setups() -> None:
    # Quiet 48h range (< 20% under v3)
    quiet = _blowoff_unwind_candles(T0, peak=1.10, low_base=1.00, final_close=1.03)
    ev_quiet = evaluate_pbu_candidate(
        "QUIETUSDT", quiet, now=T0, quote=_quote("QUIETUSDT", "1.03"), tick_size=D("0.0001")
    )
    assert not ev_quiet.qualified
    assert ev_quiet.reason == "range_48h_below_min_volatility"

    # Illiquid (< $20M 24h volume)
    vol_bars = _blowoff_unwind_candles(T0, peak=1.60, low_base=1.00, final_close=1.12)
    ev_thin = evaluate_pbu_candidate(
        "THINUSDT",
        vol_bars,
        now=T0,
        quote=_quote("THINUSDT", "1.12", vol_24h="8000000"),
        tick_size=D("0.0001"),
    )
    assert not ev_thin.qualified
    assert ev_thin.reason == "quote_unavailable_or_illiquid"

    # Unknown market breadth fails closed to EXHAUSTION_STAGING (never silently bypasses guard)
    ev_unk_breadth = evaluate_pbu_candidate(
        "BLURUSDT",
        vol_bars,
        now=T0,
        quote=_quote("BLURUSDT", "1.12"),
        tick_size=D("0.0001"),
        market_breadth_24h_pct=None,
    )
    assert not ev_unk_breadth.qualified
    assert ev_unk_breadth.stage is PbuFunnelStage.EXHAUSTION_STAGING
    assert ev_unk_breadth.reason == "market_breadth_unavailable"

    # Non-rejecting green close stays in EXHAUSTION_STAGING awaiting ordered EMA20 retest
    bouncing = _blowoff_unwind_candles(T0, peak=1.60, low_base=1.00, final_close=1.12, ret4_positive=True)
    ev_bounce = evaluate_pbu_candidate(
        "BOUNCEUSDT",
        bouncing,
        now=T0,
        quote=_quote("BOUNCEUSDT", "1.12"),
        tick_size=D("0.0001"),
        market_breadth_24h_pct=D("40.0"),
    )
    assert not ev_bounce.qualified
    assert ev_bounce.stage is PbuFunnelStage.EXHAUSTION_STAGING
    assert ev_bounce.reason == "awaiting_ordered_ema20_retest"

    # Unordered retest probe: prior green bar stays below 0.99*EMA20 while final red bar wicks above EMA20 -> rejected!
    unordered_bars = list(vol_bars)
    # Lower the highs of the two prior green bounce bars (t-2, t-1) well below EMA20,
    # while pushing the final red bar's wick high above EMA20.
    from dataclasses import replace as dc_rep

    unordered_bars[-3] = dc_rep(
        unordered_bars[-3],
        open=D("1.0800"),
        high=D("1.1100"),
        low=D("1.0750"),
        close=D("1.1050"),
    )
    unordered_bars[-2] = dc_rep(
        unordered_bars[-2],
        open=D("1.1050"),
        high=D("1.1250"),
        low=D("1.1000"),
        close=D("1.1220"),
    )
    unordered_bars[-1] = dc_rep(
        unordered_bars[-1],
        open=D("1.1220"),
        high=D("1.3000"),
        low=D("1.1050"),
        close=D("1.1100"),
    )
    ev_unordered = evaluate_pbu_candidate(
        "UNORDUSDT",
        unordered_bars,
        now=T0,
        quote=_quote("UNORDUSDT", "1.1100"),
        tick_size=D("0.0001"),
        market_breadth_24h_pct=D("40.0"),
    )
    assert not ev_unordered.qualified
    assert ev_unordered.stage is PbuFunnelStage.EXHAUSTION_STAGING
    assert ev_unordered.reason == "awaiting_ordered_ema20_retest"

    # Broad market squeeze rally (> 65% 24h breadth) holds candidate in EXHAUSTION_STAGING
    ev_breadth = evaluate_pbu_candidate(
        "BLURUSDT",
        vol_bars,
        now=T0,
        quote=_quote("BLURUSDT", "1.12"),
        tick_size=D("0.0001"),
        market_breadth_24h_pct=D("72.5"),
    )
    assert not ev_breadth.qualified
    assert ev_breadth.stage is PbuFunnelStage.EXHAUSTION_STAGING
    assert ev_breadth.reason == "broad_market_rally_guard"

    # Deeply oversold flush (RSI < 30) stays in EXHAUSTION_STAGING (anti-flush-chasing!)
    flush_seq: list[tuple[float, float, float, float]] = []
    for i in range(56):
        if i < 10:
            flush_seq.append((1.20, 1.24, 1.18, 1.22))
        elif i < 30:
            flush_seq.append((1.60, 1.62, 1.58, 1.60))
        else:
            px = 1.60 - (i - 29) * 0.024
            flush_seq.append((px + 0.015, px + 0.018, px - 0.005, px))
    c_flush = _custom_series_candles(T0, flush_seq)
    ev_oversold = evaluate_pbu_candidate(
        "FLUSHUSDT",
        c_flush,
        now=T0,
        quote=_quote("FLUSHUSDT", f"{flush_seq[-1][3]:.4f}"),
        tick_size=D("0.0001"),
    )
    assert not ev_oversold.qualified
    assert ev_oversold.stage is PbuFunnelStage.EXHAUSTION_STAGING
    assert ev_oversold.reason == "oversold_awaiting_bounce"

    # Legacy 3-track overextended capitulation guard (dd < -50%) still enforced
    crashed = _blowoff_unwind_candles(T0, peak=2.40, low_base=1.00, final_close=1.05)
    ev_cap = evaluate_pbu_candidate(
        "CAPUSDT",
        crashed,
        now=T0,
        quote=_quote("CAPUSDT", "1.05"),
        tick_size=D("0.0001"),
        policy=PbuWatchPolicy(confirmation_mode="legacy_pbu_3track"),
    )
    assert not ev_cap.qualified
    assert ev_cap.reason == "overextended_capitulation_floor"


def test_pbu_breakdown_is_frozen_and_only_a_covered_post_enrollment_close_confirms(tmp_path: Path) -> None:
    candles = _blowoff_unwind_candles(T0)
    tick = D("0.0001")
    evaluation = evaluate_pbu_candidate(
        "OUSDT", list(reversed(candles)), now=T0, quote=_quote("OUSDT", "1.1200"),
        tick_size=tick, market_breadth_24h_pct=D("40"),
    )
    trigger = evaluation.breakdown_trigger
    assert evaluation.qualified and trigger is not None
    assert 2 <= len(trigger.source_bars) <= 4
    assert trigger.source_bars[0].close > trigger.source_bars[0].open
    assert trigger.source_bars[-1].close < trigger.source_bars[-1].open
    assert trigger.source_bars[-1].closed_at == candles[-1].closed_at
    shelf = min(bar.low for bar in trigger.source_bars)
    assert trigger.price % tick == 0
    assert trigger.price < shelf <= trigger.price + tick
    froze_at = T0 + timedelta(seconds=8)
    episode = create_pbu_episode(
        symbol="OUSDT", base_asset="O", evaluation=evaluation, now=T0,
        evidence_observed_at=froze_at,
    )
    assert episode.breakdown_trigger == replace(trigger, frozen_at=froze_at)
    assert episode.target_price < trigger.price < episode.stop_price

    def hourly(index: int, close: Decimal) -> Candle:
        opened = T0 + timedelta(hours=index)
        return Candle(
            opened_at=opened, closed_at=opened + timedelta(hours=1) - timedelta(milliseconds=1),
            open=trigger.price + tick * 2, high=trigger.price + tick * 3,
            low=trigger.price - tick, close=close, volume=D("1000"), closed=True,
        )

    wick, cross = hourly(0, trigger.price + tick), hourly(1, trigger.price)
    now = T0 + timedelta(hours=2)
    for bars, checked_at in (
        ([wick], now),  # wick only
        ([wick, cross], now - timedelta(minutes=1)),  # even if provider labels future close as closed
        ([cross], now),  # incomplete history
        ([wick, replace(cross, high=episode.stop_price)], now),  # terminal wick in confirmation bar
        ([wick, replace(cross, low=episode.target_price)], now),  # target already reached
    ):
        result = advance_pbu_episode(episode, now=checked_at, quote=None, closed_1h_bars=bars)
        assert result.breakdown_observation is None

    observed = advance_pbu_episode(
        episode, now=now, quote=None, closed_1h_bars=[wick, cross],
        evidence_observed_at=now + timedelta(seconds=4),
    )
    assert observed.breakdown_trigger == episode.breakdown_trigger
    assert observed.breakdown_observation is not None
    assert observed.breakdown_observation.bar_closed_at == cross.closed_at
    assert observed.breakdown_observation.close_price == trigger.price
    assert observed.breakdown_observation.observed_at == now + timedelta(seconds=4)
    store = PostBlowoffUnwindWatchStore(tmp_path / "trigger.sqlite3")
    store.save_cycle({"cycle_id": "c", "evaluated_at": now.isoformat(), "status": "ok"}, [observed])
    loaded = PostBlowoffUnwindWatchStore(store.path).get_episode(episode.episode_id)
    assert loaded == observed
    assert loaded is not None
    later = advance_pbu_episode(
        loaded, now=now + timedelta(hours=1), quote=None,
        closed_1h_bars=[wick, cross, hourly(2, trigger.price - tick)],
    )
    assert later.breakdown_trigger == loaded.breakdown_trigger
    assert later.breakdown_observation == loaded.breakdown_observation

    capture = PostBlowoffUnwindWatchService(
        store, Settings(post_blowoff_unwind_watch_enabled=True, pbu_handoff_capture_enabled=True),
    )
    assert capture._watchlist_status(loaded, now) == "evidence_unavailable"
    assert capture._watchlist_status(loaded, now + timedelta(seconds=5)) == "eligible_for_shadow_recheck"
    assert capture._watchlist_status(replace(loaded, coverage_complete=False), now + timedelta(seconds=5)) == (
        "evidence_unavailable"
    )
    no_capture = PostBlowoffUnwindWatchService(store, Settings(pbu_handoff_capture_enabled=False))
    assert no_capture._watchlist_status(loaded, now + timedelta(seconds=5)) == "breakdown_observed"
    after_handoff = now + timedelta(minutes=91)
    assert capture._watchlist_status(replace(loaded, updated_at=after_handoff), after_handoff) == (
        "handoff_window_ended"
    )


def test_pbu_partial_enrollment_hour_cannot_confirm_or_turn_an_already_broken_level_into_a_new_cross() -> None:
    enrolled = T0 + timedelta(minutes=10)
    evaluation = evaluate_pbu_candidate(
        "OUSDT", _blowoff_unwind_candles(T0), now=enrolled,
        quote=_quote("OUSDT", "1.1200", now=enrolled), tick_size=D("0.0001"),
        market_breadth_24h_pct=D("40"),
    )
    episode = create_pbu_episode(symbol="OUSDT", base_asset="O", evaluation=evaluation, now=enrolled)
    trigger = episode.breakdown_trigger
    assert trigger is not None
    bars = [
        Candle(
            opened_at=T0 + timedelta(hours=i),
            closed_at=T0 + timedelta(hours=i + 1) - timedelta(milliseconds=1),
            open=trigger.price, high=trigger.price + D("0.0002"), low=trigger.price - D("0.0002"),
            close=trigger.price + offset, volume=D("1000"), closed=True,
        )
        for i, offset in enumerate((D("-0.0001"), D("-0.0001"), D("0.0001"), D("-0.0001")))
    ]
    below = advance_pbu_episode(episode, now=T0 + timedelta(hours=2), quote=None, closed_1h_bars=bars)
    assert below.breakdown_observation is None
    recross = advance_pbu_episode(below, now=T0 + timedelta(hours=4), quote=None, closed_1h_bars=bars)
    assert recross.breakdown_observation is not None
    assert recross.breakdown_observation.bar_closed_at == bars[-1].closed_at


def test_pbu_advance_conservative_same_bar_stop_target_and_24h_expiry() -> None:
    candles = _blowoff_unwind_candles(T0, peak=1.60, low_base=1.00, final_close=1.12)
    ev = evaluate_pbu_candidate(
        "OUSDT",
        candles,
        now=T0,
        quote=_quote("OUSDT", "1.1200"),
        tick_size=D("0.0001"),
        market_breadth_24h_pct=D("40.0"),
    )
    ep = create_pbu_episode(symbol="OUSDT", base_asset="O", evaluation=ev, now=T0)
    assert ep.state is PbuWatchState.WATCHING
    assert ep.expires_at == T0 + timedelta(hours=24)

    # 1. Conservative same-bar rule: if a bar touches BOTH stop and target, STOP wins.
    both_bar = Candle(
        opened_at=T0,
        closed_at=T0 + timedelta(hours=1) - timedelta(milliseconds=1),
        open=ep.entry_price,
        high=ep.stop_price + D("0.01"),
        low=ep.target_price - D("0.01"),
        close=ep.target_price,
        volume=D("1000"),
        closed=True,
    )
    stopped = advance_pbu_episode(ep, now=T0 + timedelta(hours=1), quote=None, closed_1h_bars=[both_bar])
    assert stopped.state is PbuWatchState.STOP_BREACHED
    assert stopped.resolution_reason == "stop_and_target_same_bar_conservative_stop"
    assert stopped.realized_r is not None and stopped.realized_r < D("-1.0")

    # 2. Clean TARGET_REACHED bar (valid 1H bar starting at enrollment)
    win_bar = Candle(
        opened_at=T0,
        closed_at=T0 + timedelta(hours=1) - timedelta(milliseconds=1),
        open=ep.entry_price,
        high=ep.entry_price,
        low=ep.target_price - D("0.005"),
        close=ep.target_price,
        volume=D("1000"),
        closed=True,
    )
    won = advance_pbu_episode(ep, now=T0 + timedelta(hours=1), quote=None, closed_1h_bars=[win_bar])
    assert won.state is PbuWatchState.TARGET_REACHED
    assert won.realized_r is not None and won.realized_r > D("1.8")

    # 3. 24h time exit (EXPIRED_24H) with complete contiguous 24h coverage
    t24 = T0 + timedelta(hours=24)
    full_24h_bars = [
        Candle(
            opened_at=T0 + timedelta(hours=h),
            closed_at=T0 + timedelta(hours=h + 1) - timedelta(milliseconds=1),
            open=ep.entry_price * D("0.98"),
            high=ep.entry_price * D("0.99"),
            low=ep.entry_price * D("0.94"),
            close=ep.entry_price * (D("0.95") if h == 23 else D("0.97")),
            volume=D("1000"),
            closed=True,
        )
        for h in range(24)
    ]
    expired = advance_pbu_episode(ep, now=t24, quote=None, closed_1h_bars=full_24h_bars)
    assert expired.state is PbuWatchState.EXPIRED_24H
    assert expired.resolution_reason == "horizon_24h_time_exit"
    assert expired.coverage_complete is True

    # 4. Audit regression: expiry with zero follow-up evidence fails closed to INVALIDATED (not a fee-only loss)
    no_data_exp = advance_pbu_episode(ep, now=t24, quote=None, closed_1h_bars=[])
    assert no_data_exp.state is PbuWatchState.INVALIDATED
    assert no_data_exp.realized_r is None
    assert no_data_exp.resolved_return_pct is None
    assert no_data_exp.coverage_complete is False

    # 5. Audit regression: missing earlier hours cannot be skipped to score a later barrier or expiry
    late_only_bar = Candle(
        opened_at=T0 + timedelta(hours=5),
        closed_at=T0 + timedelta(hours=6) - timedelta(milliseconds=1),
        open=ep.entry_price,
        high=ep.entry_price,
        low=ep.target_price - D("0.01"),
        close=ep.target_price,
        volume=D("1000"),
        closed=True,
    )
    gapped = advance_pbu_episode(ep, now=T0 + timedelta(hours=6), quote=None, closed_1h_bars=[late_only_bar])
    assert gapped.state is PbuWatchState.WATCHING
    assert gapped.coverage_complete is False
    assert gapped.coverage_gap_reason == "missing_initial_1h_bars"
    gapped_exp = advance_pbu_episode(gapped, now=t24, quote=None, closed_1h_bars=full_24h_bars[-2:])
    assert gapped_exp.state is PbuWatchState.INVALIDATED
    assert gapped_exp.realized_r is None

    # 6. Audit regression: off-hour enrollment flags intrahour barrier ambiguity on the spanning bar
    t_off = T0 + timedelta(minutes=10)
    ep_off = create_pbu_episode(symbol="OUSDT", base_asset="O", evaluation=ev, now=t_off)
    crossing_bar = Candle(
        opened_at=T0,
        closed_at=T0 + timedelta(hours=1) - timedelta(milliseconds=1),
        open=ep_off.entry_price,
        high=ep_off.stop_price,
        low=ep_off.entry_price,
        close=ep_off.entry_price,
        volume=D("1000"),
        closed=True,
    )
    ambig = advance_pbu_episode(
        ep_off, now=t_off + timedelta(hours=1), quote=None, closed_1h_bars=[crossing_bar]
    )
    assert ambig.state is PbuWatchState.WATCHING
    assert ambig.coverage_complete is False
    assert ambig.coverage_gap_reason == "entry_hour_barrier_ambiguous"

    # 7. Audit v3 probe regression: missing final closed hour MUST block quote target AND fail-close 23/24 expiry
    # 7a. Missing hour 1 (13:00-14:00) at T0+2h10m -> quote at target MUST NOT score TARGET_REACHED!
    t2_10 = T0 + timedelta(hours=2, minutes=10)
    target_quote = _quote("OUSDT", f"{ep.target_price:.4f}", now=t2_10)
    missing_prev_hr = advance_pbu_episode(
        ep,
        now=t2_10,
        quote=target_quote,
        closed_1h_bars=[full_24h_bars[0]],  # hour 1 is missing!
    )
    assert missing_prev_hr.state is PbuWatchState.WATCHING
    assert missing_prev_hr.realized_r is None

    # 7b. Only 23 of 24 bars at expiry (hour 23 missing) -> MUST fail closed to INVALIDATED (not EXPIRED_24H)!
    missing_final_exp = advance_pbu_episode(
        ep,
        now=t24,
        quote=None,
        closed_1h_bars=full_24h_bars[:23],
    )
    assert missing_final_exp.state is PbuWatchState.INVALIDATED
    assert missing_final_exp.realized_r is None
    assert missing_final_exp.coverage_complete is False

    # 8. Audit regression: summarize_pbu_episodes positive_rate_pct uses net realized_r > 0 (not gross)
    from dataclasses import replace as dc_replace

    from algotrader.domain.post_blowoff_unwind_watch import summarize_pbu_episodes

    gross_pos_net_loss = dc_replace(
        expired,
        resolved_return_pct=D("0.10"),
        realized_r=D("-0.010"),
    )
    summary = summarize_pbu_episodes([gross_pos_net_loss])
    assert summary["positive_resolved"] == 0
    assert summary["positive_rate_pct"] == 0.0
    assert "by_tier" in summary

    # 9. Causal +0.75R breakeven shadow telemetry arms on MFE>=0.75R and records ~0R on reversal without mutating realized_r
    be_bars = [
        Candle(
            opened_at=T0,
            closed_at=T0 + timedelta(hours=1) - timedelta(milliseconds=1),
            open=ep.entry_price,
            high=ep.entry_price,
            low=ep.entry_price * (D("1") - ep.risk_fraction * D("0.85")),
            close=ep.entry_price * (D("1") - ep.risk_fraction * D("0.50")),
            volume=D("1000"),
            closed=True,
        ),
        Candle(
            opened_at=T0 + timedelta(hours=1),
            closed_at=T0 + timedelta(hours=2) - timedelta(milliseconds=1),
            open=ep.entry_price * (D("1") - ep.risk_fraction * D("0.50")),
            high=ep.stop_price + D("0.01"),
            low=ep.entry_price * D("0.98"),
            close=ep.stop_price,
            volume=D("1000"),
            closed=True,
        ),
    ]
    be_stopped = advance_pbu_episode(ep, now=T0 + timedelta(hours=2), quote=None, closed_1h_bars=be_bars)
    assert be_stopped.state is PbuWatchState.STOP_BREACHED
    assert be_stopped.realized_r is not None and be_stopped.realized_r < D("-1.0")
    assert be_stopped.be_stop_armed is True
    assert be_stopped.be_simulated_r == D("0.000")
    assert expired.resolved_return_pct == D("5.00")


def test_pbu_stage0_selection_balances_pinned_handoffs_losers_and_gainers() -> None:
    policy = PbuWatchPolicy(
        max_candidates_per_cycle=4, stage0_loser_slots=1, stage0_gainer_slots=1
    )
    insts = [
        _inst("BTCUSDT", "BTC"),
        _inst("THINUSDT", "THIN"),
        _inst("PINNEDUSDT", "PINNED"),
        _inst("HANDOFFUSDT", "HANDOFF"),
        _inst("DUMP1USDT", "DUMP1"),
        _inst("PUMP1USDT", "PUMP1"),
        _inst("FLATUSDT", "FLAT"),
    ]
    quotes = {
        "BTCUSDT": _quote("BTCUSDT", "90000", vol_24h="5000000000", chg_24h="-5"),
        "THINUSDT": _quote("THINUSDT", "1.0", vol_24h="5000000", chg_24h="-30"),
        "PINNEDUSDT": _quote("PINNEDUSDT", "1.0", vol_24h="25000000", chg_24h="+2"),
        "HANDOFFUSDT": _quote("HANDOFFUSDT", "1.0", vol_24h="30000000", chg_24h="+5"),
        "DUMP1USDT": _quote("DUMP1USDT", "1.0", vol_24h="40000000", chg_24h="-25"),
        "PUMP1USDT": _quote("PUMP1USDT", "1.0", vol_24h="50000000", chg_24h="+35"),
        "FLATUSDT": _quote("FLATUSDT", "1.0", vol_24h="60000000", chg_24h="-2"),
    }
    selected = select_pbu_stage0_instruments(
        insts,
        quotes,
        policy,
        now=T0,
        pinned_symbols=("PINNEDUSDT",),
        handoff_symbols=("HANDOFFUSDT",),
    )
    assert [i.id.symbol for i in selected] == ["PINNEDUSDT", "HANDOFFUSDT", "PUMP1USDT", "DUMP1USDT"]


@pytest.mark.asyncio
async def test_pbu_service_reads_top_gainer_handoff_and_reports_by_track_summary(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "shared_state.sqlite3"
    tg_store = TopGainerShortWatchStore(db_path)
    tg_ep = TopGainerWatchEpisode(
        episode_id="tg-ep-1",
        symbol="HANDOFFUSDT",
        base_asset="HANDOFF",
        state=TopGainerWatchState.WATCHING,
        enrolled_at=T0 - timedelta(hours=10),
        updated_at=T0 - timedelta(hours=1),
        anchor_price=D("1.10"),
        anchor_24h_pct=D("28.0"),
        peak_price=D("1.60"),
        peak_24h_pct=D("45.0"),
        latest_price=D("1.15"),
        latest_24h_pct=D("4.0"),
    )
    tg_store.save_cycle(
        {"cycle_id": "tg-c1", "evaluated_at": T0.isoformat(), "status": "ok"}, [tg_ep]
    )

    pbu_store = PostBlowoffUnwindWatchStore(db_path)
    settings = Settings(state_db_path=db_path, post_blowoff_unwind_watch_enabled=True)
    svc = PostBlowoffUnwindWatchService(
        pbu_store,
        settings,
        policy=PbuWatchPolicy(max_candidates_per_cycle=2, stage0_loser_slots=1, stage0_gainer_slots=1),
        top_gainer_store=tg_store,
    )
    c_unwind = _blowoff_unwind_candles(T0, peak=1.60, low_base=1.00, final_close=1.12)
    market = _FakePbuMarket(
        [_inst("HANDOFFUSDT"), _inst("OTHER1USDT"), _inst("OTHER2USDT")],
        [
            _quote("HANDOFFUSDT", "1.1200", now=T0, vol_24h="30000000", chg_24h="-1.0"),
            _quote("OTHER1USDT", "1.0400", now=T0, vol_24h="80000000", chg_24h="-18.0"),
            _quote("OTHER2USDT", "1.0400", now=T0, vol_24h="80000000", chg_24h="+25.0"),
        ],
        {"HANDOFFUSDT": c_unwind, "OTHER1USDT": c_unwind[:30], "OTHER2USDT": c_unwind[:30]},
    )
    cyc = await svc.run_cycle(market, evaluated_at=T0)
    assert cyc["handoff_symbols_count"] == 1
    assert cyc["enrolled_count"] == 1
    snap = svc.snapshot()
    assert snap["active"][0]["symbol"] == "HANDOFFUSDT"
    assert "by_track" in snap["summary"]
    assert set(snap["summary"]["by_track"].keys()) == {t.value for t in PbuTrack}
    assert "funnel" in snap and set(snap["funnel"].keys()) == {
        "early_watch",
        "exhaustion_staging",
        "confirmed_active",
        "resolved",
    }


# ---------------------------------------------------------------------------
# 2. Lifecycle Hygiene Tests: Thesis Preservation & Transient Unknown Grace
# ---------------------------------------------------------------------------


def _five_pass_checklist() -> list[dict[str, Any]]:
    return [
        {"title": t, "passed": True, "status": "passed", "detail": "ok"}
        for t in (
            "Trend Baseline",
            "Anti-Chasing Validated",
            "Value Acceptance",
            "Volatility Compression",
            "Smart Money Absorption",
        )
    ]


def test_preserve_in_profit_same_direction_thesis_protects_working_short_and_isolates_longs() -> None:
    retained_short = {
        "symbol": "TAUSDT",
        "direction": "short",
        "setup_label": "UTAD_DIVERGENCE_SHORT",
        "radar_signal": {"episode_id": "ep-ta-utad-1", "price": "0.11939"},
        "discovery_price": "0.11939",
        "current_price": "0.11326",  # +5.13% short profit
        "suggested_stop": "0.12919",
        "target_1": "0.10268",
        "gates_passed": 5,
        "gates_total": 5,
        "failed_gates": [],
        "checklist": _five_pass_checklist(),
    }
    fresh_short = {
        "symbol": "TAUSDT",
        "direction": "short",
        "setup_label": "VCP_DISTRIBUTION_SHORT",
        "current_price": "0.11310",
    }
    assert should_preserve_in_profit_same_direction_thesis(retained_short, fresh_short) is True

    # Missing radar_signal provenance (legacy cache) must NOT block replacement
    no_provenance = {k: v for k, v in retained_short.items() if k != "radar_signal"}
    assert should_preserve_in_profit_same_direction_thesis(no_provenance, fresh_short) is False

    # Long/buy isolation: default allowed_directions=('short',) leaves long replacements untouched
    retained_long = {
        **retained_short,
        "direction": "long",
        "setup_label": "COIL_SPRING_LONG",
        "radar_signal": {"episode_id": "ep-long-1", "price": "1.00"},
        "current_price": "1.05",
        "suggested_stop": "0.95",
        "target_1": "1.15",
    }
    fresh_long = {
        "symbol": "TAUSDT",
        "direction": "long",
        "setup_label": "VCP_COMPRESSION_LONG",
        "current_price": "1.05",
    }
    assert should_preserve_in_profit_same_direction_thesis(retained_long, fresh_long) is False

    # Opposite direction must NOT be preserved
    assert should_preserve_in_profit_same_direction_thesis(retained_short, fresh_long) is False

    # Underwater / < +2% must NOT be preserved
    flat_short = {**retained_short, "current_price": "0.11850"}
    fresh_flat = {**fresh_short, "current_price": "0.11850"}
    assert should_preserve_in_profit_same_direction_thesis(flat_short, fresh_flat) is False

    # Degraded (< 5/5 gates) must NOT be preserved
    degraded = {**retained_short, "gates_passed": 4, "failed_gates": ["Smart Money Absorption"]}
    assert should_preserve_in_profit_same_direction_thesis(degraded, fresh_short) is False


def test_transient_unknown_telemetry_grace_preserves_5_of_5_radar_and_recovers(tmp_path: Path) -> None:
    ep = AutoWatchEpisode(
        episode_id="ep-kgen-1",
        symbol="KGENUSDT",
        direction="short",
        setup_label="DISTRIBUTION_SHORT",
        execution_mode="RETEST_ACCUMULATION",
        score=D("80"),
        tick_size=D("0.0001"),
        published_at=T0,
        expires_at=T0 + timedelta(hours=48),
        signal_price=D("0.08748"),
        entry_price=D("0.08748"),
        trigger_price=D("0.07962"),
        stop_price=D("0.09166"),
        target_1=D("0.07961"),
        target_2=None,
        target_3=None,
        poc_price=D("0.08600"),
        vah_price=D("0.09000"),
        val_price=D("0.08000"),
        status=AutoWatchStatus.ON_RADAR,
        radar_presence=RadarPresence.ON_RADAR,
        checklist=tuple(_five_pass_checklist()),
        last_price=D("0.08500"),
        last_observed_price=D("0.08500"),
    )
    unk_cl = [
        {"title": t, "passed": False, "status": "unknown", "detail": "Unavailable"}
        for t in (
            "Trend Baseline",
            "Anti-Chasing Validated",
            "Value Acceptance",
            "Volatility Compression",
            "Smart Money Absorption",
        )
    ]
    unk_event = {
        "symbol": "KGENUSDT",
        "state": "EVICTED",
        "reason": "radar_data_unavailable",
        "candidate": {"symbol": "KGENUSDT", "current_price": "0.08500", "checklist": unk_cl},
    }

    # Default grace=0 keeps strict HARD_INVALIDATED backward compatibility
    st0, reason0, _, _ = classify_radar_eviction(ep, event=unk_event, now=T0 + timedelta(hours=1))
    assert st0 is AutoWatchStatus.HARD_INVALIDATED
    assert reason0 == "radar_data_unavailable"

    # With grace=2, private WATCHLIST absorbs up to 2 transient unknown cycles, then invalidates on cycle 3
    svc = AutoWatchlistService(tmp_path / "watch.sqlite3", unknown_telemetry_grace_cycles=2)
    ep1 = svc._apply_eviction_to_episode(ep, eviction_event=unk_event, ref_now=T0 + timedelta(hours=1))
    assert ep1.status is AutoWatchStatus.WATCHLIST
    assert ep1.radar_presence is RadarPresence.EVICTED_FROM_RADAR  # strictly off public ON_RADAR
    assert ep1.eviction_reason == "transient_unknown_telemetry_grace"
    assert ep1.unknown_telemetry_streak == 1

    # Long G2 coil in transient unknown-telemetry grace must classify as MONITORING_ONLY
    # (never ARMED_G2_CONFIRMATION while all 5 gates are unverified/unknown).
    night_ep = AutoWatchEpisode(
        episode_id="ep-night-grace",
        symbol="NIGHTUSDT",
        direction="long",
        setup_label="COIL_SPRING_LONG",
        execution_mode="RETEST_ACCUMULATION",
        score=D("95.0"),
        tick_size=D("0.00001"),
        published_at=T0,
        expires_at=T0 + timedelta(hours=48),
        signal_price=D("0.03942"),
        entry_price=D("0.03870"),
        trigger_price=D("0.03954"),
        stop_price=D("0.03613"),
        target_1=D("0.04193"),
        target_2=D("0.04503"),
        target_3=None,
        poc_price=D("0.03878"),
        vah_price=D("0.04050"),
        val_price=D("0.03720"),
        status=AutoWatchStatus.WATCHLIST,
        radar_presence=RadarPresence.EVICTED_FROM_RADAR,
        radar_status_label="DATA GRACE WATCH",
        eviction_reason="transient_unknown_telemetry_grace",
        soft_gate_summary="Telemetry unavailable (1/1); monitoring privately",
        checklist=tuple(unk_cl),
        last_price=D("0.03864"),
        last_observed_price=D("0.03864"),
        was_promoted_to_watchlist=True,
        unknown_telemetry_streak=1,
    )
    wr_grace = night_ep.watchlist_readiness(now=T0 + timedelta(hours=12))
    assert wr_grace["watch_stage"] == "MONITORING_ONLY"
    assert wr_grace["readiness_blocker"] == "telemetry_unavailable_grace"

    night_restored = replace(
        night_ep,
        radar_status_label="PRE-IGNITION COIL",
        eviction_reason="awaiting_kinetic_ignition",
        soft_gate_summary="retest_wait_routed_to_watchlist(va6=0.90)",
        checklist=tuple(_five_pass_checklist()),
        unknown_telemetry_streak=0,
    )
    assert night_restored.watchlist_readiness(now=T0 + timedelta(hours=13))["watch_stage"] == "ARMED_G2_CONFIRMATION"

    # Persist through SQLite and confirm streak survives reload
    with svc._lock, svc._get_connection() as conn:
        svc._upsert_episode_locked(conn, ep1)
        row = conn.execute(
            "SELECT * FROM radar_auto_watchlist WHERE episode_id = ?", (ep1.episode_id,)
        ).fetchone()
    reloaded = svc._row_to_episode(row)
    assert reloaded.unknown_telemetry_streak == 1

    ep2 = svc._apply_eviction_to_episode(
        reloaded, eviction_event=unk_event, ref_now=T0 + timedelta(hours=2)
    )
    assert ep2.status is AutoWatchStatus.WATCHLIST
    assert ep2.unknown_telemetry_streak == 2

    ep3 = svc._apply_eviction_to_episode(
        ep2, eviction_event=unk_event, ref_now=T0 + timedelta(hours=3)
    )
    assert ep3.status is AutoWatchStatus.HARD_INVALIDATED
    assert ep3.eviction_reason == "unknown_telemetry_at_eviction"

    # Recovery with a fresh live quote resets unknown_telemetry_streak to 0
    recovered = evaluate_auto_watch_episode(
        ep2,
        candles=(),
        live_price=D("0.08400"),
        live_observed_at=T0 + timedelta(hours=2, minutes=15),
        now=T0 + timedelta(hours=2, minutes=16),
    )
    assert recovered.status is AutoWatchStatus.WATCHLIST
    assert recovered.unknown_telemetry_streak == 0

    # Explicit structural failure alongside unknown item NEVER gets grace
    mixed_cl = [
        {"title": "Trend Baseline", "passed": False, "status": "failed", "detail": "Reclaimed EMA50"},
        *unk_cl[1:],
    ]
    mixed_event = {
        **unk_event,
        "reason": "radar_gates_degraded",
        "candidate": {"symbol": "KGENUSDT", "current_price": "0.08500", "checklist": mixed_cl},
    }
    st_mix, _, _, _ = classify_radar_eviction(
        ep, event=mixed_event, now=T0 + timedelta(hours=1), unknown_telemetry_grace_cycles=2
    )
    assert st_mix is AutoWatchStatus.HARD_INVALIDATED

    # Audit regression: sync_from_scan must NOT double-apply the same episode eviction in one scan.
    ep_matched_event = {
        "symbol": "KGENUSDT",
        "state": "DATA_UNAVAILABLE",
        "reason": "radar_gates_unverified",
        "retained": False,
        "candidate": {
            "symbol": "KGENUSDT",
            "radar_signal": {"episode_id": ep.episode_id},
            "current_price": "0.08500",
            "checklist": unk_cl,
        },
    }
    for grace_limit in (1, 2):
        svc_scan = AutoWatchlistService(
            tmp_path / f"scan-grace-{grace_limit}.sqlite3",
            unknown_telemetry_grace_cycles=grace_limit,
        )
        with svc_scan._lock, svc_scan._get_connection() as conn:
            svc_scan._upsert_episode_locked(conn, ep)
        svc_scan.sync_from_scan(
            published_opportunities=[],
            radar_events=[ep_matched_event],
            now=T0 + timedelta(hours=1),
        )
        with svc_scan._get_connection() as conn:
            row_after_1 = conn.execute(
                "SELECT * FROM radar_auto_watchlist WHERE episode_id = ?", (ep.episode_id,)
            ).fetchone()
        saved_1 = svc_scan._row_to_episode(row_after_1)
        assert saved_1.status is AutoWatchStatus.WATCHLIST
        assert saved_1.unknown_telemetry_streak == 1

        # Second consecutive unknown-telemetry scan invalidates grace=1, preserves grace=2 at streak=2
        svc_scan.sync_from_scan(
            published_opportunities=[],
            radar_events=[ep_matched_event],
            now=T0 + timedelta(hours=2),
        )
        with svc_scan._get_connection() as conn:
            row_after_2 = conn.execute(
                "SELECT * FROM radar_auto_watchlist WHERE episode_id = ?", (ep.episode_id,)
            ).fetchone()
        saved_2 = svc_scan._row_to_episode(row_after_2)
        if grace_limit == 1:
            assert saved_2.status is AutoWatchStatus.HARD_INVALIDATED
        else:
            assert saved_2.status is AutoWatchStatus.WATCHLIST
            assert saved_2.unknown_telemetry_streak == 2


@pytest.mark.asyncio
async def test_pbu_service_marks_empty_quote_outage_degraded(tmp_path: Path) -> None:
    """Audit regression: empty quote outage must report status='degraded', never 'ok'."""
    db_path = tmp_path / "outage.sqlite3"
    store = PostBlowoffUnwindWatchStore(db_path)
    settings = Settings(state_db_path=db_path, post_blowoff_unwind_watch_enabled=True)
    svc = PostBlowoffUnwindWatchService(store, settings)
    empty_market = _FakePbuMarket([_inst("BLURUSDT")], [], {})
    cyc = await svc.run_cycle(empty_market, evaluated_at=T0)
    assert cyc["fresh_quotes"] == 0
    assert cyc["status"] == "degraded"


# ---------------------------------------------------------------------------
# 3. Integration Tests: SQLite Store, Service Multi-Cycle & FastAPI ASGI Portal
# ---------------------------------------------------------------------------


class _FakePbuMarket:
    def __init__(
        self,
        instruments: Sequence[Instrument],
        quotes: Sequence[Quote],
        candles_map: dict[str, list[Candle]],
    ) -> None:
        self._instruments = list(instruments)
        self._quotes = list(quotes)
        self._candles = candles_map
        self.candle_calls = 0

    async def instruments(self) -> Sequence[Instrument]:
        return self._instruments

    async def quotes(self, instruments: Sequence[Instrument]) -> Sequence[Quote]:
        wanted = {i.id.symbol for i in instruments}
        return [q for q in self._quotes if q.instrument_id.symbol in wanted]

    async def candles(self, instrument: Instrument, interval: str, limit: int) -> Sequence[Candle]:
        self.candle_calls += 1
        return self._candles.get(instrument.id.symbol, [])[-limit:]


@pytest.mark.asyncio
@pytest.mark.parametrize(("minute_enabled", "rebound_enabled"), [(False, False), (False, True), (True, True)])
async def test_pbu_service_end_to_end_enroll_resolve_and_cooldown(
    tmp_path: Path, minute_enabled: bool, rebound_enabled: bool,
) -> None:
    db_path = tmp_path / "pbu_state.sqlite3"
    store = PostBlowoffUnwindWatchStore(db_path)
    assert (os.stat(db_path).st_mode & 0o777) == 0o600
    settings = Settings(
        state_db_path=db_path, post_blowoff_unwind_watch_enabled=True,
        pbu_minute_outcomes_enabled=minute_enabled, pbu_rebound_research_enabled=rebound_enabled,
        pbu_v5_high_conviction_htf_enabled=False,
    )
    service = PostBlowoffUnwindWatchService(store, settings)

    # Cycle 1: BLURUSDT qualifies, QUIETUSDT fails range, THINUSDT fails $20M vol
    insts = [_inst("BLURUSDT"), _inst("QUIETUSDT"), _inst("THINUSDT"), _inst("BTCUSDT")]
    q1 = [
        _quote("BLURUSDT", "1.1200", now=T0, vol_24h="45000000", chg_24h="-20"),
        _quote("QUIETUSDT", "1.0400", now=T0, vol_24h="40000000", chg_24h="-10"),
        _quote("THINUSDT", "1.1200", now=T0, vol_24h="5000000", chg_24h="-25"),
    ]
    c_blur = _blowoff_unwind_candles(T0, peak=1.60, low_base=1.00, final_close=1.12)
    c_quiet = _blowoff_unwind_candles(T0, peak=1.15, low_base=1.00, final_close=1.04)
    c_blur[-1] = replace(c_blur[-1], quote_volume=D("100"), taker_buy_quote_volume=D("60"))
    market1 = _FakePbuMarket(
        insts, q1, {"BLURUSDT": c_blur, "QUIETUSDT": c_quiet, "THINUSDT": c_blur, "BTCUSDT": c_blur},
    )

    cyc1 = await service.run_cycle(market1, evaluated_at=T0)
    assert cyc1["status"] == "ok"
    assert cyc1["enrolled_count"] == 1
    assert cyc1["active_count"] == 1
    assert cyc1["shadow_only"] is True
    assert cyc1["live_radar_unaffected"] is True
    assert market1.candle_calls == 3  # Same baseline and benchmark requests with or without capture.
    evidence = store.active_episodes()[0].rebound_evidence
    if minute_enabled and rebound_enabled:
        assert cyc1["rebound_research_capture"] is True
        assert evidence is not None
        assert evidence.relative_pp == 0
        assert evidence.taker_buy_sell_ratio == D("1.5")
        assert evidence.decision == "entered"
    else:
        assert "rebound_research_capture" not in cyc1
        assert evidence is None

    snap1 = service.snapshot()
    assert len(snap1["active"]) == 1
    ep_dict = snap1["active"][0]
    assert ep_dict["symbol"] == "BLURUSDT"
    target_px = D(str(ep_dict["target_price"]))

    # Cycle 2 (T0+4h): BLURUSDT drops through frozen target -> TARGET_REACHED & cooldown blocks re-enroll
    t4 = T0 + timedelta(hours=4)
    hit_bars = [
        *c_blur,
        Candle(
            opened_at=T0,
            closed_at=T0 + timedelta(hours=1) - timedelta(milliseconds=1),
            open=D("1.12"),
            high=D("1.13"),
            low=D("1.10"),
            close=D("1.11"),
            volume=D("700000"),
            closed=True,
        ),
        Candle(
            opened_at=T0 + timedelta(hours=1),
            closed_at=T0 + timedelta(hours=2) - timedelta(milliseconds=1),
            open=D("1.11"),
            high=D("1.12"),
            low=D("1.08"),
            close=D("1.09"),
            volume=D("750000"),
            closed=True,
        ),
        Candle(
            opened_at=T0 + timedelta(hours=2),
            closed_at=T0 + timedelta(hours=3) - timedelta(milliseconds=1),
            open=D("1.09"),
            high=D("1.10"),
            low=target_px - D("0.01"),
            close=target_px,
            volume=D("800000"),
            closed=True,
        ),
        Candle(
            opened_at=T0 + timedelta(hours=3),
            closed_at=t4 - timedelta(milliseconds=1),
            open=target_px,
            high=target_px * D("1.005"),
            low=target_px * D("0.98"),
            close=target_px * D("0.99"),
            volume=D("800000"),
            closed=True,
        ),
    ]
    q2 = [
        _quote("BLURUSDT", f"{target_px * D('0.99'):.4f}", now=t4, vol_24h="55000000", chg_24h="-30"),
        _quote("QUIETUSDT", "1.0400", now=t4, vol_24h="40000000", chg_24h="-10"),
    ]
    market2 = _FakePbuMarket(insts[:2], q2, {"BLURUSDT": hit_bars, "QUIETUSDT": c_quiet})
    cyc2 = await service.run_cycle(market2, evaluated_at=t4)
    assert cyc2["resolved_count"] == 1
    assert cyc2["active_count"] == 0
    assert cyc2["enrolled_count"] == 0
    assert cyc2["rejection_counts"].get("cooldown_active") == 1

    snap2 = service.snapshot()
    assert snap2["summary"]["target_reached"] == 1
    assert snap2["summary"]["positive_resolved"] == 1
    assert snap2["summary"]["mean_realized_r"] > 1.8
    frozen, = PostBlowoffUnwindWatchStore.read_research_window(db_path, start=T0, end=t4)
    assert frozen.rebound_evidence == evidence
    assert frozen.outcome_measurement_version == (MINUTE_OUTCOME_VERSION if evidence else None)


def test_pbu_store_refuses_symlinks(tmp_path: Path) -> None:
    real = tmp_path / "real.sqlite3"
    real.touch()
    link = tmp_path / "link.sqlite3"
    link.symlink_to(real)
    with pytest.raises(ValueError, match="symlinks refused"):
        PostBlowoffUnwindWatchStore(link)


def test_portal_pbu_watch_asgi_flag_off_and_flag_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "state" / "atlas_state.sqlite3"
    token = "test-operator-secret-token-for-pbu-tests-123456"
    monkeypatch.setenv("ATLAS_STATE_DB_PATH", str(db_path))
    monkeypatch.setenv("ATLAS_OPERATOR_TOKEN", token)
    monkeypatch.setenv("ATLAS_SCREENER_CRON_ENABLED", "false")
    monkeypatch.setenv("ATLAS_POST_BLOWOFF_UNWIND_WATCH_ENABLED", "false")
    portal._pbu_watch_service = None

    app = create_app()
    with TestClient(app) as client:
        # 1. Public read returns HTTP 200 with enabled=False & shadow_only=True
        r_get = client.get("/api/screener/pbu-watch")
        assert r_get.status_code == 200
        body = r_get.json()
        assert body["enabled"] is False
        assert body["shadow_only"] is True
        assert body["live_radar_unaffected"] is True
        assert db_path.exists()

        # 2. Unauthenticated POST refused
        r_unauth = client.post("/api/screener/pbu-watch/tick")
        assert r_unauth.status_code in (401, 403)

        # 3. Authenticated POST while flag is OFF returns disabled without touching market
        r_off = client.post(
            "/api/screener/pbu-watch/tick", headers={"Authorization": f"Bearer {token}"}
        )
        assert r_off.status_code == 200
        assert r_off.json()["status"] == "disabled"

    # 4. Flag ON: verify full ASGI POST tick -> SQLite persistence -> GET snapshot with stubbed market
    now_live = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    monkeypatch.setenv("ATLAS_POST_BLOWOFF_UNWIND_WATCH_ENABLED", "true")
    portal._pbu_watch_service = None

    c_blur = _blowoff_unwind_candles(now_live, peak=1.60, low_base=1.00, final_close=1.12)
    fake_market = _FakePbuMarket(
        [_inst("BLURUSDT")],
        [_quote("BLURUSDT", "1.1200", now=datetime.now(UTC), vol_24h="45000000", chg_24h="-20")],
        {"BLURUSDT": c_blur},
    )

    class _FakeRuntime:
        def __init__(self, settings: Settings) -> None:
            self.settings = settings
            self.futures_market = fake_market

        async def close(self) -> None:
            return None

    async def _fake_get_runtime(settings: Settings | None = None) -> Any:
        active = settings or Settings(
            state_db_path=db_path,
            operator_token=token,
            screener_cron_enabled=False,
            post_blowoff_unwind_watch_enabled=True,
            pbu_v5_high_conviction_htf_enabled=False,
        )
        return _FakeRuntime(active)

    monkeypatch.setattr(portal, "get_portal_runtime", _fake_get_runtime)
    app_on = create_app(
        Settings(
            state_db_path=db_path,
            operator_token=token,
            screener_cron_enabled=False,
            post_blowoff_unwind_watch_enabled=True,
            pbu_v5_high_conviction_htf_enabled=False,
        )
    )
    with TestClient(app_on) as client_on:
        r_tick = client_on.post(
            "/api/screener/pbu-watch/tick", headers={"Authorization": f"Bearer {token}"}
        )
        assert r_tick.status_code == 200
        tick_body = r_tick.json()
        assert tick_body["status"] == "ok"
        assert tick_body["shadow_only"] is True
        assert tick_body["live_radar_unaffected"] is True
        assert tick_body["enrolled_count"] == 1

        r_snap = client_on.get("/api/screener/pbu-watch")
        assert r_snap.status_code == 200
        snap = r_snap.json()
        assert snap["enabled"] is True
        assert len(snap["active"]) == 1
        assert snap["active"][0]["symbol"] == "BLURUSDT"


# ---------------------------------------------------------------------------
# 4. Performance Benchmark: Full 519-Symbol Market-Wide Universe Envelope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pbu_performance_519_symbol_universe_bounded_latency(tmp_path: Path) -> None:
    """Verify bounded Stage-0 selection + evaluation across 519 symbols completes well under 500ms."""
    base_candles = _blowoff_unwind_candles(T0, peak=1.60, low_base=1.00, final_close=1.12)
    quiet_candles = _blowoff_unwind_candles(T0, peak=1.14, low_base=1.00, final_close=1.04)

    insts: list[Instrument] = []
    quotes: list[Quote] = []
    candles_map: dict[str, list[Candle]] = {}
    for idx in range(519):
        sym = f"TOK{idx:03d}USDT"
        insts.append(_inst(sym, base=f"TOK{idx:03d}"))
        is_liquid = idx < 120
        is_qualifying = idx < 10
        vol = "45000000" if is_liquid else "2000000"
        chg = f"{-25.0 + idx * 0.1:.2f}"
        quotes.append(_quote(sym, "1.1200" if is_qualifying else "1.0400", now=T0, vol_24h=vol, chg_24h=chg))
        candles_map[sym] = base_candles if is_qualifying else quiet_candles

    market = _FakePbuMarket(insts, quotes, candles_map)
    store = PostBlowoffUnwindWatchStore(tmp_path / "perf.sqlite3")
    settings = Settings(
        state_db_path=tmp_path / "perf.sqlite3",
        post_blowoff_unwind_watch_enabled=True,
        pbu_v5_high_conviction_htf_enabled=False,
    )
    service = PostBlowoffUnwindWatchService(store, settings)

    t_start = time.perf_counter()
    cyc = await service.run_cycle(market, evaluated_at=T0)
    elapsed_ms = (time.perf_counter() - t_start) * 1000.0

    assert cyc["status"] == "ok"
    assert cyc["universe_instruments"] == 519
    assert cyc["stage0_selected"] == 40  # strictly bounded by max_candidates_per_cycle
    assert market.candle_calls == 40  # never fetches candles for all 519 symbols
    # Without BTCUSDT RS6 verification, all 10 are non-priority -> 8 admitted, 2 blocked by slot reservation.
    assert cyc["enrolled_count"] == 8
    assert cyc["rejection_counts"].get("capacity_reserved_non_priority") == 2
    assert cyc["capacity_blocked_count"] == 2
    assert elapsed_ms < 500.0, f"519-symbol bounded PBU cycle took {elapsed_ms:.1f}ms (budget < 500ms)"


@pytest.mark.asyncio
async def test_pbu_v4_persistent_staging_btc_relative_weakness_and_tier_a(tmp_path: Path) -> None:
    """Verify persistent SQLite staging -> graduation traceability, BTC 6h relative weakness, and TIER_A tagging."""
    db_path = tmp_path / "v4_staging.sqlite3"
    store = PostBlowoffUnwindWatchStore(db_path)
    settings = Settings(
        state_db_path=db_path,
        post_blowoff_unwind_watch_enabled=True,
        pbu_v5_high_conviction_htf_enabled=False,
    )
    svc = PostBlowoffUnwindWatchService(store, settings)

    # BTCUSDT flat/slightly up over 6h (+1.0%)
    btc_bars = _custom_series_candles(
        T0,
        [(60000.0, 60200.0, 59900.0, 60000.0 + i * 10.0) for i in range(90)],
    )
    # Stage 1 cycle (T0): STGUSDT is in HTF bearish stack, not yet rejecting red (ret4_positive=True)
    c_stage = _blowoff_unwind_candles(T0, peak=1.60, low_base=1.00, final_close=1.12, ret4_positive=True, bars_count=90)
    insts = [_inst("BTCUSDT"), _inst("STGUSDT")]
    q1 = [
        _quote("BTCUSDT", "60900.0", now=T0, vol_24h="5000000000", chg_24h="0.5"),
        _quote("STGUSDT", "1.1200", now=T0, vol_24h="45000000", chg_24h="-18.0"),
    ]
    m1 = _FakePbuMarket(insts, q1, {"BTCUSDT": btc_bars, "STGUSDT": c_stage})
    cyc1 = await svc.run_cycle(m1, evaluated_at=T0)
    assert cyc1["status"] == "ok"
    assert cyc1["enrolled_count"] == 0
    assert cyc1["staging_count"] == 1
    assert cyc1["btc_ret_6h_pct"] is not None
    assert cyc1["staging_candidates"][0]["rel_ret_6h_vs_btc"] is not None
    staged_recs = store.recent_staging_records(now=T0, max_age_hours=24)
    assert "STGUSDT" in staged_recs
    assert staged_recs["STGUSDT"]["cycles_staged"] == 1

    # Stage 2 cycle (T0 + 1h): STGUSDT completes ordered green-bounce EMA20 touch -> red rejection,
    # with faded post-peak volume (peak bar volume high, last 4 bars low -> volume_decay_ratio <= 0.70)
    # and 90 bars (< ema80) -> promotes as TIER_A with prior_staging_cycles == 1!
    t1 = T0 + timedelta(hours=1)
    btc_bars_t1 = _custom_series_candles(
        t1,
        [(60000.0, 60200.0, 59900.0, 60000.0 + i * 10.0) for i in range(90)],
    )
    from dataclasses import replace as dc_replace

    raw_c2 = _blowoff_unwind_candles(t1, peak=1.60, low_base=1.00, final_close=1.12, bars_count=90)
    # Boost peak-window volume (peak_idx = 90 - 26 = 64) so volume_decay_ratio <= 0.70
    c_confirm = [
        dc_replace(bar, volume=D("2000000")) if 63 <= idx <= 66 else bar
        for idx, bar in enumerate(raw_c2)
    ]
    q2 = [
        _quote("BTCUSDT", "60900.0", now=t1, vol_24h="5000000000", chg_24h="0.5"),
        _quote("STGUSDT", "1.1200", now=t1, vol_24h="45000000", chg_24h="-20.0"),
    ]
    m2 = _FakePbuMarket(insts, q2, {"BTCUSDT": btc_bars_t1, "STGUSDT": c_confirm})
    cyc2 = await svc.run_cycle(m2, evaluated_at=t1)
    assert cyc2["enrolled_count"] == 1
    assert cyc2["persisted_staging_pinned_count"] == 1
    assert cyc2["enrolled_by_tier"] == {"tier_a": 1}

    ep = store.active_episodes()[0]
    assert ep.symbol == "STGUSDT"
    assert ep.conviction_tier == "tier_a"
    assert ep.below_ema80 is True
    assert ep.prior_staging_cycles == 1
    assert ep.rel_ret_6h_vs_btc is not None
    # Graduated symbol is cleared from staging table
    assert "STGUSDT" not in store.recent_staging_records(now=t1, max_age_hours=24)


def test_pbu_v4_off_hour_coverage_expiry_quote_and_be_quote_regressions() -> None:
    """Cover all three resolver regressions from independent v4 audit probes."""
    from dataclasses import replace as dc_replace

    candles = _blowoff_unwind_candles(T0, peak=1.60, low_base=1.00, final_close=1.12)
    ev = evaluate_pbu_candidate(
        "AUDUSDT",
        candles,
        now=T0,
        quote=_quote("AUDUSDT", "1.1200"),
        tick_size=D("0.0001"),
        market_breadth_24h_pct=D("0.0"),
    )
    assert ev.qualified is True
    ep = create_pbu_episode(symbol="AUDUSDT", base_asset="AUD", evaluation=ev, now=T0)
    off = dc_replace(
        ep,
        enrolled_at=T0 + timedelta(minutes=10),
        expires_at=ep.expires_at + timedelta(minutes=10),
    )

    def _bar(i: int, low: Decimal, high: Decimal, close: Decimal) -> Candle:
        opened = T0 + timedelta(hours=i)
        return Candle(
            opened_at=opened,
            closed_at=opened + timedelta(hours=1) - timedelta(milliseconds=1),
            open=ep.entry_price,
            high=high,
            low=low,
            close=close,
            volume=D("1000"),
            closed=True,
        )

    flat = [_bar(i, ep.entry_price, ep.entry_price, ep.entry_price) for i in range(24)]

    # 1. Missing entry-spanning bar blocks quote target resolution
    after_entry_hr = T0 + timedelta(hours=1, minutes=10)
    uncovered = advance_pbu_episode(
        off,
        now=after_entry_hr,
        quote=_quote("AUDUSDT", f"{ep.target_price:.4f}", now=after_entry_hr),
        closed_1h_bars=[],
    )
    assert uncovered.state is PbuWatchState.WATCHING
    assert uncovered.realized_r is None
    assert uncovered.coverage_complete is False
    assert uncovered.coverage_gap_reason == "missing_entry_spanning_1h_bar"

    # 2. Post-expiry quote observed 30m after expires_at CANNOT score EXPIRED_24H
    after_expiry = off.expires_at + timedelta(minutes=30)
    future_mark = advance_pbu_episode(
        off,
        now=after_expiry,
        quote=_quote("AUDUSDT", f"{ep.entry_price * D('0.96'):.4f}", now=after_expiry),
        closed_1h_bars=flat,
    )
    assert future_mark.state is PbuWatchState.INVALIDATED
    assert future_mark.realized_r is None
    assert future_mark.coverage_gap_reason == "missing_expiry_market_evidence"

    # 2b. Fresh quote observed AT off.expires_at with full spanning+post bars DOES score EXPIRED_24H
    valid_off_exp = advance_pbu_episode(
        off,
        now=off.expires_at,
        quote=_quote("AUDUSDT", f"{ep.entry_price * D('0.96'):.4f}", now=off.expires_at),
        closed_1h_bars=flat,
    )
    assert valid_off_exp.state is PbuWatchState.EXPIRED_24H
    assert valid_off_exp.realized_r is not None and valid_off_exp.realized_r > D("0")

    # 3. Quote crossing armed BE stop locks be_simulated_r == 0.000 even if later quote hits target
    t1 = T0 + timedelta(hours=1, minutes=1)
    arm_low = ep.entry_price * (D("1") - ep.risk_fraction * D("0.80"))
    arm_bar = _bar(0, arm_low, ep.entry_price, ep.entry_price)
    at_be = advance_pbu_episode(
        ep,
        now=t1,
        quote=_quote("AUDUSDT", f"{ep.entry_price:.4f}", now=t1),
        closed_1h_bars=[arm_bar],
    )
    assert at_be.be_stop_armed is True
    assert at_be.be_simulated_r == D("0.000")

    t2 = t1 + timedelta(minutes=10)
    after_be = advance_pbu_episode(
        at_be,
        now=t2,
        quote=_quote("AUDUSDT", f"{ep.target_price:.4f}", now=t2),
        closed_1h_bars=[arm_bar],
    )
    assert after_be.state is PbuWatchState.TARGET_REACHED
    assert after_be.realized_r is not None and after_be.realized_r > D("1.5")
    assert after_be.be_stop_armed is True
    assert after_be.be_simulated_r == D("0.000")


@pytest.mark.asyncio
async def test_pbu_v4_stage0_reserves_fresh_losers_and_fetches_limit_99(tmp_path: Path) -> None:
    """15 active pins + 30 handoffs must still reserve fresh loser capacity and use limit=99 (weight=1)."""
    db = tmp_path / "pressure.sqlite3"
    book = PostBlowoffUnwindWatchStore(db)
    gainers = TopGainerShortWatchStore(db)

    base_ev = evaluate_pbu_candidate(
        "BASEUSDT",
        _blowoff_unwind_candles(T0),
        now=T0,
        quote=_quote("BASEUSDT", "1.1200"),
        tick_size=D("0.0001"),
        market_breadth_24h_pct=D("0"),
    )
    assert base_ev.qualified is True

    active_names = [f"ACTIVE{i}USDT" for i in range(15)]
    handoff_names = [f"HAND{i}USDT" for i in range(30)]
    stage_names = [f"STAGE{i}USDT" for i in range(6)]
    loser_names = [f"FRESH{i}USDT" for i in range(25)]
    active_eps = [
        create_pbu_episode(symbol=s, base_asset=s[:-4], evaluation=base_ev, now=T0 - timedelta(hours=1))
        for s in active_names
    ]
    gainers.save_cycle(
        {"cycle_id": "tg", "evaluated_at": T0.isoformat()},
        [
            TopGainerWatchEpisode(
                episode_id=s,
                symbol=s,
                base_asset=s[:-4],
                state=TopGainerWatchState.WATCHING,
                enrolled_at=T0 - timedelta(hours=1),
                updated_at=T0 - timedelta(hours=1),
                anchor_price=D("1"),
                anchor_24h_pct=D("9"),
                peak_price=D("1"),
                peak_24h_pct=D("9"),
                latest_price=D("1"),
                latest_24h_pct=D("9"),
            )
            for s in handoff_names
        ],
    )
    book.save_cycle(
        {"cycle_id": "pbu", "evaluated_at": (T0 - timedelta(hours=1)).isoformat()},
        active_eps,
        staged_candidates=[{"symbol": s} for s in stage_names],
    )

    all_names = active_names + handoff_names + stage_names + loser_names
    quotes = [
        _quote(s, "1.1200", now=T0, chg_24h="-40" if s in loser_names else "9")
        for s in all_names
    ]

    class _TracedMarket(_FakePbuMarket):
        def __init__(self) -> None:
            super().__init__([_inst(s) for s in all_names], quotes, {})
            self.fetched: set[str] = set()
            self.limits: set[int] = set()

        async def candles(self, instrument: Instrument, interval: str, limit: int = 100) -> list[Candle]:
            self.fetched.add(instrument.id.symbol)
            self.limits.add(limit)
            return await super().candles(instrument, interval, limit)

    market = _TracedMarket()
    svc = PostBlowoffUnwindWatchService(book, Settings(state_db_path=db), top_gainer_store=gainers)
    result = await svc.run_cycle(market, evaluated_at=T0)

    assert result["stage0_selected"] == 40
    assert result["persisted_staging_pinned_count"] == 5
    # F2 gainer-first allocation: with 0 fresh >=+10% gainers, 15 active pins + 25 TopGainer handoffs fill 40 (no loser starvation).
    assert len(market.fetched.intersection(handoff_names)) == 25
    assert len(market.fetched.intersection(loser_names)) == 0
    assert result["stage0_selection"]["handoffs_selected"] == 25
    assert result["stage0_selection"]["handoffs_deferred"] == 10
    assert market.limits == {99}


@pytest.mark.asyncio
async def test_pbu_v4_btc_gap_rejects_mislabeled_6h_telemetry(tmp_path: Path) -> None:
    """Missing hour in BTCUSDT history must produce btc_ret_6h_pct=None (never label 7h span as 6h)."""
    db = tmp_path / "btc_gap.sqlite3"
    store = PostBlowoffUnwindWatchStore(db)
    svc = PostBlowoffUnwindWatchService(
        store,
        Settings(state_db_path=db, pbu_v5_high_conviction_htf_enabled=False),
    )

    btc_bars: list[Candle] = []
    for i in range(-8, 0):
        if i == -3:
            continue
        opened = T0 + timedelta(hours=i)
        px = D(100 + i)
        btc_bars.append(
            Candle(
                opened_at=opened,
                closed_at=opened + timedelta(hours=1) - timedelta(milliseconds=1),
                open=px,
                high=px,
                low=px,
                close=px,
                volume=D("1000"),
                closed=True,
            )
        )
    coin_bars = _blowoff_unwind_candles(T0, bars_count=90)
    quotes = [
        _quote("GAPUSDT", "1.1200", now=T0, chg_24h="-18"),
        _quote("BTCUSDT", "99", now=T0, vol_24h="5000000000", chg_24h="0"),
    ]
    market = _FakePbuMarket(
        [_inst("GAPUSDT"), _inst("BTCUSDT")],
        quotes,
        {"GAPUSDT": coin_bars, "BTCUSDT": btc_bars},
    )
    result = await svc.run_cycle(market, evaluated_at=T0)
    ep = store.active_episodes()[0]
    assert result["btc_ret_6h_pct"] is None
    assert ep.rel_ret_6h_vs_btc is None


@pytest.mark.asyncio
async def test_pbu_v4_sqlite_lock_contention_does_not_block_async_deadline(tmp_path: Path) -> None:
    """SQLite lock waits run off the event loop so asyncio.wait_for cancels promptly."""
    import asyncio
    import sqlite3
    import time

    db = tmp_path / "deadline.sqlite3"
    store = PostBlowoffUnwindWatchStore(db, busy_timeout=0.25)
    svc = PostBlowoffUnwindWatchService(store, Settings(state_db_path=db))

    holder = sqlite3.connect(db)
    try:
        holder.execute("BEGIN IMMEDIATE")
        t0 = time.perf_counter()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                svc.run_cycle(_FakePbuMarket([], [], {}), evaluated_at=T0),
                timeout=0.03,
            )
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.12, f"asyncio.wait_for blocked event loop for {elapsed * 1000:.1f}ms"
    finally:
        holder.close()
        await asyncio.sleep(0.05)


def test_pbu_v4_quote_interval_bounds_reject_pre_entry_and_post_expiry_quotes() -> None:
    """PBU-02: quotes before enrolled_at or after expires_at (even +30s) must never score outcomes."""
    from dataclasses import replace as dc_replace

    candles = _blowoff_unwind_candles(T0, peak=1.60, low_base=1.00, final_close=1.12)
    ev = evaluate_pbu_candidate(
        "BNDUSDT",
        candles,
        now=T0,
        quote=_quote("BNDUSDT", "1.1200"),
        tick_size=D("0.0001"),
        market_breadth_24h_pct=D("0.0"),
    )
    assert ev.qualified is True
    ep = create_pbu_episode(symbol="BNDUSDT", base_asset="BND", evaluation=ev, now=T0)
    off = dc_replace(
        ep,
        enrolled_at=T0 + timedelta(minutes=10),
        expires_at=ep.expires_at + timedelta(minutes=10),
    )

    def _bar(i: int) -> Candle:
        opened = T0 + timedelta(hours=i)
        return Candle(
            opened_at=opened,
            closed_at=opened + timedelta(hours=1) - timedelta(milliseconds=1),
            open=ep.entry_price,
            high=ep.entry_price,
            low=ep.entry_price,
            close=ep.entry_price,
            volume=D("1000"),
            closed=True,
        )

    flat = [_bar(i) for i in range(24)]

    # 1. Pre-enrollment quote (2 minutes before enrolled_at) must NOT trigger target or MFE
    pre_entry = advance_pbu_episode(
        off,
        now=off.enrolled_at + timedelta(minutes=1),
        quote=_quote(
            "BNDUSDT",
            f"{ep.target_price:.4f}",
            now=off.enrolled_at - timedelta(minutes=2),
        ),
        closed_1h_bars=[],
    )
    assert pre_entry.state is PbuWatchState.WATCHING
    assert pre_entry.realized_r is None
    assert pre_entry.peak_mfe_pct == D("0")

    # 2. Slightly-late post-expiry quote (+30s after expires_at) must NOT score EXPIRED_24H
    slightly_late = off.expires_at + timedelta(seconds=30)
    post_exp = advance_pbu_episode(
        off,
        now=slightly_late,
        quote=_quote(
            "BNDUSDT",
            f"{ep.entry_price * D('0.96'):.4f}",
            now=slightly_late,
        ),
        closed_1h_bars=flat,
    )
    assert post_exp.state is PbuWatchState.INVALIDATED
    assert post_exp.realized_r is None
    assert post_exp.coverage_gap_reason == "missing_expiry_market_evidence"

    # 3. Exact-expiry quote (observed_at == expires_at) STILL resolves cleanly as EXPIRED_24H
    exact_exp = advance_pbu_episode(
        off,
        now=off.expires_at,
        quote=_quote(
            "BNDUSDT",
            f"{ep.entry_price * D('0.96'):.4f}",
            now=off.expires_at,
        ),
        closed_1h_bars=flat,
    )
    assert exact_exp.state is PbuWatchState.EXPIRED_24H
    assert exact_exp.realized_r is not None and exact_exp.realized_r > D("0")


@pytest.mark.asyncio
async def test_pbu_v4_timeout_504_followed_by_retry_never_creates_duplicate_active_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PBU-01: a timed-out 504 tick whose save_cycle resumes late cannot commit a duplicate watch."""
    import asyncio
    import threading
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI

    db = tmp_path / "retry.sqlite3"
    entered = threading.Event()
    release = threading.Event()
    completed = threading.Event()

    class _PausedStore(PostBlowoffUnwindWatchStore):
        def save_cycle(self, *args: Any, **kwargs: Any) -> bool:
            if not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("controlled save wait expired")
                try:
                    return super().save_cycle(*args, **kwargs)
                finally:
                    completed.set()
            return super().save_cycle(*args, **kwargs)

    store = _PausedStore(db)
    token = "isolated-test-token-for-timeout-regression-12345"
    settings = Settings(
        state_db_path=db,
        operator_token=token,
        post_blowoff_unwind_watch_enabled=True,
        pbu_v5_high_conviction_htf_enabled=False,
    )
    service = PostBlowoffUnwindWatchService(store, settings)
    current = datetime.now(UTC)
    hour_end = current.replace(minute=0, second=0, microsecond=0)
    fake = _FakePbuMarket(
        [_inst("BLURUSDT")],
        [_quote("BLURUSDT", "1.1200", now=current)],
        {"BLURUSDT": _blowoff_unwind_candles(hour_end, bars_count=90)},
    )

    async def _fake_runtime() -> Any:
        return SimpleNamespace(settings=settings, futures_market=fake)

    real_wait_for = asyncio.wait_for

    async def _short_wait_for(awaitable: Any, timeout: float | None = None) -> Any:
        assert timeout == 25.0
        return await real_wait_for(awaitable, timeout=0.08)

    app = FastAPI()
    app.include_router(portal.portal_router)
    auth = {"Authorization": f"Bearer {token}"}
    monkeypatch.setattr(portal, "get_portal_runtime", _fake_runtime)
    monkeypatch.setattr(portal, "load_settings", lambda: settings)
    monkeypatch.setattr(portal, "_get_pbu_watch_service", lambda *_: service)
    monkeypatch.setattr(portal.asyncio, "wait_for", _short_wait_for)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r_unauth = await client.post("/api/screener/pbu-watch/tick")
            assert r_unauth.status_code == 401

            r_first = await client.post("/api/screener/pbu-watch/tick", headers=auth)
            assert r_first.status_code == 504
            assert entered.is_set()
            assert store.active_episodes() == []

            r_retry = await client.post("/api/screener/pbu-watch/tick", headers=auth)
            assert r_retry.status_code == 200
            assert r_retry.json()["enrolled_count"] == 1

            release.set()
            assert await asyncio.to_thread(completed.wait, 2.0)

            active_eps = store.active_episodes()
            assert len(active_eps) == 1
            assert active_eps[0].symbol == "BLURUSDT"
    finally:
        release.set()


def test_pbu_store_enforces_single_active_episode_per_symbol_at_db_level(tmp_path: Path) -> None:
    """PBU-01 DB defense-in-depth: direct duplicate active saves cannot leave 2 WATCHING rows."""
    db = tmp_path / "unique_active.sqlite3"
    store = PostBlowoffUnwindWatchStore(db)
    ev = evaluate_pbu_candidate(
        "DUPUSDT",
        _blowoff_unwind_candles(T0),
        now=T0,
        quote=_quote("DUPUSDT", "1.1200"),
        tick_size=D("0.0001"),
        market_breadth_24h_pct=D("0"),
    )
    assert ev.qualified is True
    ep1 = create_pbu_episode(symbol="DUPUSDT", base_asset="DUP", evaluation=ev, now=T0)
    ep2 = create_pbu_episode(
        symbol="DUPUSDT", base_asset="DUP", evaluation=ev, now=T0 + timedelta(seconds=5)
    )
    assert ep1.episode_id != ep2.episode_id
    assert store.save_cycle({"cycle_id": "c1", "evaluated_at": T0.isoformat()}, [ep1]) is True
    assert store.save_cycle({"cycle_id": "c2", "evaluated_at": T0.isoformat()}, [ep2]) is True
    active = store.active_episodes()
    assert len(active) == 1
    assert active[0].episode_id == ep1.episode_id


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_spread", [False, True])
async def test_pbu_v4_candle_budget_hard_caps_illiquid_active_plus_stage0(
    tmp_path: Path, bad_spread: bool,
) -> None:
    """Active refreshes with invalid spread or low turnover still consume the same budget."""
    db = tmp_path / "budget.sqlite3"
    store = PostBlowoffUnwindWatchStore(db)
    ev = evaluate_pbu_candidate(
        "BASEUSDT",
        _blowoff_unwind_candles(T0),
        now=T0,
        quote=_quote("BASEUSDT", "1.1200"),
        tick_size=D("0.0001"),
        market_breadth_24h_pct=D("0"),
    )
    assert ev.qualified is True

    active_names = [f"THIN{i}USDT" for i in range(20)]
    liquid_names = [f"LIQUID{i}USDT" for i in range(40)]
    active_eps = [
        create_pbu_episode(symbol=s, base_asset=s[:-4], evaluation=ev, now=T0 - timedelta(hours=1))
        for s in active_names
    ]
    store.save_cycle({"cycle_id": "active", "evaluated_at": (T0 - timedelta(hours=1)).isoformat()}, active_eps)

    names = active_names + liquid_names + ["BTCUSDT"]
    quotes = [
        _quote(s, "1.1200", now=T0, vol_24h="10000" if s in active_names and not bad_spread else "45000000")
        for s in names
    ]
    if bad_spread:
        quotes = [replace(q, ask=D("1.18")) if q.instrument_id.symbol in active_names else q for q in quotes]

    class _LimitMarket(_FakePbuMarket):
        def __init__(self) -> None:
            super().__init__([_inst(s) for s in names], quotes, {})
            self.limits: list[int] = []
            self.fetched: set[str] = set()

        async def candles(self, instrument: Instrument, interval: str, limit: int = 100) -> list[Candle]:
            self.limits.append(limit)
            self.fetched.add(instrument.id.symbol)
            return await super().candles(instrument, interval, limit)

    market = _LimitMarket()
    svc = PostBlowoffUnwindWatchService(store, Settings(state_db_path=db))
    cyc = await svc.run_cycle(market, evaluated_at=T0)
    assert cyc["stage0_selected"] == 20  # 40 budget - 20 active refreshes
    assert len(market.limits) == 41  # 20 active + 20 fresh + BTCUSDT
    assert set(market.limits) == {99}
    assert set(active_names).issubset(market.fetched)


@pytest.mark.asyncio
async def test_pbu_v4_end_to_end_asgi_staging_enrollment_target_and_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full end-to-end ASGI lifecycle: disabled -> enabled -> staging -> TIER_A enroll -> BE + target -> cooldown."""
    from dataclasses import replace as dc_replace
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI

    db = tmp_path / "e2e_state.sqlite3"
    token = "e2e-operator-secret-token-for-pbu-v4-test-987654"
    settings = Settings(
        state_db_path=db,
        operator_token=token,
        post_blowoff_unwind_watch_enabled=True,
        pbu_v5_high_conviction_htf_enabled=False,
    )
    store = PostBlowoffUnwindWatchStore(db)
    service = PostBlowoffUnwindWatchService(store, settings)

    # Align cycles to exact current hour so market timestamps match portal runtime cleanly
    t0 = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
    t1 = t0 + timedelta(hours=1)
    t2 = t0 + timedelta(hours=2)

    btc_t0 = _custom_series_candles(t0, [(60000.0, 60200.0, 59900.0, 60000.0 + i * 10.0) for i in range(90)])
    btc_t1 = _custom_series_candles(t1, [(60000.0, 60200.0, 59900.0, 60000.0 + i * 10.0) for i in range(90)])
    btc_t2 = _custom_series_candles(t2, [(60000.0, 60200.0, 59900.0, 60000.0 + i * 10.0) for i in range(90)])

    # Cycle 1 (t0): staged in EXHAUSTION_STAGING (not yet red rejection)
    c_stage = _blowoff_unwind_candles(t0, peak=1.60, low_base=1.00, final_close=1.12, ret4_positive=True, bars_count=90)
    m_holder: dict[str, Any] = {
        "market": _FakePbuMarket(
            [_inst("BTCUSDT"), _inst("E2EUSDT")],
            [
                _quote("BTCUSDT", "60900.0", now=t0, vol_24h="5000000000", chg_24h="0.5"),
                _quote("E2EUSDT", "1.1200", now=t0, vol_24h="45000000", chg_24h="-18.0"),
            ],
            {"BTCUSDT": btc_t0, "E2EUSDT": c_stage},
        ),
        "now": t0,
    }

    class CycleClock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return m_holder["now"].astimezone(tz)

    monkeypatch.setattr("algotrader.application.post_blowoff_unwind_watch.datetime", CycleClock)

    async def _fake_runtime() -> Any:
        return SimpleNamespace(settings=settings, futures_market=m_holder["market"])

    orig_run_cycle = service.run_cycle

    async def _timed_run_cycle(
        market: Any,
        *,
        evaluated_at: datetime | None = None,
        derivatives_port: Any = None,
    ) -> dict[str, Any]:
        return await orig_run_cycle(
            market,
            evaluated_at=evaluated_at or m_holder["now"],
            derivatives_port=derivatives_port if hasattr(derivatives_port, "derivatives_snapshot") else None,
        )

    monkeypatch.setattr(service, "run_cycle", _timed_run_cycle)
    monkeypatch.setattr(portal, "get_portal_runtime", _fake_runtime)
    monkeypatch.setattr(portal, "load_settings", lambda: settings)
    monkeypatch.setattr(portal, "_get_pbu_watch_service", lambda *_: service)

    app = FastAPI()
    app.include_router(portal.portal_router)
    auth = {"Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Cycle 1: Stage E2EUSDT
        r1 = await client.post("/api/screener/pbu-watch/tick", headers=auth)
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["staging_count"] == 1
        assert b1["enrolled_count"] == 0
        assert b1["btc_ret_6h_pct"] is not None
        stage_snapshot = (await client.get("/api/screener/pbu-watch")).json()
        assert stage_snapshot["active"] == []
        assert [stage["symbol"] for stage in stage_snapshot["watchlist_stages"]] == ["E2EUSDT"]
        assert stage_snapshot["watchlist_stages"][0]["stage"] == "exhaustion_staging"
        m_holder["now"] = t0 + timedelta(hours=1, minutes=16)
        stale_snapshot = (await client.get("/api/screener/pbu-watch")).json()
        assert stale_snapshot["watchlist_stages"] == []

        # Cycle 2 (t1): Graduate E2EUSDT -> confirmed TIER_A active watch
        raw_c2 = _blowoff_unwind_candles(t1, peak=1.60, low_base=1.00, final_close=1.12, bars_count=90)
        c_confirm = [
            dc_replace(bar, volume=D("2000000")) if 63 <= idx <= 66 else bar
            for idx, bar in enumerate(raw_c2)
        ]
        m_holder["now"] = t1
        m_holder["market"] = _FakePbuMarket(
            [_inst("BTCUSDT"), _inst("E2EUSDT")],
            [
                _quote("BTCUSDT", "60900.0", now=t1, vol_24h="5000000000", chg_24h="0.5"),
                _quote("E2EUSDT", "1.1200", now=t1, vol_24h="45000000", chg_24h="-20.0"),
            ],
            {"BTCUSDT": btc_t1, "E2EUSDT": c_confirm},
        )
        r2 = await client.post("/api/screener/pbu-watch/tick", headers=auth)
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["enrolled_count"] == 1
        assert b2["enrolled_by_tier"] == {"tier_a": 1}

        snap2 = (await client.get("/api/screener/pbu-watch")).json()
        assert len(snap2["active"]) == 1
        ep_dict = snap2["active"][0]
        assert ep_dict["symbol"] == "E2EUSDT"
        assert ep_dict["watchlist_status"] == "awaiting_breakdown"
        assert snap2["watchlist_stages"] == []
        assert ep_dict["conviction_tier"] == "tier_a"
        assert ep_dict["prior_staging_cycles"] == 1
        target_px = D(str(ep_dict["target_price"]))
        detail_url = f"/api/screener/pbu-watch?episode_id={ep_dict['episode_id']}"
        detail = await client.get(detail_url)
        assert detail.status_code == 200
        assert detail.json() == {
            "record_kind": "pbu_shadow_episode",
            "current_policy_version": snap2["policy_version"],
            "episode": ep_dict,
        }
        trigger = ep_dict["breakdown_trigger"]
        assert trigger["frozen_at"] == t1.isoformat()
        floor = min(D(bar["low"]) for bar in trigger["source_bars"])
        trigger_price = D(trigger["price"])
        assert trigger_price % D("0.0001") == 0
        assert trigger_price < floor <= trigger_price + D("0.0001")
        assert ep_dict["breakdown_observation"] is None
        unknown = await client.get("/api/screener/pbu-watch?episode_id=00000000-0000-0000-0000-000000000000")
        assert unknown.status_code == 404
        malformed = await client.get("/api/screener/pbu-watch?episode_id=E2EUSDT")
        assert malformed.status_code == 422

        # Cycle 3 (t2): Closed post-entry bar hits target -> TARGET_REACHED, summary updated, cooldown blocks re-enroll
        hit_bar = Candle(
            opened_at=t1,
            closed_at=t2 - timedelta(milliseconds=1),
            open=D("1.1200"),
            high=D("1.1250"),
            low=target_px - D("0.01"),
            close=target_px,
            volume=D("900000"),
            closed=True,
        )
        m_holder["now"] = t2
        m_holder["market"] = _FakePbuMarket(
            [_inst("BTCUSDT"), _inst("E2EUSDT")],
            [
                _quote("BTCUSDT", "60900.0", now=t2, vol_24h="5000000000", chg_24h="0.5"),
                _quote("E2EUSDT", f"{target_px:.4f}", now=t2, vol_24h="55000000", chg_24h="-32.0"),
            ],
            {"BTCUSDT": btc_t2, "E2EUSDT": [*c_confirm, hit_bar]},
        )
        r3 = await client.post("/api/screener/pbu-watch/tick", headers=auth)
        assert r3.status_code == 200
        b3 = r3.json()
        assert b3["resolved_count"] == 1
        assert b3["active_count"] == 0
        assert b3["enrolled_count"] == 0
        assert b3["rejection_counts"].get("cooldown_active") == 1

        snap3 = (await client.get("/api/screener/pbu-watch")).json()
        assert snap3["active"] == []
        assert len(snap3["resolved"]) == 1
        assert snap3["resolved"][0]["state"] == "target_reached"
        assert snap3["resolved"][0]["watchlist_status"] == "resolved"
        assert snap3["summary"]["target_reached"] == 1
        assert snap3["summary"]["by_tier"]["tier_a"]["positive_rate_pct"] == 100.0
        assert snap3["resolved"][0]["partial_t1_armed"] is True
        assert snap3["resolved"][0]["partial_t1_be_simulated_r"] is not None
        assert snap3["resolved"][0]["partial_t1_be_simulated_r"] > 0
        assert snap3["summary"]["partial50_t1_be"]["measured_count"] == 1
        assert snap3["summary"]["be_075r"]["measured_count"] == 1
        assert (
            snap3["summary"]["by_quality"]["tier_a_blowoff"]["measured_count"]
            + snap3["summary"]["by_quality"]["other"]["measured_count"]
            == 1
        )
        assert snap3["summary"]["graduation_readiness"]["status"] == "collecting_sample"
        resolved_detail = await client.get(detail_url)
        assert resolved_detail.status_code == 200
        assert resolved_detail.json()["episode"] == snap3["resolved"][0]
        for price_key in ("entry_price", "stop_price", "target_price"):
            assert resolved_detail.json()["episode"][price_key] == ep_dict[price_key]
        assert resolved_detail.json()["episode"]["breakdown_trigger"] == trigger
        assert resolved_detail.json()["episode"]["breakdown_observation"] is None


def test_pbu_shadow_deployment_wiring_and_proxy_allowlist() -> None:
    """Verify production compose shadow wiring, strict defaults, and Next.js operator proxy."""
    import yaml

    compose = yaml.safe_load(Path("compose.yaml").read_text())
    atlas_svc = compose["services"]["atlas"]
    env = atlas_svc["environment"]
    assert env["ATLAS_POST_BLOWOFF_UNWIND_WATCH_ENABLED"] == "${ATLAS_POST_BLOWOFF_UNWIND_WATCH_ENABLED:-true}"
    assert env["ATLAS_PBU_MINUTE_OUTCOMES_ENABLED"] == "${ATLAS_PBU_MINUTE_OUTCOMES_ENABLED:-true}"
    assert env["ATLAS_PBU_REBOUND_RESEARCH_ENABLED"] == "${ATLAS_PBU_REBOUND_RESEARCH_ENABLED:-true}"
    assert env["ATLAS_PBU_HANDOFF_CAPTURE_ENABLED"] == "${ATLAS_PBU_HANDOFF_CAPTURE_ENABLED:-true}"
    assert env["ATLAS_WATCHLIST_UNKNOWN_TELEMETRY_GRACE_CYCLES"] == "${ATLAS_WATCHLIST_UNKNOWN_TELEMETRY_GRACE_CYCLES:-1}"
    assert atlas_svc["read_only"] is True
    assert atlas_svc["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in atlas_svc["security_opt"]

    # Code-level Settings defaults remain safely disabled/strict when env is unset
    default_settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert default_settings.post_blowoff_unwind_watch_enabled is False
    assert default_settings.pbu_minute_outcomes_enabled is False
    assert default_settings.pbu_rebound_research_enabled is False
    assert default_settings.pbu_handoff_capture_enabled is False
    assert default_settings.watchlist_unknown_telemetry_grace_cycles == 0

    proxy_read = Path("frontend/app/api/[...path]/route.ts").read_text()
    assert '"screener/pbu-watch"' in proxy_read
    proxy_tick = Path("frontend/app/api/screener/pbu-watch/tick/route.ts").read_text()
    assert '"/api/screener/pbu-watch/tick"' in proxy_tick
    assert "attachOperatorAuth: true" in proxy_tick


def test_pbu_v41_steep_blowoff_ema_lag_stages_and_confirms_only_on_ordered_ema20_retest() -> None:
    """v4.1 C1: steep blow-off (>=60% pump, <EMA20/50/80/VWAP, falling EMA20) overrides EMA20<EMA50 lag."""
    # Build 90 1H bars: flat base at 10 -> vertical +120% blow-off peak at 22 (18h ago) ->
    # steep collapse below EMA20/EMA50/EMA80/VWAP while EMA20 still lags above EMA50.
    ohlc: list[tuple[float, float, float, float]] = []
    # Bars 0..54: quiet base around 10.0
    for _ in range(55):
        ohlc.append((10.0, 10.15, 9.85, 10.0))
    # Bars 55..71: violent blow-off surge 10 -> 22 (+120%)
    for k in range(17):
        px = 10.0 + (k + 1) * (12.0 / 17.0)
        ohlc.append((px - 0.5, px + 0.3, px - 0.6, px))
    # Bars 72..83: steep collapse 22 -> 11.4, then 3-bar pause so RSI >= 30 while EMA20 still > EMA50
    for k in range(12):
        px = 21.0 - k * 0.85
        ohlc.append((px + 0.35, px + 0.45, px - 0.30, px))
    ohlc.extend([
        (11.6, 12.1, 11.3, 12.0),
        (12.0, 12.3, 11.6, 11.8),
        (11.8, 12.2, 11.4, 11.9),
    ])
    # Case A (no EMA20 touch yet): bars 87..88 stay below EMA20 -> must STAGE (not chase!)
    ohlc_no_touch = [
        *ohlc,
        (11.90, 12.20, 11.60, 12.10),  # small green bounce far below EMA20 (~14.5)
        (12.10, 12.15, 11.50, 11.60),  # red rejection
    ]
    bars_no_touch = _custom_series_candles(T0, ohlc_no_touch)
    ev_stage = evaluate_pbu_candidate(
        "BLOWUSDT",
        bars_no_touch,
        now=T0,
        quote=_quote("BLOWUSDT", "11.6000", now=T0, vol_24h="80000000", chg_24h="-38.0"),
        tick_size=D("0.0001"),
        market_breadth_24h_pct=D("22.0"),
    )
    assert ev_stage.qualified is False
    assert ev_stage.ema20_1h is not None and ev_stage.ema50_1h is not None
    assert ev_stage.ema20_1h > ev_stage.ema50_1h  # confirms EMA20 still lags above EMA50!
    assert ev_stage.stage is PbuFunnelStage.EXHAUSTION_STAGING
    assert ev_stage.reason == "awaiting_ordered_ema20_retest"

    # Case B (ordered green bounce touches 1H EMA20 -> red rejection): confirms FAST_BLOWOFF_FAILURE!
    ohlc_touch = [
        *ohlc,
        (11.90, 15.60, 11.70, 13.90),  # green bounce candle tagging 1H EMA20 (~14.6)
        (13.90, 14.00, 11.50, 11.70),  # red rejection closing below EMA20/50/80/VWAP
    ]
    bars_touch = _custom_series_candles(T0, ohlc_touch)
    ev_ok = evaluate_pbu_candidate(
        "BLOWUSDT",
        bars_touch,
        now=T0,
        quote=_quote("BLOWUSDT", "11.7000", now=T0, vol_24h="80000000", chg_24h="-36.0"),
        tick_size=D("0.0001"),
        market_breadth_24h_pct=D("22.0"),
    )
    assert ev_ok.qualified is True
    assert ev_ok.ema20_1h is not None and ev_ok.ema50_1h is not None
    assert ev_ok.ema20_1h > ev_ok.ema50_1h
    assert ev_ok.track is PbuTrack.FAST_BLOWOFF_FAILURE
    assert ev_ok.stage is PbuFunnelStage.CONFIRMED_SHORT


def test_pbu_target_ladder_checklist_and_watchlist_to_radar_graduation(tmp_path: Path) -> None:
    """Verify 3-tier short target ladder, 5-gate checklist, staged trigger preview, and Watchlist->On-Radar graduation."""
    from algotrader.domain.post_blowoff_unwind_watch import (
        PbuBreakdownObservation,
        build_pbu_episode_checklist,
        build_pbu_stage_checklist,
        compute_pbu_target_ladder,
        evaluate_pbu_radar_graduation,
        is_actionable_pbu_watchlist_stage,
        pbu_radar_lane,
    )

    # 1. Target ladder: strictly ordered stop > entry > T1 (1R) > T2 (exact 2R) > T3 (3R) > 0
    ladder = compute_pbu_target_ladder(D("1.0000"), D("1.1000"), D("0.8000"), tick=D("0.0001"))
    assert ladder == (D("0.9000"), D("0.8000"), D("0.7000"))

    # 2. Staged candidate includes non-binding structural projected trigger & 3-tier targets
    candles = _blowoff_unwind_candles(T0, peak=1.60, low_base=1.00, final_close=1.12, ret4_positive=True)
    staged_ev = evaluate_pbu_candidate(
        "STGUSDT",
        candles,
        now=T0,
        quote=_quote("STGUSDT", "1.1200", now=T0, vol_24h="45000000"),
        tick_size=D("0.0001"),
        market_breadth_24h_pct=D("40.0"),
        btc_ret_6h_pct=D("0.5"),
    )
    assert staged_ev.stage is PbuFunnelStage.EXHAUSTION_STAGING
    summary = staged_ev.stage_summary_dict(base_asset="STG", last_price=D("1.1200"))
    assert summary["projected_stop"] > summary["projected_entry"] > summary["projected_trigger"] > 0
    assert len(summary["projected_targets"]) == 3
    assert summary["projected_targets"][0] > summary["projected_targets"][1] > summary["projected_targets"][2] > 0

    # 3. Confirmed episode starts in WATCHLIST (4/5 gates) and graduates to ON_RADAR (5/5 gates) on timely 1H breakdown
    confirm_candles = _blowoff_unwind_candles(T0, peak=1.60, low_base=1.00, final_close=1.12)
    confirm_ev = evaluate_pbu_candidate(
        "GRDUSDT",
        confirm_candles,
        now=T0,
        quote=_quote("GRDUSDT", "1.1200", now=T0, vol_24h="45000000"),
        tick_size=D("0.0001"),
        market_breadth_24h_pct=D("40.0"),
        btc_ret_6h_pct=D("1.0"),
    )
    assert confirm_ev.qualified is True and confirm_ev.breakdown_trigger is not None
    ep = create_pbu_episode(symbol="GRDUSDT", base_asset="GRD", evaluation=confirm_ev, now=T0)
    ep = replace(
        ep,
        conviction_tier="tier_a",
        below_ema80=True,
        volume_decay_ratio=D("0.35"),
        pre_peak_pump_pct=D("42.0"),
        rel_ret_6h_vs_btc=D("-2.5"),
    )
    ep_dict = ep.as_dict()
    assert len(ep_dict["targets"]) == 3
    assert ep_dict["targets"][1] == ep_dict["target_price"]
    assert ep_dict["stop_price"] > ep_dict["entry_price"] > ep_dict["targets"][0] > ep_dict["targets"][1] > ep_dict["targets"][2] > 0

    # 3. A qualified PBU setup waits on the Watchlist with a frozen shelf.
    pre_lane, pre_reason, pre_rr = evaluate_pbu_radar_graduation(
        ep, current_policy_version=ep.policy_version, now=T0 + timedelta(minutes=5)
    )
    pre_checks = build_pbu_episode_checklist(ep, current_policy_version=ep.policy_version, now=T0 + timedelta(minutes=5))
    assert pre_lane == "WATCHLIST"
    assert pre_reason == "awaiting_closed_bar_breakdown"
    assert pre_rr is not None and pre_rr >= D("1.25")
    assert len(pre_checks) == 5
    assert sum(1 for c in pre_checks if c["passed"]) == 4
    assert pre_checks[-1]["title"] == "Independent Radar Qualification"
    assert pre_checks[-1]["passed"] is False

    # 3b. Unified v4.2 promotes TIER B blow-offs to WATCHLIST; non-top-gainer (<20% 72h),
    # stale lower-high (peak_vs_98h < 0.90), rebound veto (>= +3pp), and missing-trigger stay SHADOW_ONLY.
    tier_b_lane, tier_b_reason, _ = evaluate_pbu_radar_graduation(
        replace(ep, conviction_tier="tier_b"),
        current_policy_version=ep.policy_version,
        now=T0 + timedelta(minutes=5),
    )
    assert tier_b_lane == "WATCHLIST" and tier_b_reason == "awaiting_closed_bar_breakdown"
    stale_lh_lane, stale_lh_reason, _ = evaluate_pbu_radar_graduation(
        replace(ep, symbol="MIRAUSDT", peak_vs_98h_high_ratio=D("0.6026")),
        current_policy_version=ep.policy_version,
        now=T0 + timedelta(minutes=5),
    )
    assert stale_lh_lane == "SHADOW_ONLY" and stale_lh_reason == "stale_lower_high_below_98h_peak"
    low_pump_lane, low_pump_reason, _ = evaluate_pbu_radar_graduation(
        replace(ep, pre_peak_pump_pct=D("8.5"), htf_pump_14d_pct=D("12.0")),
        current_policy_version=ep.policy_version,
        now=T0 + timedelta(minutes=5),
    )
    assert low_pump_lane == "SHADOW_ONLY" and low_pump_reason == "prior_pump_below_threshold"
    # Live USELESS specimen: the distant pump cannot substitute for the recent blow-off.
    htf_gainer_lane, htf_gainer_reason, _ = evaluate_pbu_radar_graduation(
        replace(ep, symbol="USELESSUSDT", pre_peak_pump_pct=D("19.11"), htf_pump_14d_pct=D("69.06")),
        current_policy_version=ep.policy_version,
        now=T0 + timedelta(minutes=5),
    )
    assert htf_gainer_lane == "SHADOW_ONLY" and htf_gainer_reason == "prior_pump_below_threshold"
    legacy_pump_only = replace(ep, pre_peak_pump_pct=D("19.11"), htf_pump_14d_pct=D("69.06"))
    checklist = build_pbu_episode_checklist(
        legacy_pump_only, current_policy_version=ep.policy_version, now=T0 + timedelta(minutes=5),
    )
    assert checklist[2]["passed"] is False
    legacy_stage = {
        "stage": "exhaustion_staging", "reason": "awaiting_ordered_ema20_retest",
        "pre_peak_pump_pct": 19.11, "htf_pump_14d_pct": 69.06,
        "conviction_tier": "tier_a", "last_price": 1.0, "ema20_1h": 1.03,
    }
    assert build_pbu_stage_checklist(legacy_stage)[2]["passed"] is False
    assert not is_actionable_pbu_watchlist_stage({**legacy_stage, "pre_peak_pump_pct": 25, "last_price": 0.94})
    vetoed_lane, vetoed_reason, _ = evaluate_pbu_radar_graduation(
        replace(ep, rel_ret_6h_vs_btc=D("4.5")),
        current_policy_version=ep.policy_version,
        now=T0 + timedelta(minutes=5),
    )
    assert vetoed_lane == "SHADOW_ONLY" and vetoed_reason == "rebound_veto_rel6h_above_3pp"
    legacy_lane, legacy_reason, _ = evaluate_pbu_radar_graduation(
        replace(ep, breakdown_trigger=None),
        current_policy_version=ep.policy_version,
        now=T0 + timedelta(minutes=5),
    )
    assert legacy_lane == "SHADOW_ONLY" and legacy_reason == "no_frozen_breakdown_trigger"

    # 4. A verified PBU breakdown still requires independent Radar qualification.
    grad_at = T0 + timedelta(hours=1)
    grad_ep = replace(
        ep,
        updated_at=grad_at,
        latest_price=confirm_ev.breakdown_trigger.price - D("0.0005"),
        breakdown_observation=PbuBreakdownObservation(
            bar_closed_at=grad_at,
            observed_at=grad_at + timedelta(seconds=5),
            close_price=confirm_ev.breakdown_trigger.price - D("0.0005"),
        ),
    )
    post_lane, post_reason, rem_rr = evaluate_pbu_radar_graduation(
        grad_ep, current_policy_version=ep.policy_version, now=grad_at + timedelta(minutes=1)
    )
    post_checks = build_pbu_episode_checklist(grad_ep, current_policy_version=ep.policy_version, now=grad_at + timedelta(minutes=1))
    assert post_lane == "WATCHLIST"
    assert post_reason == "breakdown_recorded_awaiting_independent_radar_qualification"
    assert rem_rr is not None and rem_rr >= D("1.25")
    assert sum(1 for c in post_checks if c["passed"]) == 4

    # 4b. Overextended / already-completed live price (remaining Net R:R < 1.25) auto-retires to SHADOW_ONLY!
    chased_ep = replace(
        grad_ep,
        latest_price=ep.target_price + (ep.entry_price - ep.target_price) * D("0.20"),
    )
    chased_lane, chased_reason, _ = evaluate_pbu_radar_graduation(
        chased_ep, current_policy_version=ep.policy_version, now=grad_at + timedelta(minutes=1)
    )
    assert chased_lane == "SHADOW_ONLY" and chased_reason == "remaining_net_rr_below_1_25"

    # 4c. Moved-against-entry live price (>0.50R adverse squeeze toward stop) also retires to SHADOW_ONLY
    adverse_ep = replace(
        ep,
        latest_price=ep.stop_price - (ep.stop_price - ep.entry_price) * D("0.20"),
    )
    adverse_lane, adverse_reason, _ = evaluate_pbu_radar_graduation(
        adverse_ep, current_policy_version=ep.policy_version, now=grad_at + timedelta(minutes=1)
    )
    assert adverse_lane == "SHADOW_ONLY" and adverse_reason == "adverse_squeeze_over_0_5r"

    # 5. Service snapshot & episode_view expose radar_lane, graduation_reason, remaining_net_rr, checklist
    live_now = datetime.now(UTC)
    live_ep = replace(
        grad_ep,
        enrolled_at=live_now - timedelta(hours=2),
        updated_at=live_now - timedelta(minutes=5),
        expires_at=live_now + timedelta(hours=22),
        breakdown_observation=PbuBreakdownObservation(
            bar_closed_at=live_now - timedelta(hours=1),
            observed_at=live_now - timedelta(minutes=59),
            close_price=confirm_ev.breakdown_trigger.price - D("0.0005"),
        ),
    )
    store = PostBlowoffUnwindWatchStore(tmp_path / "pbu_grad.sqlite3")
    store.save_cycle(
        {"cycle_id": "c1", "evaluated_at": live_now.isoformat(), "status": "ok", "policy_version": ep.policy_version},
        [live_ep],
    )
    svc = PostBlowoffUnwindWatchService(
        store,
        Settings(_env_file=None, post_blowoff_unwind_watch_enabled=True),  # type: ignore[call-arg]
    )
    view = svc.episode_view(live_ep.episode_id)
    assert view is not None
    assert view["episode"]["radar_lane"] == "WATCHLIST"
    assert view["episode"]["graduation_reason"] == "breakdown_recorded_awaiting_independent_radar_qualification"
    assert view["episode"]["remaining_net_rr"] >= 1.25
    assert view["episode"]["gates_passed"] == 4
    assert view["episode"]["gates_total"] == 5
    assert len(view["episode"]["checklist"]) == 5
    assert len(view["episode"]["targets"]) == 3
    # Expired episode never stays ON_RADAR
    assert pbu_radar_lane(live_ep, current_policy_version=ep.policy_version, now=live_ep.expires_at + timedelta(seconds=1)) == "SHADOW_ONLY"

    # 6. TIER-A Top-Gainer blow-off hygiene on staged Watchlist items (blocks non-gainers, TIER B, cliffs & rebounds)
    from algotrader.domain.post_blowoff_unwind_watch import is_actionable_pbu_watchlist_stage

    # Clean TIER A post-blowoff top gainer (MAGMAUSDT class: +28.6% pump, <EMA80, vdec 0.15, -2.3% below EMA20)
    assert is_actionable_pbu_watchlist_stage({
        "stage": "exhaustion_staging", "reason": "awaiting_ordered_ema20_retest",
        "pre_peak_pump_pct": 28.6, "below_ema80": True, "volume_decay_ratio": 0.152,
        "rsi_1h": 41.1, "drawdown_from_peak_pct": -23.0, "rel_ret_6h_vs_btc": -0.62,
        "last_price": 0.2307, "ema20_1h": 0.2383,
    }) is True
    # A distant pump alone cannot enter the main Watchlist.
    assert is_actionable_pbu_watchlist_stage({
        "stage": "exhaustion_staging", "reason": "awaiting_ordered_ema20_retest",
        "pre_peak_pump_pct": 16.0, "htf_pump_14d_pct": 129.0, "below_ema80": True, "volume_decay_ratio": 0.35,
        "rsi_1h": 38.0, "drawdown_from_peak_pct": -22.0, "rel_ret_6h_vs_btc": -1.5,
        "last_price": 0.20, "ema20_1h": 0.21,
    }) is False
    # Massive >=60% blow-off top gainer (MEMEUSDT class: +151.6% pump, TIER A vdec 0.044, -8.3% <= 10% below EMA20)
    assert is_actionable_pbu_watchlist_stage({
        "stage": "exhaustion_staging", "reason": "awaiting_ordered_ema20_retest",
        "pre_peak_pump_pct": 151.6, "below_ema80": True, "volume_decay_ratio": 0.044,
        "rsi_1h": 30.7, "drawdown_from_peak_pct": -46.6, "rel_ret_6h_vs_btc": -2.45,
        "last_price": 0.0003854, "ema20_1h": 0.0004203,
    }) is True
    # Non-top-gainer slow bleed (GRAMUSDT class: only +5.5% 72h & +12% 14d pump) is blocked!
    assert is_actionable_pbu_watchlist_stage({
        "stage": "exhaustion_staging", "reason": "awaiting_ordered_ema20_retest",
        "pre_peak_pump_pct": 5.5, "htf_pump_14d_pct": 12.0, "below_ema80": True, "volume_decay_ratio": 0.376,
        "rsi_1h": 34.3, "drawdown_from_peak_pct": -18.4, "rel_ret_6h_vs_btc": 0.18,
        "last_price": 0.8255, "ema20_1h": 0.8415,
    }) is False
    # Unified v4.2 allows TIER B high-volume blow-off unwinds (volume_decay_ratio > 0.70) on Watchlist!
    assert is_actionable_pbu_watchlist_stage({
        "stage": "exhaustion_staging", "reason": "awaiting_ordered_ema20_retest",
        "pre_peak_pump_pct": 35.0, "below_ema80": True, "volume_decay_ratio": 1.25,
        "rsi_1h": 40.0, "drawdown_from_peak_pct": -22.0, "rel_ret_6h_vs_btc": -1.0,
        "last_price": 1.00, "ema20_1h": 1.03,
    }) is True
    # Stale lower-high (peak_vs_98h_high_ratio < 0.90, MIRAUSDT class) is blocked from Watchlist!
    assert is_actionable_pbu_watchlist_stage({
        "stage": "exhaustion_staging", "reason": "awaiting_ordered_ema20_retest",
        "pre_peak_pump_pct": 35.0, "net_pump_vs_72h_open_pct": 22.7, "peak_vs_98h_high_ratio": 0.6026,
        "below_ema80": True, "volume_decay_ratio": 0.29,
        "rsi_1h": 43.0, "drawdown_from_peak_pct": -21.0, "rel_ret_6h_vs_btc": -1.0,
        "last_price": 1.00, "ema20_1h": 1.03,
    }) is False
    # Oversold vertical capitulation cliff (AIAUSDT class: RSI 18.6, -55.7% dd, -16.3% below EMA20) is blocked!
    assert is_actionable_pbu_watchlist_stage({
        "stage": "exhaustion_staging", "reason": "oversold_awaiting_bounce",
        "pre_peak_pump_pct": 17.4, "below_ema80": True, "volume_decay_ratio": 1.484,
        "rsi_1h": 18.6, "drawdown_from_peak_pct": -55.7, "rel_ret_6h_vs_btc": -6.34,
        "last_price": 0.03096, "ema20_1h": 0.03699,
    }) is False
    # Rebound-vetoed staging (>= +3pp vs BTC) is blocked!
    assert is_actionable_pbu_watchlist_stage({
        "stage": "exhaustion_staging", "reason": "awaiting_ordered_ema20_retest",
        "pre_peak_pump_pct": 49.1, "below_ema80": True, "volume_decay_ratio": 0.126,
        "rsi_1h": 45.4, "drawdown_from_peak_pct": -24.9, "rel_ret_6h_vs_btc": 5.15,
        "last_price": 0.03745, "ema20_1h": 0.03818,
    }) is False


@pytest.mark.asyncio
async def test_pbu_excludes_collapsed_priority_and_preserves_14d_diagnostics(tmp_path: Path) -> None:
    """Only active top-gainer watches get priority. Historical pump telemetry remains readable."""
    from algotrader.domain.post_blowoff_unwind_watch import compute_pbu_htf_14d_context

    db = tmp_path / "handoff_htf.sqlite3"
    pbu_store = PostBlowoffUnwindWatchStore(db)
    tg_store = TopGainerShortWatchStore(db)

    collapsed_ep = TopGainerWatchEpisode(
        episode_id="col-1",
        symbol="COLLAPSEUSDT",
        base_asset="COLLAPSE",
        state=TopGainerWatchState.INVALIDATED,
        enrolled_at=T0 - timedelta(hours=36),
        updated_at=T0 - timedelta(hours=2),
        anchor_price=D("1.0"),
        anchor_24h_pct=D("45.0"),
        peak_price=D("2.0"),
        peak_24h_pct=D("100.0"),
        latest_price=D("1.12"),
        latest_24h_pct=D("-15.0"),
        invalidation_reason="collapsed_below_upper_range",
    )
    stale_collapsed = replace(
        collapsed_ep,
        episode_id="col-stale",
        symbol="OLDCOLLAPSEUSDT",
        base_asset="OLDCOLLAPSE",
        updated_at=T0 - timedelta(hours=96),
    )
    watching_ep = replace(
        collapsed_ep,
        episode_id="watch-1",
        symbol="STILLPUMPUSDT",
        base_asset="STILLPUMP",
        state=TopGainerWatchState.WATCHING,
        invalidation_reason=None,
    )
    tg_store.save_cycle(
        {"cycle_id": "tg1", "evaluated_at": T0.isoformat()},
        [collapsed_ep, stale_collapsed, watching_ep],
    )

    svc = PostBlowoffUnwindWatchService(
        pbu_store,
        Settings(state_db_path=db, post_blowoff_unwind_watch_enabled=True),
        top_gainer_store=tg_store,
    )
    assert svc._active_top_gainer_handoff_symbols() == ("STILLPUMPUSDT",)

    # Verify causal 14d daily context captures a multi-day +150% rally that peaked 5 days ago
    daily_bars: list[Candle] = []
    for day_offset in range(-14, 0):
        opened = T0 + timedelta(days=day_offset)
        closed = opened + timedelta(days=1)
        if day_offset < -6:
            lo, hi, cl = D("0.10"), D("0.13"), D("0.12")
        elif day_offset == -5:
            lo, hi, cl = D("0.18"), D("0.25"), D("0.22")
        else:
            lo, hi, cl = D("0.13"), D("0.18"), D("0.14")
        daily_bars.append(
            Candle(
                opened_at=opened,
                closed_at=closed,
                open=lo,
                high=hi,
                low=lo,
                close=cl,
                volume=D("1000000"),
                closed=True,
            )
        )
    p14, dd14, pos14 = compute_pbu_htf_14d_context(
        daily_bars, now=T0, peak_price_48h=D("0.16"), close_now=D("0.14")
    )
    assert p14 == D("150.00")
    assert dd14 == D("-44.00")
    assert pos14 is not None and D("0.25") <= pos14 <= D("0.30")


def test_pbu_partial_t1_be_causal_exit_telemetry_and_sqlite_roundtrip(tmp_path: Path) -> None:
    """Verify strictly causal 50% T1 (1.0R) partial + BE on rest across all barrier paths & legacy DB rows."""
    import json
    import sqlite3

    from algotrader.domain.post_blowoff_unwind_watch import PbuWatchEpisode

    def _bar(idx: int, *, high: str, low: str, close: str) -> Candle:
        opened = T0 + timedelta(hours=idx)
        return Candle(
            opened_at=opened,
            closed_at=opened + timedelta(hours=1) - timedelta(milliseconds=1),
            open=D(close),
            high=D(high),
            low=D(low),
            close=D(close),
            volume=D("1000"),
            closed=True,
        )

    base_ep = PbuWatchEpisode(
        episode_id="t1-ep-base",
        symbol="T1USDT",
        base_asset="T1",
        state=PbuWatchState.WATCHING,
        enrolled_at=T0,
        expires_at=T0 + timedelta(hours=24),
        updated_at=T0,
        entry_price=D("1.0000"),
        stop_price=D("1.1000"),
        target_price=D("0.8000"),
        atr_1h=D("0.03"),
        risk_fraction=D("0.10"),
        range_48h_pct=D("40.0"),
        drawdown_from_peak_pct=D("-20.0"),
        pos_in_range_48h=D("0.25"),
        quote_volume_24h=D("50000000"),
        latest_price=D("1.0000"),
        track=PbuTrack.HTF_DOWNTREND_FAILED_RETEST,
        conviction_tier="tier_a",
        pre_peak_pump_pct=D("35.0"),
        rel_ret_6h_vs_btc=D("-1.5"),
    )

    # Path 1: T1 (0.90) reached on bar 0 -> rebound through BE (0.998) & stop (1.10) on bar 1.
    # Baseline stops at -1.020R, BE@0.75R exits 0.000R, 50% T1+BE locks +0.490R!
    ep_giveback = advance_pbu_episode(
        base_ep,
        now=T0 + timedelta(hours=2),
        quote=_quote("T1USDT", "1.1000", now=T0 + timedelta(hours=2)),
        closed_1h_bars=[
            _bar(0, high="1.0100", low="0.8950", close="0.9100"),
            _bar(1, high="1.1100", low="0.9000", close="1.1000"),
        ],
    )
    assert ep_giveback.state is PbuWatchState.STOP_BREACHED
    assert ep_giveback.realized_r == D("-1.020")
    assert ep_giveback.be_stop_armed is True
    assert ep_giveback.be_simulated_r == D("0.000")
    assert ep_giveback.partial_t1_armed is True
    assert ep_giveback.partial_t1_be_simulated_r == D("0.490")

    # Path 2: T1 hit on bar 0, T2 (0.80) hit on bar 1 -> blended (+0.98 + +1.98) / 2 = +1.480R.
    ep_runner = advance_pbu_episode(
        replace(base_ep, episode_id="t1-ep-runner"),
        now=T0 + timedelta(hours=2),
        quote=_quote("T1USDT", "0.8000", now=T0 + timedelta(hours=2)),
        closed_1h_bars=[
            _bar(0, high="1.0100", low="0.8950", close="0.9050"),
            _bar(1, high="0.9200", low="0.7900", close="0.8000"),
        ],
    )
    assert ep_runner.state is PbuWatchState.TARGET_REACHED
    assert ep_runner.realized_r == D("1.980")
    assert ep_runner.partial_t1_armed is True
    assert ep_runner.partial_t1_be_simulated_r == D("1.480")

    # Path 3: Stop hit BEFORE T1 -> full stop -1.020R, partial_t1_armed stays False.
    ep_stop = advance_pbu_episode(
        replace(base_ep, episode_id="t1-ep-stop"),
        now=T0 + timedelta(hours=1),
        quote=_quote("T1USDT", "1.1000", now=T0 + timedelta(hours=1)),
        closed_1h_bars=[_bar(0, high="1.1050", low="0.9500", close="1.1000")],
    )
    assert ep_stop.state is PbuWatchState.STOP_BREACHED
    assert ep_stop.partial_t1_armed is False
    assert ep_stop.partial_t1_be_simulated_r == D("-1.020")

    # Path 4: T1 hit on bar 0, then drifts to +1.5R (0.85) at 24h expiry -> (+0.98 + +1.48)/2 = +1.230R.
    bars_24h = [_bar(0, high="1.0100", low="0.8950", close="0.9000")] + [
        _bar(i, high="0.9500", low="0.8400", close="0.8500") for i in range(1, 24)
    ]
    ep_exp = advance_pbu_episode(
        replace(base_ep, episode_id="t1-ep-exp"),
        now=T0 + timedelta(hours=24),
        quote=_quote("T1USDT", "0.8500", now=T0 + timedelta(hours=24)),
        closed_1h_bars=bars_24h,
    )
    assert ep_exp.state is PbuWatchState.EXPIRED_24H
    assert ep_exp.realized_r == D("1.480")
    assert ep_exp.partial_t1_armed is True
    assert ep_exp.partial_t1_be_simulated_r == D("1.230")

    # Path 5: SQLite round-trip + legacy JSON payload missing partial_t1_* keys
    db = tmp_path / "partial_t1.sqlite3"
    store = PostBlowoffUnwindWatchStore(db)
    store.save_cycle(
        {"cycle_id": "c1", "evaluated_at": T0.isoformat()},
        [ep_giveback, ep_runner, ep_stop, ep_exp],
    )
    loaded = store.get_episode("t1-ep-giveback") or store.get_episode("t1-ep-base")
    assert loaded is not None
    assert loaded.partial_t1_armed is True
    assert loaded.partial_t1_be_simulated_r == D("0.490")

    # Simulate legacy SQLite row without partial_t1_* keys
    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT payload FROM pbu_shadow_episodes WHERE episode_id = ?",
            ("t1-ep-stop",),
        ).fetchone()
        assert row is not None
        legacy_obj = json.loads(row[0])
        legacy_obj.pop("partial_t1_armed", None)
        legacy_obj.pop("partial_t1_be_simulated_r", None)
        legacy_obj.pop("partial_t1_075r_armed", None)
        legacy_obj.pop("partial_t1_075r_be_simulated_r", None)
        legacy_obj.pop("conviction_score_raw", None)
        conn.execute(
            "UPDATE pbu_shadow_episodes SET payload = ? WHERE episode_id = ?",
            (json.dumps(legacy_obj), "t1-ep-stop"),
        )
        conn.commit()
    finally:
        conn.close()
    legacy_loaded = store.get_episode("t1-ep-stop")
    assert legacy_loaded is not None
    assert legacy_loaded.partial_t1_armed is False
    assert legacy_loaded.partial_t1_be_simulated_r is None
    assert legacy_loaded.partial_t1_075r_armed is False
    assert legacy_loaded.partial_t1_075r_be_simulated_r is None
    assert legacy_loaded.conviction_score_raw is None

    # Path 6 (M1): 33% off @ +0.75R + BE catches 0.80R giveback that 1.0R partial misses!
    # Bar 0 drops to 0.9200 (+0.80R >= 0.75R, < 1.0R); Bar 1 stops at 1.1000.
    # 0.75R leg net R = 0.75 - 0.02 = +0.730R; BE rest = 0.000R -> 0.33 * 0.730 = +0.241R!
    ep_075_giveback = advance_pbu_episode(
        replace(base_ep, episode_id="t1-075-giveback"),
        now=T0 + timedelta(hours=2),
        quote=_quote("T1USDT", "1.1000", now=T0 + timedelta(hours=2)),
        closed_1h_bars=[
            _bar(0, high="1.0100", low="0.9200", close="0.9400"),
            _bar(1, high="1.1100", low="0.9300", close="1.1000"),
        ],
    )
    assert ep_075_giveback.state is PbuWatchState.STOP_BREACHED
    assert ep_075_giveback.realized_r == D("-1.020")
    assert ep_075_giveback.be_simulated_r == D("0.000")
    assert ep_075_giveback.partial_t1_armed is False
    assert ep_075_giveback.partial_t1_be_simulated_r == D("-1.020")
    assert ep_075_giveback.partial_t1_075r_armed is True
    assert ep_075_giveback.partial_t1_075r_be_simulated_r == D("0.241")

    # Path 7 (M1): 33% @ 0.75R + 67% @ 2.0R target -> 0.33 * 0.730 + 0.67 * 1.980 = +1.568R!
    ep_075_runner = advance_pbu_episode(
        replace(base_ep, episode_id="t1-075-runner"),
        now=T0 + timedelta(hours=2),
        quote=_quote("T1USDT", "0.8000", now=T0 + timedelta(hours=2)),
        closed_1h_bars=[
            _bar(0, high="1.0100", low="0.9200", close="0.9300"),
            _bar(1, high="0.9500", low="0.7900", close="0.8000"),
        ],
    )
    assert ep_075_runner.state is PbuWatchState.TARGET_REACHED
    assert ep_075_runner.partial_t1_075r_armed is True
    assert ep_075_runner.partial_t1_075r_be_simulated_r == D("1.568")


def test_pbu_summary_by_quality_overlays_and_graduation_readiness() -> None:
    """Verify by_quality.tier_a_blowoff, be_075r / partial50_t1_be overlays, and graduation_readiness gate."""
    from algotrader.domain.post_blowoff_unwind_watch import (
        PBU_CONVICTION_SCORE_RAW_MAX,
        PbuWatchEpisode,
        compute_pbu_conviction_score_raw,
        is_pbu_tier_a_blowoff,
        is_pbu_tier_b_blowoff,
        summarize_pbu_episodes,
    )

    def _ep(
        idx: int,
        *,
        tier: str = "tier_a",
        pump: str = "45.0",
        rel6h: str | None = "-2.0",
        realized_r: str = "1.500",
        be_r: str = "1.500",
        t1_r: str = "1.250",
        t1_075_r: str | None = "1.350",
        state: PbuWatchState = PbuWatchState.EXPIRED_24H,
    ) -> PbuWatchEpisode:
        return PbuWatchEpisode(
            episode_id=f"sum-{idx}",
            symbol=f"S{idx}USDT",
            base_asset=f"S{idx}",
            state=state,
            enrolled_at=T0,
            expires_at=T0 + timedelta(hours=24),
            updated_at=T0 + timedelta(hours=24),
            entry_price=D("1.0"),
            stop_price=D("1.1"),
            target_price=D("0.8"),
            atr_1h=D("0.03"),
            risk_fraction=D("0.11"),
            range_48h_pct=D("40.0"),
            drawdown_from_peak_pct=D("-20.0"),
            pos_in_range_48h=D("0.25"),
            quote_volume_24h=D("50000000"),
            latest_price=D("0.85"),
            track=PbuTrack.HTF_DOWNTREND_FAILED_RETEST,
            hours_since_peak=12,
            rsi_1h=D("36.0"),
            conviction_tier=tier,
            pre_peak_pump_pct=D(pump),
            rel_ret_6h_vs_btc=D(rel6h) if rel6h is not None else None,
            be_stop_armed=D(be_r) >= D("0"),
            be_simulated_r=D(be_r),
            partial_t1_armed=D(t1_r) > D("0"),
            partial_t1_be_simulated_r=D(t1_r),
            partial_t1_075r_armed=t1_075_r is not None and D(t1_075_r) > D("0"),
            partial_t1_075r_be_simulated_r=D(t1_075_r) if t1_075_r is not None else None,
            resolved_at=T0 + timedelta(hours=24),
            resolved_price=D("0.85"),
            resolved_return_pct=D("15.0") if D(realized_r) > D("0") else D("-10.0"),
            realized_r=D(realized_r),
        )

    # Raw 0..115 conviction score verification (explicitly unclamped, max 115)
    assert PBU_CONVICTION_SCORE_RAW_MAX == 115
    assert compute_pbu_conviction_score_raw(_ep(99, tier="tier_a", pump="45.0", rel6h="-2.0")) == 115
    assert is_pbu_tier_b_blowoff(_ep(98, tier="tier_b", pump="45.0", rel6h="-1.0")) is True

    # Cohort membership checks (including verified RS6 requirement — missing RS6 must fail!)
    assert is_pbu_tier_a_blowoff(_ep(0, tier="tier_a", pump="25.0", rel6h="-1.0")) is True
    assert is_pbu_tier_a_blowoff(_ep(1, tier="tier_b", pump="45.0", rel6h="-1.0")) is False
    assert is_pbu_tier_a_blowoff(_ep(2, tier="tier_a", pump="15.0", rel6h="-1.0")) is False
    assert is_pbu_tier_a_blowoff(_ep(3, tier="tier_a", pump="45.0", rel6h="3.5")) is False
    assert is_pbu_tier_a_blowoff(_ep(4, tier="tier_a", pump="45.0", rel6h=None)) is False

    # Small sample (n=3 tier_a_blowoff + 1 other) -> collecting_sample, overlays computed accurately
    small = [
        _ep(1, realized_r="-1.020", be_r="0.000", t1_r="0.490", state=PbuWatchState.STOP_BREACHED),
        _ep(2, realized_r="1.980", be_r="1.980", t1_r="1.480", state=PbuWatchState.TARGET_REACHED),
        _ep(3, realized_r="-1.020", be_r="-1.020", t1_r="-1.020", state=PbuWatchState.STOP_BREACHED),
        _ep(4, tier="tier_b", realized_r="-1.020", be_r="-1.020", t1_r="-1.020", state=PbuWatchState.STOP_BREACHED),
    ]
    s_small = summarize_pbu_episodes(small)
    q = s_small["by_quality"]["tier_a_blowoff"]
    assert q["measured_count"] == 3
    assert q["paired_exits"]["paired_measured_count"] == 3
    assert q["be_075r"]["breakeven_resolved"] == 1
    assert q["be_075r"]["profit_factor"] == round(1.980 / 1.020, 3)
    assert q["partial50_t1_be"]["positive_resolved"] == 2
    assert q["partial50_t1_be"]["positive_rate_pct"] == 66.7
    assert q["partial50_t1_be"]["profit_factor"] == round((0.490 + 1.480) / 1.020, 3)
    assert s_small["graduation_readiness"]["cohort"] == "unified_blowoff"
    assert s_small["graduation_readiness"]["status"] == "collecting_sample"
    assert s_small["graduation_readiness"]["remaining_for_sample"] == 26
    assert s_small["graduation_readiness"]["paired_measured_count"] == 4
    assert s_small["graduation_readiness"]["remaining_for_paired_sample"] == 26
    assert s_small["graduation_readiness"]["baseline_eligible"] is False
    assert s_small["graduation_readiness"]["exit_comparison_ready"] is False
    assert s_small["graduation_readiness"]["ready_for_dedicated_radar_arm"] is False

    # Audit regression 1: 30 valid baseline episodes with ZERO partial_t1 outcomes cannot flip ready!
    unpaired_30 = [
        replace(_ep(i, realized_r="1.500", be_r="1.500", t1_r="1.250"), partial_t1_be_simulated_r=None)
        for i in range(22)
    ] + [
        replace(
            _ep(100 + i, realized_r="-1.000", be_r="-1.000", t1_r="-1.000", state=PbuWatchState.STOP_BREACHED),
            partial_t1_be_simulated_r=None,
        )
        for i in range(8)
    ]
    s_unpaired = summarize_pbu_episodes(unpaired_30)
    assert s_unpaired["graduation_readiness"]["baseline_eligible"] is True
    assert s_unpaired["graduation_readiness"]["exit_comparison_ready"] is False
    assert s_unpaired["graduation_readiness"]["paired_measured_count"] == 0
    assert s_unpaired["graduation_readiness"]["remaining_for_paired_sample"] == 30
    assert s_unpaired["graduation_readiness"]["ready_for_dedicated_radar_arm"] is False
    assert s_unpaired["graduation_readiness"]["status"] == "collecting_paired_exit_sample"

    # Audit regression 2: undefined PF (0 losses -> pf is None) cannot flip baseline_eligible!
    no_loss_30 = [_ep(i, realized_r="1.500", be_r="1.500", t1_r="1.250") for i in range(30)]
    s_no_loss = summarize_pbu_episodes(no_loss_30)
    assert s_no_loss["graduation_readiness"]["baseline_profit_factor"] is None
    assert s_no_loss["graduation_readiness"]["baseline_eligible"] is False
    assert s_no_loss["graduation_readiness"]["ready_for_dedicated_radar_arm"] is False

    # Sufficient paired sample (n=30 identical episode IDs: 22 wins @ +1.5R, 8 stops @ -1.0R -> 73.3% WR, PF 4.125)
    ready_eps = [
        _ep(i, realized_r="1.500", be_r="1.500", t1_r="1.250") for i in range(22)
    ] + [
        _ep(100 + i, realized_r="-1.000", be_r="-1.000", t1_r="-1.000", state=PbuWatchState.STOP_BREACHED)
        for i in range(8)
    ]
    s_ready = summarize_pbu_episodes(ready_eps)
    assert s_ready["graduation_readiness"]["measured_count"] == 30
    assert s_ready["graduation_readiness"]["paired_measured_count"] == 30
    assert s_ready["graduation_readiness"]["remaining_for_sample"] == 0
    assert s_ready["graduation_readiness"]["remaining_for_paired_sample"] == 0
    assert s_ready["graduation_readiness"]["baseline_eligible"] is True
    assert s_ready["graduation_readiness"]["exit_comparison_ready"] is True
    assert s_ready["graduation_readiness"]["ready_for_dedicated_radar_arm"] is True
    assert s_ready["graduation_readiness"]["status"] == "ready_for_flag_review"
    assert "partial33_t1_075r_be" in s_ready["graduation_readiness"]["paired_exits"]
    assert "score_ge_75_raw" in s_ready["by_quality"]
    assert "tier_b_blowoff" in s_ready["by_quality"]

    # Missing 4th arm (partial_t1_075r_be_simulated_r=None) also prevents exit_comparison_ready!
    missing_4th = [replace(ep, partial_t1_075r_be_simulated_r=None) for ep in ready_eps]
    s_m4 = summarize_pbu_episodes(missing_4th)
    assert s_m4["graduation_readiness"]["baseline_eligible"] is True
    assert s_m4["graduation_readiness"]["exit_comparison_ready"] is False
    assert s_m4["graduation_readiness"]["paired_measured_count"] == 0
    assert s_m4["graduation_readiness"]["ready_for_dedicated_radar_arm"] is False


@pytest.mark.asyncio
async def test_pbu_slot_reservation_and_enrollment_derivatives_telemetry(tmp_path: Path) -> None:
    """Verify 8/20 non-priority admission cap (no eviction of existing active) & bounded enrollment derivatives."""
    from dataclasses import replace as dc_replace

    from algotrader.domain.models import DerivativesSnapshot
    from algotrader.domain.post_blowoff_unwind_watch import PbuWatchEpisode

    db = tmp_path / "slot_deriv.sqlite3"
    store = PostBlowoffUnwindWatchStore(db)
    policy = PbuWatchPolicy(
        max_active_watches=20,
        non_priority_max_active_watches=8,
        enforce_prior_blowoff_pump_enrollment=False,
    )
    svc = PostBlowoffUnwindWatchService(
        store,
        Settings(_env_file=None, state_db_path=db, post_blowoff_unwind_watch_enabled=True),  # type: ignore[call-arg]
        policy=policy,
    )

    # Pre-seed 10 existing active TIER B episodes (above the 8 cap -> must NOT be evicted!)
    seeded = [
        PbuWatchEpisode(
            episode_id=f"seed-tb-{i}",
            symbol=f"OLD{i}USDT",
            base_asset=f"OLD{i}",
            state=PbuWatchState.WATCHING,
            enrolled_at=T0 - timedelta(hours=2),
            expires_at=T0 + timedelta(hours=22),
            updated_at=T0 - timedelta(hours=1),
            entry_price=D("1.0000"),
            stop_price=D("1.1000"),
            target_price=D("0.8000"),
            atr_1h=D("0.03"),
            risk_fraction=D("0.10"),
            range_48h_pct=D("40.0"),
            drawdown_from_peak_pct=D("-20.0"),
            pos_in_range_48h=D("0.25"),
            quote_volume_24h=D("50000000"),
            latest_price=D("1.0000"),
            track=PbuTrack.HTF_DOWNTREND_FAILED_RETEST,
            conviction_tier="tier_b",
            pre_peak_pump_pct=D("12.0"),
            rel_ret_6h_vs_btc=D("1.0"),
        )
        for i in range(10)
    ]
    store.save_cycle({"cycle_id": "seed", "evaluated_at": (T0 - timedelta(hours=1)).isoformat()}, seeded)

    flat_active_bars = _custom_series_candles(
        T0, [(1.0, 1.02, 0.98, 1.0) for _ in range(90)]
    )
    btc_bars = _custom_series_candles(
        T0,
        [
            (
                60000.0 + max(0, i - 82) * 1000.0,
                60200.0 + max(0, i - 82) * 1000.0,
                59900.0 + max(0, i - 82) * 1000.0,
                60000.0 + max(0, i - 82) * 1000.0,
            )
            for i in range(90)
        ],
    )
    # New Priority TIER A Blow-Off candidate (high pump >=20%, volume decay <= 0.70, < EMA80, RS6 < +3pp)
    raw_ta = _blowoff_unwind_candles(T0, peak=1.90, low_base=1.00, final_close=1.12, bars_count=90)
    ta_bars = [
        dc_replace(bar, volume=D("2000000")) if 63 <= idx <= 66 else bar
        for idx, bar in enumerate(raw_ta)
    ]
    # New Non-Priority low-pump candidate (< 20% prior pump under broad policy -> non-priority)
    tb_bars = _blowoff_unwind_candles(T0, peak=1.10, low_base=1.00, final_close=0.82, bars_count=90)

    insts = [_inst("BTCUSDT"), _inst("NEWB1USDT"), _inst("NEWA1USDT")] + [
        _inst(f"OLD{i}USDT") for i in range(10)
    ]
    quotes = [
        _quote("BTCUSDT", "61800.0", now=T0, vol_24h="5000000000", chg_24h="0.5"),
        _quote("NEWB1USDT", "1.1200", now=T0, vol_24h="45000000", chg_24h="-22.0"),
        _quote("NEWA1USDT", "1.1200", now=T0, vol_24h="45000000", chg_24h="-20.0"),
    ] + [_quote(f"OLD{i}USDT", "1.0000", now=T0, vol_24h="45000000", chg_24h="-5.0") for i in range(10)]
    candles_map: dict[str, list[Candle]] = {
        "BTCUSDT": btc_bars,
        "NEWB1USDT": tb_bars,
        "NEWA1USDT": ta_bars,
        **{f"OLD{i}USDT": flat_active_bars for i in range(10)},
    }
    market = _FakePbuMarket(insts, quotes, candles_map)

    class _FakeDerivPort:
        def __init__(self, fail: bool = False) -> None:
            self.fail = fail
            self.calls: list[str] = []

        async def derivatives_snapshot(self, instrument: Instrument) -> DerivativesSnapshot:
            self.calls.append(instrument.id.symbol)
            if self.fail:
                raise RuntimeError("boom")
            return DerivativesSnapshot(
                funding_rate=D("-0.00045"),
                basis_rate=D("-0.0012"),
                open_interest=D("15000000"),
                open_interest_change_1h=D("0.015"),
                open_interest_change_4h=D("0.042"),
                open_interest_change_24h=D("0.18"),
                taker_buy_sell_ratio=D("0.88"),
                taker_buy_sell_ratio_4h=D("0.94"),
                bid_depth_notional=D("50000"),
                ask_depth_notional=D("48000"),
                observed_at=T0,
                component_observed_at={"premium": T0, "open_interest": T0, "depth": T0, "depth_event": T0},
            )

    deriv_port = _FakeDerivPort()
    cyc = await svc.run_cycle(market, evaluated_at=T0, derivatives_port=deriv_port)

    # All 10 existing active TIER B episodes remain intact (never evicted) + NEWA1USDT admitted into reserved slot!
    assert cyc["active_count"] == 11
    assert cyc["active_priority_count"] == 1
    assert cyc["active_non_priority_count"] == 10
    assert cyc["enrolled_count"] == 1
    assert cyc["enrolled_by_priority"] == {"tier_a_blowoff": 1}
    # NEWB1USDT blocked by non-priority reservation with symbol telemetry
    assert cyc["rejection_counts"].get("capacity_reserved_non_priority") == 1
    assert cyc["capacity_blocked_count"] == 1
    assert cyc["capacity_blocked_candidates"][0]["symbol"] == "NEWB1USDT"
    assert cyc["capacity_blocked_candidates"][0]["reason"] == "capacity_reserved_non_priority"
    # Enrollment derivatives captured & persisted cleanly on NEWA1USDT
    assert cyc["enrollment_derivatives_captured"] == 1
    assert deriv_port.calls == ["NEWA1USDT"]
    active_by_sym = {ep.symbol: ep for ep in store.active_episodes()}
    assert "NEWA1USDT" in active_by_sym
    ed = active_by_sym["NEWA1USDT"].enrollment_derivatives
    assert ed is not None
    assert ed.funding_rate == D("-0.00045")
    assert ed.open_interest_change_4h == D("0.042")
    assert ed.taker_buy_sell_ratio_1h == D("0.88")
    assert ed.ratio_metric_name == "binance_taker_buy_sell_ratio_1h_4h"
    assert ed.missing_reason is None

    # Error resilience: failing derivatives_port never blocks enrollment and records missing_reason
    db2 = tmp_path / "slot_deriv_err.sqlite3"
    store2 = PostBlowoffUnwindWatchStore(db2)
    svc2 = PostBlowoffUnwindWatchService(
        store2,
        Settings(
            _env_file=None,
            state_db_path=db2,
            post_blowoff_unwind_watch_enabled=True,
            pbu_v5_high_conviction_htf_enabled=False,
        ),  # type: ignore[call-arg]
    )
    cyc2 = await svc2.run_cycle(
        _FakePbuMarket([_inst("BTCUSDT"), _inst("NEWA1USDT")], quotes[:1] + quotes[2:3], {"BTCUSDT": btc_bars, "NEWA1USDT": ta_bars}),
        evaluated_at=T0,
        derivatives_port=_FakeDerivPort(fail=True),
    )
    assert cyc2["enrolled_count"] == 1
    ep2 = store2.active_episodes()[0]
    assert ep2.enrollment_derivatives is not None
    assert ep2.enrollment_derivatives.missing_reason == "fetch_error:RuntimeError"


@pytest.mark.asyncio
async def test_pbu_enrollment_derivatives_parallel_shared_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify up to 4 enrollment derivatives run concurrently under a single shared wall-clock cap."""
    import asyncio
    from dataclasses import replace as dc_replace

    from algotrader.application import post_blowoff_unwind_watch as pbu_app
    from algotrader.domain.models import DerivativesSnapshot

    monkeypatch.setattr(pbu_app, "ENROLLMENT_DERIVATIVES_SHARED_TIMEOUT_SECONDS", 0.30)

    db = tmp_path / "parallel_deriv.sqlite3"
    store = PostBlowoffUnwindWatchStore(db)
    svc = PostBlowoffUnwindWatchService(
        store,
        Settings(
            _env_file=None,
            state_db_path=db,
            post_blowoff_unwind_watch_enabled=True,
            pbu_v5_high_conviction_htf_enabled=False,
        ),  # type: ignore[call-arg]
    )
    btc_bars = _custom_series_candles(
        T0,
        [
            (
                60000.0 + max(0, i - 82) * 1000.0,
                60200.0 + max(0, i - 82) * 1000.0,
                59900.0 + max(0, i - 82) * 1000.0,
                60000.0 + max(0, i - 82) * 1000.0,
            )
            for i in range(90)
        ],
    )
    raw_ta = _blowoff_unwind_candles(T0, peak=1.90, low_base=1.00, final_close=1.12, bars_count=90)
    ta_bars = [
        dc_replace(bar, volume=D("2000000")) if 63 <= idx <= 66 else bar
        for idx, bar in enumerate(raw_ta)
    ]
    syms = ["FAST1USDT", "FAST2USDT", "FAST3USDT", "SLOW4USDT"]
    insts = [_inst("BTCUSDT")] + [_inst(s) for s in syms]
    quotes = [_quote("BTCUSDT", "61800.0", now=T0, vol_24h="5000000000", chg_24h="0.5")] + [
        _quote(s, "1.1200", now=T0, vol_24h="45000000", chg_24h="-20.0") for s in syms
    ]
    market = _FakePbuMarket(insts, quotes, {"BTCUSDT": btc_bars, **{s: ta_bars for s in syms}})

    class _MixedLatencyDerivPort:
        async def derivatives_snapshot(self, instrument: Instrument) -> DerivativesSnapshot:
            if instrument.id.symbol == "SLOW4USDT":
                await asyncio.sleep(2.0)
            else:
                await asyncio.sleep(0.12)
            return DerivativesSnapshot(
                funding_rate=D("-0.0001"),
                basis_rate=D("0"),
                open_interest=D("1000000"),
                open_interest_change_1h=D("0.01"),
                open_interest_change_4h=D("0.02"),
                open_interest_change_24h=D("0.05"),
                taker_buy_sell_ratio=D("0.92"),
                taker_buy_sell_ratio_4h=D("0.95"),
                bid_depth_notional=D("50000"),
                ask_depth_notional=D("50000"),
                observed_at=T0,
                component_observed_at={"premium": T0, "open_interest": T0, "depth": T0, "depth_event": T0},
            )

    t_start = time.perf_counter()
    cyc = await svc.run_cycle(market, evaluated_at=T0, derivatives_port=_MixedLatencyDerivPort())
    elapsed = time.perf_counter() - t_start

    # Must finish near the 0.30s shared cap (never waiting 2.0s or 4x serial!).
    assert elapsed < 0.75
    assert cyc["enrolled_count"] == 4
    by_sym = {ep.symbol: ep for ep in store.active_episodes()}
    for fast_sym in ("FAST1USDT", "FAST2USDT", "FAST3USDT"):
        ed = by_sym[fast_sym].enrollment_derivatives
        assert ed is not None and ed.missing_reason is None and ed.funding_rate == D("-0.0001")
    slow_ed = by_sym["SLOW4USDT"].enrollment_derivatives
    assert slow_ed is not None and slow_ed.missing_reason == "shared_timeout_exceeded"


def test_f2_stage0_protected_fresh_gainers_reference_load_and_quiet_scan() -> None:
    from algotrader.domain.post_blowoff_unwind_watch import plan_pbu_stage0_instruments

    policy = PbuWatchPolicy(max_candidates_per_cycle=40, stage0_fresh_gainer_reserve=6)
    pins = [f"PIN{i}USDT" for i in range(18)]
    handoffs = [f"HO{i}USDT" for i in range(30)]
    fresh_gainers = [f"FG{i}USDT" for i in range(10)]
    losers = [f"LS{i}USDT" for i in range(50)]

    insts = [_inst(s, s.removesuffix("USDT")) for s in (*pins, *handoffs, *fresh_gainers, *losers)]
    quotes: dict[str, Quote] = {}
    for s in pins:
        quotes[s] = _quote(s, "1.0", now=T0, vol_24h="50000000", chg_24h="-5")
    for idx, s in enumerate(handoffs):
        quotes[s] = _quote(s, "1.0", now=T0, vol_24h="60000000", chg_24h=str(5 - idx * 0.2))
    for idx, s in enumerate(fresh_gainers):
        quotes[s] = _quote(s, "1.0", now=T0, vol_24h="70000000", chg_24h=str(30 - idx))
    for idx, s in enumerate(losers):
        quotes[s] = _quote(s, "1.0", now=T0, vol_24h="80000000", chg_24h=str(-25 + idx * 0.2))

    # Reference load: 18 pins / 16 handoffs / 6 fresh gainers / 0 losers.
    plan = plan_pbu_stage0_instruments(
        insts, quotes, policy, now=T0, pinned_symbols=pins, handoff_symbols=handoffs
    )
    assert plan.active_refresh_count == 18
    assert plan.fresh_budget == 22
    assert plan.handoffs_eligible == 30
    assert plan.handoffs_selected == 16
    assert plan.handoffs_deferred == 14
    assert plan.fresh_gainers_eligible == 10
    assert plan.fresh_gainers_selected == 6
    assert plan.fresh_gainers_deferred == 4
    assert plan.fallback_losers_selected == 0
    assert len(plan.instruments) == 40

    # Quiet scan: zero handoffs & zero fresh gainers legitimately reports 0 and fills with losers.
    quiet_insts = [_inst(s, s.removesuffix("USDT")) for s in (*pins[:3], *losers)]
    quiet_quotes = {s: quotes[s] for s in (*pins[:3], *losers)}
    quiet_plan = plan_pbu_stage0_instruments(
        quiet_insts, quiet_quotes, policy, now=T0, pinned_symbols=pins[:3], handoff_symbols=()
    )
    assert quiet_plan.handoffs_eligible == 0 and quiet_plan.handoffs_selected == 0
    assert quiet_plan.fresh_gainers_eligible == 0 and quiet_plan.fresh_gainers_selected == 0
    assert quiet_plan.fallback_losers_selected == policy.stage0_loser_slots
    assert len(quiet_plan.instruments) == 40


@pytest.mark.asyncio
async def test_f2_stage0_charges_illiquid_active_refreshes_and_preserves_fresh_reserve_in_final_fetch(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "f2_illiquid_pin.sqlite3"
    store = PostBlowoffUnwindWatchStore(db_path)
    tg_store = TopGainerShortWatchStore(db_path)
    policy = PbuWatchPolicy(max_candidates_per_cycle=8, stage0_fresh_gainer_reserve=2)

    # Seed 2 active PBU episodes: 1 liquid ("ACTLIQUSDT") and 1 illiquid ("ACTILLIQUSDT" < $20M vol).
    seed_bars = _blowoff_unwind_candles(T0 - timedelta(hours=2), peak=1.90, low_base=1.00, final_close=1.12, bars_count=90)
    for sym in ("ACTLIQUSDT", "ACTILLIQUSDT"):
        ev = evaluate_pbu_candidate(
            sym,
            seed_bars,
            now=T0 - timedelta(hours=2),
            quote=_quote(sym, "1.1200", now=T0 - timedelta(hours=2), vol_24h="50000000", chg_24h="-10"),
            tick_size=D("0.0001"),
            policy=policy,
            market_breadth_24h_pct=D("40.0"),
        )
        assert ev.qualified
        ep = create_pbu_episode(
            symbol=sym,
            base_asset=sym.removesuffix("USDT"),
            evaluation=ev,
            now=T0 - timedelta(hours=2),
            policy=policy,
        )
        store.save_cycle({"cycle_id": f"seed-{sym}", "evaluated_at": (T0 - timedelta(hours=2)).isoformat(), "status": "ok"}, [ep])

    # Seed 6 TopGainerShortWatch handoffs (more than remaining budget).
    tg_eps = [
        TopGainerWatchEpisode(
            episode_id=f"tg-{i}",
            symbol=f"HO{i}USDT",
            base_asset=f"HO{i}",
            state=TopGainerWatchState.WATCHING,
            enrolled_at=T0 - timedelta(hours=4),
            updated_at=T0 - timedelta(hours=1),
            anchor_price=D("1.0"),
            anchor_24h_pct=D("15"),
            peak_price=D("1.5"),
            peak_24h_pct=D(str(50 - i * 5)),
            latest_price=D("1.1"),
            latest_24h_pct=D("4"),
        )
        for i in range(6)
    ]
    tg_store.save_cycle({"cycle_id": "tg-seed", "evaluated_at": T0.isoformat(), "status": "ok"}, tg_eps)

    fresh_syms = ["FG1USDT", "FG2USDT", "FG3USDT"]
    insts = [_inst("BTCUSDT"), _inst("ACTLIQUSDT", "ACTLIQ"), _inst("ACTILLIQUSDT", "ACTILLIQ")]
    insts += [_inst(f"HO{i}USDT", f"HO{i}") for i in range(6)]
    insts += [_inst(s, s.removesuffix("USDT")) for s in fresh_syms]

    quotes = [
        _quote("BTCUSDT", "61800", now=T0, vol_24h="5000000000", chg_24h="0.5"),
        _quote("ACTLIQUSDT", "1.1000", now=T0, vol_24h="45000000", chg_24h="-5"),
        # Fails fresh-admission $20M volume floor, YET still occupies an active refresh fetch!
        _quote("ACTILLIQUSDT", "1.1000", now=T0, vol_24h="2000000", chg_24h="-5"),
        *[_quote(f"HO{i}USDT", "1.1000", now=T0, vol_24h="45000000", chg_24h="3") for i in range(6)],
        *[_quote(s, "1.1000", now=T0, vol_24h="45000000", chg_24h="28") for s in fresh_syms],
    ]
    bars_map = {inst.id.symbol: seed_bars[:30] for inst in insts}
    market = _FakePbuMarket(insts, quotes, bars_map)

    fetched_1h: list[str] = []
    orig_candles = market.candles

    async def _tracking_candles(instrument: Instrument, interval: str, limit: int = 100) -> list[Candle]:
        if interval == "1h":
            fetched_1h.append(instrument.id.symbol)
        return await orig_candles(instrument, interval, limit)

    market.candles = _tracking_candles  # type: ignore[method-assign]

    settings = Settings(state_db_path=db_path, post_blowoff_unwind_watch_enabled=True)
    svc = PostBlowoffUnwindWatchService(store, settings, policy=policy, top_gainer_store=tg_store)
    cyc = await svc.run_cycle(market, evaluated_at=T0)

    sel = cyc["stage0_selection"]
    # 2 active refreshes charged (including ACTILLIQUSDT) -> fresh_budget = 6 -> 4 handoffs + 2 protected fresh gainers.
    assert sel["active_refresh_count"] == 2
    assert sel["fresh_budget"] == 6
    assert sel["handoffs_eligible"] == 6
    assert sel["handoffs_selected"] == 4
    assert sel["handoffs_deferred"] == 2
    assert sel["fresh_gainers_eligible"] == 3
    assert sel["fresh_gainers_selected"] == 2
    assert sel["fresh_gainers_deferred"] == 1
    # Verify protected fresh gainers were ACTUALLY fetched (never trimmed by illiquid active refresh!).
    assert "ACTILLIQUSDT" in fetched_1h and "ACTLIQUSDT" in fetched_1h
    assert sum(1 for s in fresh_syms if s in fetched_1h) == 2
    assert len(fetched_1h) == 9  # 8 symbols + BTCUSDT (strictly <= max_candidates_per_cycle + 1)
    assert sel["total_1h_kline_calls"] == 9


@pytest.mark.asyncio
async def test_f3_prior_pump_challenger_logs_counterfactual_and_enforces_single_threshold_when_enabled(
    tmp_path: Path,
) -> None:
    from algotrader.domain.post_blowoff_unwind_watch import (
        PBU_ADMISSION_POLICY_BROAD,
        PBU_ADMISSION_POLICY_PUMP20,
        PBU_ADMISSION_POLICY_V42_UNIFIED,
    )

    # Low-pump bearish failed retest (~10% pre_peak_pump_pct < 20%) vs >= 20% blow-off.
    low_pump_bars = _blowoff_unwind_candles(T0, peak=1.10, low_base=1.00, final_close=0.82, bars_count=90)
    blowoff_bars = _blowoff_unwind_candles(T0, peak=1.90, low_base=1.00, final_close=1.12, bars_count=90)
    btc_bars = _blowoff_unwind_candles(T0, peak=62000.0, low_base=61000.0, final_close=61800.0, bars_count=90)

    # 1. Broad shadow challenger mode (enforce=False): admits both, logs counterfactual block & admission_policy_id.
    db_shadow = tmp_path / "f3_shadow.sqlite3"
    store_shadow = PostBlowoffUnwindWatchStore(db_shadow)
    settings_shadow = Settings(
        state_db_path=db_shadow,
        post_blowoff_unwind_watch_enabled=True,
        pbu_enforce_prior_pump_enrollment=False,
        pbu_enforce_rebound_veto_enrollment=False,
        pbu_v5_high_conviction_htf_enabled=False,
    )
    svc_shadow = PostBlowoffUnwindWatchService(store_shadow, settings_shadow)
    assert svc_shadow.policy.enforce_prior_blowoff_pump_enrollment is False
    assert svc_shadow.policy.admission_policy_id == PBU_ADMISSION_POLICY_BROAD

    market = _FakePbuMarket(
        [_inst("BTCUSDT"), _inst("LOWPUMPUSDT", "LOWPUMP"), _inst("BLOWOFFUSDT", "BLOWOFF")],
        [
            _quote("BTCUSDT", "61800", now=T0, vol_24h="5000000000", chg_24h="0.5"),
            _quote("LOWPUMPUSDT", "0.8200", now=T0, vol_24h="45000000", chg_24h="-18"),
            _quote("BLOWOFFUSDT", "1.1200", now=T0, vol_24h="45000000", chg_24h="-18"),
        ],
        {"BTCUSDT": btc_bars, "LOWPUMPUSDT": low_pump_bars, "BLOWOFFUSDT": blowoff_bars},
    )
    cyc_shadow = await svc_shadow.run_cycle(market, evaluated_at=T0)
    assert cyc_shadow["admission_policy_id"] == PBU_ADMISSION_POLICY_BROAD
    f3 = cyc_shadow["f3_prior_pump_challenger"]
    assert f3["enforced"] is False
    assert f3["threshold_pct"] == 20.0
    assert f3["would_admit_this_cycle"] == 1
    assert f3["would_block_count_this_cycle"] == 1
    assert f3["would_block_this_cycle"][0]["symbol"] == "LOWPUMPUSDT"
    snap_shadow = svc_shadow.snapshot()
    assert snap_shadow["summary"]["by_quality"]["prior_pump_ge_20"]["total_episodes"] == 1
    assert snap_shadow["summary"]["by_quality"]["prior_pump_lt_20"]["total_episodes"] == 1
    assert all(ep["admission_policy_id"] == PBU_ADMISSION_POLICY_BROAD for ep in snap_shadow["active"])

    # 2. v4.2 default enforced mode (enforce=True): rejects <20% new enrollments with no_prior_blowoff_pump_72h,
    #    admits >=20%, and tags v4.2 unified admission policy.
    db_enf = tmp_path / "f3_enforced.sqlite3"
    store_enf = PostBlowoffUnwindWatchStore(db_enf)
    settings_enf = Settings(
        state_db_path=db_enf,
        post_blowoff_unwind_watch_enabled=True,
        pbu_v5_high_conviction_htf_enabled=False,
    )
    svc_enf = PostBlowoffUnwindWatchService(store_enf, settings_enf)
    assert svc_enf.policy.enforce_prior_blowoff_pump_enrollment is True
    assert svc_enf.policy.enforce_rebound_veto_enrollment is True
    assert svc_enf.policy.admission_policy_id == PBU_ADMISSION_POLICY_V42_UNIFIED
    assert PbuWatchPolicy(enforce_rebound_veto_enrollment=False).admission_policy_id == PBU_ADMISSION_POLICY_PUMP20
    cyc_enf = await svc_enf.run_cycle(market, evaluated_at=T0)
    assert cyc_enf["enrolled_count"] == 1
    assert cyc_enf["rejection_counts"].get("no_prior_blowoff_pump_72h") == 1
    assert [ep.symbol for ep in store_enf.active_episodes()] == ["BLOWOFFUSDT"]
    assert store_enf.active_episodes()[0].admission_policy_id == PBU_ADMISSION_POLICY_V42_UNIFIED
