"""Adversarial vulnerability, fakeout, and integration tests for PBU v5.0 Unified Pre-Loser Engine."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from algotrader.adapters.external.models import MacroSentimentContext
from algotrader.application.pbu_short_handoff import PbuHandoffSignal
from algotrader.application.post_blowoff_unwind_watch import PostBlowoffUnwindWatchService
from algotrader.application.top_gainer_short_watch import TopGainerShortWatchService
from algotrader.config import Settings
from algotrader.domain.indicators import ema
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
    PBU_ADMISSION_POLICY_V50_PRELOSER,
    POLICY_VERSION,
    PbuFunnelStage,
    PbuTrack,
    PbuWatchPolicy,
    compute_pbu_mtf_rsi_gate_state,
    create_pbu_episode,
    evaluate_pbu_candidate,
    is_actionable_pbu_watchlist_stage,
    plan_pbu_stage0_instruments,
    summarize_pbu_episodes,
)
from algotrader.domain.top_gainer_short_watch import (
    TopGainerWatchEpisode,
    TopGainerWatchPolicy,
    TopGainerWatchState,
    advance_top_gainer_watch_episode,
    select_top_gainer_instruments,
)
from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore
from algotrader.infrastructure.top_gainer_short_watch import TopGainerShortWatchStore

D = Decimal
T0 = datetime(2026, 12, 25, 16, 0, tzinfo=UTC)


def _inst(symbol: str, base: str | None = None) -> Instrument:
    return Instrument(
        id=InstrumentId(Venue.BINANCE_USDM, symbol),
        base_asset=base or symbol.removesuffix("USDT"),
        quote_asset="USDT",
        asset_class=AssetClass.CRYPTO,
        market_kind=MarketKind.FUTURES,
        trading=True,
        price_tick=D("0.0001"),
        quantity_step=D("1"),
        min_quantity=D("1"),
        min_notional=D("5"),
    )


def _quote(
    symbol: str,
    price: str,
    *,
    now: datetime = T0,
    vol_24h: str = "45000000",
    chg_24h: str = "12.0",
) -> Quote:
    px = D(price)
    return Quote(
        instrument_id=InstrumentId(Venue.BINANCE_USDM, symbol),
        bid=px * D("0.9998"),
        ask=px * D("1.0002"),
        last=px,
        quote_volume_24h=D(vol_24h),
        price_change_pct_24h=D(chg_24h),
        observed_at=now,
        received_at=now,
        exchange_observed_at=now,
        book_observed_at=now,
        ticker_observed_at=now,
    )


def _v5_policy() -> PbuWatchPolicy:
    return PbuWatchPolicy(
        enforce_prior_blowoff_pump_enrollment=True,
        enforce_rebound_veto_enrollment=True,
        enforce_dead_cat_and_stale_peak_enrollment=True,
        require_btc_below_1h_ema20_htf=True,
        htf_max_volume_decay=D("0.60"),
        htf_min_drawdown_pct=D("-35.0"),
        require_mtf_macro_or_daily_ob_gate=True,
    )


def _pre_loser_candles(
    end_at: datetime,
    *,
    base: float = 1.00,
    peak: float = 1.85,
    hours_since_peak: int = 10,
    with_retest: bool = True,
    peak_volume: float = 4_000_000.0,
    recent_volume: float = 800_000.0,
    lh_high_mult: float = 0.90,
    macd_rising_fakeout: bool = False,
    dead_cat_open_72h: float | None = None,
    stale_high_98h: float | None = None,
    bars_count: int = 98,
) -> list[Candle]:
    """Construct a realistic 98h cooling top-gainer series (still green on 24h & EMA20 > EMA50).

    Bars:
      - Early base at `base` (with optional `dead_cat_open_72h` or `stale_high_98h` to test guards)
      - Explosive blow-off peaking at `peak` exactly `hours_since_peak` bars before end
      - Lower-high pullback below 1H EMA20 & Peak-AVWAP with EMA20 rolling over, STILL > EMA50
        and STILL positive over 24h (`ret_24h > 0`), so Phase 2 does not match and Phase 1 owns it.
    """
    assert bars_count >= 98
    peak_idx = bars_count - 1 - hours_since_peak
    bars: list[Candle] = []
    for i in range(bars_count):
        opened = end_at - timedelta(hours=bars_count - i)
        closed = opened + timedelta(hours=1) - timedelta(milliseconds=1)
        vol = 600_000.0

        if i < peak_idx - 14:
            # Flat base well below peak; optionally seed dead-cat or stale-peak traps.
            if dead_cat_open_72h is not None and i <= bars_count - 72:
                px = dead_cat_open_72h
            else:
                px = base
            hi = px * 1.01
            if stale_high_98h is not None and i == 4:
                hi = stale_high_98h
            o, h, lo, c = px, hi, px * 0.99, px
        elif i <= peak_idx:
            # Parabolic ramp from base -> peak with climax volume around the top.
            frac = (i - (peak_idx - 14)) / 14.0
            c = base + (peak - base) * (frac ** 1.35)
            prev_c = bars[-1].close if bars else D(str(base))
            o = float(prev_c)
            h = max(o, c) * (1.03 if i == peak_idx else 1.015)
            if i == peak_idx:
                h = peak
                c = peak * 0.96
            lo = min(o, c) * 0.985
            vol = peak_volume if abs(i - peak_idx) <= 2 else 1_500_000.0
        else:
            # Post-peak distribution/rollover (still well above base -> ret_24h > 0, EMA20 > EMA50).
            # Drop steadily from peak*0.92 down to ~peak*0.80 so EMA20 curls down and price < EMA20.
            steps_after = i - peak_idx
            total_after = max(1, (bars_count - 1) - peak_idx)
            frac = steps_after / total_after
            target_low_zone = peak * 0.80
            c = peak * 0.90 - (peak * 0.90 - target_low_zone) * frac
            o = float(bars[-1].close)
            h = max(o, c) * 1.01
            lo = min(o, c) * 0.99
            vol = recent_volume

        bars.append(
            Candle(
                opened_at=opened,
                closed_at=closed,
                open=D(f"{o:.4f}"),
                high=D(f"{h:.4f}"),
                low=D(f"{lo:.4f}"),
                close=D(f"{c:.4f}"),
                volume=D(f"{vol:.2f}"),
                quote_volume=D(f"{vol * c:.2f}"),
                closed=True,
            )
        )

    # Compute running EMA20 up to t-2 so we can craft an exact causal ordered green bounce + red rejection.
    closes_pre = [b.close for b in bars[:-2]]
    ema20_pre = float(ema(closes_pre, 20)[-1])
    if with_retest:
        # Bar t-2: green bounce touching contemporaneous 1H EMA20, capped by `lh_high_mult * peak`
        b_prev = bars[-2]
        retest_open = ema20_pre * 0.965
        retest_close = ema20_pre * 0.985
        retest_high = min(peak * lh_high_mult, max(ema20_pre * 1.005, retest_close * 1.005))
        if lh_high_mult > 0.95:
            # Explicitly force a high near peak to test LH <= -5% guard
            retest_high = peak * lh_high_mult
        bars[-2] = replace(
            b_prev,
            open=D(f"{retest_open:.4f}"),
            high=D(f"{retest_high:.4f}"),
            low=D(f"{retest_open * 0.99:.4f}"),
            close=D(f"{retest_close:.4f}"),
            volume=D(f"{recent_volume:.2f}"),
            quote_volume=D(f"{recent_volume * retest_close:.2f}"),
        )
        # Bar t-1: red rejection closing below bar t-2 close and below 1H EMA20 & Peak-AVWAP.
        if macd_rising_fakeout:
            # Make bar t-3 deep dip, bar t-2 strong rally, bar t-1 tiny red dip -> MACD hist turns UP!
            b_m3 = bars[-3]
            dip_c = ema20_pre * 0.84
            bars[-3] = replace(
                b_m3,
                open=D(f"{dip_c * 1.02:.4f}"),
                high=D(f"{dip_c * 1.03:.4f}"),
                low=D(f"{dip_c * 0.99:.4f}"),
                close=D(f"{dip_c:.4f}"),
            )
            rej_open = ema20_pre * 0.988
            rej_close = ema20_pre * 0.982
        else:
            rej_open = retest_close
            rej_close = ema20_pre * 0.940
        b_last = bars[-1]
        bars[-1] = replace(
            b_last,
            open=D(f"{rej_open:.4f}"),
            high=D(f"{max(rej_open, rej_close) * 1.005:.4f}"),
            low=D(f"{rej_close * 0.99:.4f}"),
            close=D(f"{rej_close:.4f}"),
            volume=D(f"{recent_volume:.2f}"),
            quote_volume=D(f"{recent_volume * rej_close:.2f}"),
        )
    else:
        # Still cooling below EMA20 without any green EMA20 touch yet -> should surface as EXHAUSTION_STAGING.
        for idx in (-3, -2, -1):
            b = bars[idx]
            c_px = ema20_pre * (0.94 - (idx + 3) * 0.01)
            o_px = c_px * 1.01
            bars[idx] = replace(
                b,
                open=D(f"{o_px:.4f}"),
                high=D(f"{o_px * 1.003:.4f}"),
                low=D(f"{c_px * 0.995:.4f}"),
                close=D(f"{c_px:.4f}"),
                volume=D(f"{recent_volume:.2f}"),
                quote_volume=D(f"{recent_volume * c_px:.2f}"),
            )

    return bars


def _htf_v5_candles(
    end_at: datetime,
    *,
    low_base: float = 1.00,
    peak: float = 2.00,
    final_close: float = 1.40,
    peak_volume: float = 4_000_000.0,
    recent_volume: float = 800_000.0,
    bars_count: int = 98,
    dead_cat_open_72h: float | None = None,
    stale_high_98h: float | None = None,
) -> list[Candle]:
    """Construct a clean 98h Phase-2 HTF bearish blow-off series (close < EMA20 < EMA50, ret24 < 0)."""
    from tests.test_post_blowoff_unwind_watch import _blowoff_unwind_candles

    raw = _blowoff_unwind_candles(
        end_at,
        peak=peak,
        low_base=low_base,
        final_close=final_close,
        bars_count=bars_count,
    )
    peak_idx = max(range(len(raw) - 48, len(raw)), key=lambda idx: raw[idx].high)
    out: list[Candle] = []
    for idx, bar in enumerate(raw):
        vol = peak_volume if abs(idx - peak_idx) <= 2 else recent_volume
        updated = replace(
            bar,
            volume=D(f"{vol:.2f}"),
            quote_volume=D(f"{vol * float(bar.close):.2f}"),
        )
        if dead_cat_open_72h is not None and idx == len(raw) - 72:
            o = D(f"{dead_cat_open_72h:.4f}")
            updated = replace(
                updated,
                open=o,
                high=max(o, updated.high),
                low=min(o, updated.low),
            )
        if stale_high_98h is not None and idx == 2:
            updated = replace(updated, high=D(f"{stale_high_98h:.4f}"))
        out.append(updated)
    return out


def _make_daily_bars(
    now: datetime,
    closes: list[float],
    *,
    include_forming: bool = False,
) -> list[Candle]:
    last_closed_end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    n = len(closes)
    bars: list[Candle] = []
    for i, c in enumerate(closes):
        closed_at = last_closed_end - timedelta(days=n - 1 - i)
        opened_at = closed_at - timedelta(days=1)
        px = D(f"{c:.4f}")
        bars.append(
            Candle(
                opened_at=opened_at,
                closed_at=closed_at,
                open=px,
                high=px * D("1.02"),
                low=px * D("0.98"),
                close=px,
                volume=D("100000"),
                closed=True,
            )
        )
    if include_forming:
        # Forming bar whose closed_at is in the future with huge spike -> must be ignored causally!
        spike = D(f"{closes[-1] * 3.0:.4f}")
        bars.append(
            Candle(
                opened_at=last_closed_end,
                closed_at=last_closed_end + timedelta(days=1),
                open=D(f"{closes[-1]:.4f}"),
                high=spike,
                low=D(f"{closes[-1]:.4f}"),
                close=spike,
                volume=D("500000"),
                closed=False,
            )
        )
    return bars


def _make_weekly_bars(now: datetime, closes: list[float]) -> list[Candle]:
    # Latest closed UTC weekly boundary (Monday 00:00 UTC <= now)
    days_since_monday = now.weekday()
    last_closed_end = (now - timedelta(days=days_since_monday)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    n = len(closes)
    bars: list[Candle] = []
    for i, c in enumerate(closes):
        closed_at = last_closed_end - timedelta(weeks=n - 1 - i)
        opened_at = closed_at - timedelta(weeks=1)
        px = D(f"{c:.4f}")
        bars.append(
            Candle(
                opened_at=opened_at,
                closed_at=closed_at,
                open=px,
                high=px * D("1.03"),
                low=px * D("0.97"),
                close=px,
                volume=D("500000"),
                closed=True,
            )
        )
    return bars


# ---------------------------------------------------------------------------
# 1 & 2. Phase-1 Pre-Loser Trend-Break: Right-Time Catch, Watchlist Staging & Bull-Flag Fakeouts
# ---------------------------------------------------------------------------


def test_v5_phase1_preloser_catches_cooling_gainer_before_24h_red_and_surfaces_on_watchlist() -> None:
    policy = _v5_policy()
    assert POLICY_VERSION == "pbu-shadow-watch-v5.0-unified-preloser"
    assert policy.admission_policy_id == PBU_ADMISSION_POLICY_V50_PRELOSER

    # Step A: Cooling top gainer broke 1H EMA20 & Peak-AVWAP, awaiting ordered EMA20 retest.
    bars_wait = _pre_loser_candles(T0, with_retest=False)
    ev_wait = evaluate_pbu_candidate(
        "PRELUSDT",
        bars_wait,
        now=T0,
        quote=_quote("PRELUSDT", str(bars_wait[-1].close), chg_24h="22.0"),
        tick_size=D("0.0001"),
        policy=policy,
        market_breadth_24h_pct=D("45.0"),
        btc_ret_6h_pct=D("0.0"),
    )
    assert ev_wait.qualified is False
    assert ev_wait.stage is PbuFunnelStage.EXHAUSTION_STAGING
    assert ev_wait.track is PbuTrack.PRE_LOSER_TREND_BREAK
    assert ev_wait.reason == "awaiting_ordered_ema20_retest"
    # Verify it passes the exact Watchlist UI eligibility helper (zero frontend changes needed!)
    stage_row = ev_wait.stage_summary_dict(base_asset="PREL", last_price=bars_wait[-1].close)
    assert is_actionable_pbu_watchlist_stage(stage_row) is True

    # Step B: Ordered green-bounce 1H EMA20 retest + red rejection + falling MACD -> CONFIRMED_SHORT
    # EVEN WHILE 24h return is still positive and EMA20 > EMA50!
    bars_go = _pre_loser_candles(T0, with_retest=True)
    ret_24h = (bars_go[-1].close / bars_go[-25].close - D("1")) * D("100")
    assert ret_24h > D("0"), f"expected pre-loser to still be green on 24h, got {ret_24h}"
    ev_go = evaluate_pbu_candidate(
        "PRELUSDT",
        bars_go,
        now=T0,
        quote=_quote("PRELUSDT", str(bars_go[-1].close), chg_24h="18.0"),
        tick_size=D("0.0001"),
        policy=policy,
        market_breadth_24h_pct=D("45.0"),
        btc_ret_6h_pct=D("0.0"),
    )
    assert ev_go.qualified is True, f"unexpected rejection: {ev_go.reason}"
    assert ev_go.track is PbuTrack.PRE_LOSER_TREND_BREAK
    assert ev_go.conviction_tier == "tier_a"
    assert ev_go.ema20_1h is not None and ev_go.ema50_1h is not None
    assert ev_go.ema20_1h > ev_go.ema50_1h  # Caught BEFORE EMA20 crossed below EMA50!
    assert ev_go.breakdown_trigger is not None

    # Verify PbuHandoffSignal rejection-basis parity on Phase-1 episodes
    ep = create_pbu_episode(
        symbol="PRELUSDT",
        base_asset="PREL",
        evaluation=ev_go,
        now=T0,
        policy=policy,
        entry_quote=_quote("PRELUSDT", str(bars_go[-1].close)),
    )
    sig = PbuHandoffSignal.from_episode(ep.as_dict(), entry_basis="rejection")
    assert sig is not None
    assert sig.symbol == "PRELUSDT"
    assert sig.entry_basis == "rejection"


def test_v5_phase1_blocks_bull_flag_fakeouts_high_volume_non_lh_and_rising_macd() -> None:
    policy = _v5_policy()

    # 1. Bull-flag continuation with still-elevated buyer volume (vol_decay > 0.45) -> must NOT fire Phase 1
    bars_high_vol = _pre_loser_candles(T0, peak_volume=1_500_000.0, recent_volume=1_200_000.0)
    ev_hv = evaluate_pbu_candidate(
        "FLAGUSDT",
        bars_high_vol,
        now=T0,
        quote=_quote("FLAGUSDT", str(bars_high_vol[-1].close)),
        tick_size=D("0.0001"),
        policy=policy,
        market_breadth_24h_pct=D("40.0"),
        btc_ret_6h_pct=D("0.0"),
    )
    assert ev_hv.qualified is False
    assert ev_hv.track is not PbuTrack.PRE_LOSER_TREND_BREAK

    # 2. Grinding near highs (4H high only -2% off peak, fails LH <= -5%) -> blocked!
    bars_no_lh = _pre_loser_candles(T0, lh_high_mult=0.98)
    ev_nolh = evaluate_pbu_candidate(
        "GRINDUSDT",
        bars_no_lh,
        now=T0,
        quote=_quote("GRINDUSDT", str(bars_no_lh[-1].close)),
        tick_size=D("0.0001"),
        policy=policy,
        market_breadth_24h_pct=D("40.0"),
        btc_ret_6h_pct=D("0.0"),
    )
    assert ev_nolh.qualified is False

    # 3. Bull-flag MACD turning UP at rejection -> blocked with pre_loser_macd_1h_not_falling!
    bars_macd_up = _pre_loser_candles(T0, macd_rising_fakeout=True)
    ev_macd = evaluate_pbu_candidate(
        "MACDUPUSDT",
        bars_macd_up,
        now=T0,
        quote=_quote("MACDUPUSDT", str(bars_macd_up[-1].close)),
        tick_size=D("0.0001"),
        policy=policy,
        market_breadth_24h_pct=D("40.0"),
        btc_ret_6h_pct=D("0.0"),
    )
    assert ev_macd.qualified is False
    assert ev_macd.reason == "pre_loser_macd_1h_not_falling"


# ---------------------------------------------------------------------------
# 3. >65% Market Rebound Carve-Out vs Fakeout Block
# ---------------------------------------------------------------------------


def test_v5_phase1_rebound_breadth_carveout_allows_50pct_bleeder_and_blocks_fakeouts() -> None:
    policy = _v5_policy()
    # +85% pump actively bleeding vs BTC (coin ret_6h is negative, BTC +2% -> rel6h << -2 pp)
    bars_big = _pre_loser_candles(T0, base=1.00, peak=1.85)
    ev_ok = evaluate_pbu_candidate(
        "BLEEDUSDT",
        bars_big,
        now=T0,
        quote=_quote("BLEEDUSDT", str(bars_big[-1].close)),
        tick_size=D("0.0001"),
        policy=policy,
        market_breadth_24h_pct=D("78.0"),  # > 65% broad market rebound!
        btc_ret_6h_pct=D("2.0"),
    )
    assert ev_ok.qualified is True
    assert ev_ok.track is PbuTrack.PRE_LOSER_TREND_BREAK

    # Same +85% pump when BTC crashed -15% so coin is actually OUTPERFORMING BTC (rel6h > -2 pp) -> BLOCKED!
    ev_strong = evaluate_pbu_candidate(
        "BLEEDUSDT",
        bars_big,
        now=T0,
        quote=_quote("BLEEDUSDT", str(bars_big[-1].close)),
        tick_size=D("0.0001"),
        policy=policy,
        market_breadth_24h_pct=D("78.0"),
        btc_ret_6h_pct=D("-15.0"),
    )
    assert ev_strong.qualified is False
    assert ev_strong.reason in ("broad_market_rally_guard", "rebound_veto_rel6h_above_3pp")

    # Smaller +44% pump (< 50% carve-out threshold) during >65% rebound -> BLOCKED by broad_market_rally_guard!
    bars_mid = _pre_loser_candles(T0, base=1.00, peak=1.44)
    ev_mid = evaluate_pbu_candidate(
        "MIDUSDT",
        bars_mid,
        now=T0,
        quote=_quote("MIDUSDT", str(bars_mid[-1].close)),
        tick_size=D("0.0001"),
        policy=policy,
        market_breadth_24h_pct=D("78.0"),
        btc_ret_6h_pct=D("2.0"),
    )
    assert ev_mid.qualified is False
    assert ev_mid.reason == "broad_market_rally_guard"


# ---------------------------------------------------------------------------
# 4 & 5. Dead-Cat / Stale-Peak / Support-Floor (CYS vs SKYAI) / Phase-2 BTC Guard
# ---------------------------------------------------------------------------


def test_v5_blocks_dead_cat_stale_peak_short_history_and_cys_support_floor_but_keeps_skyai() -> None:
    policy = _v5_policy()

    # 1. Dead-cat bounce: 72h open was 2.10, bounced from 1.00 to 1.85 (+85% low-to-peak, BUT -12% vs 72h open!)
    bars_dc = _pre_loser_candles(T0, base=1.00, peak=1.85, dead_cat_open_72h=2.10)
    ev_dc = evaluate_pbu_candidate(
        "EVAAUSDT",
        bars_dc,
        now=T0,
        quote=_quote("EVAAUSDT", str(bars_dc[-1].close)),
        tick_size=D("0.0001"),
        policy=policy,
        market_breadth_24h_pct=D("40.0"),
        btc_ret_6h_pct=D("0.0"),
    )
    assert ev_dc.qualified is False
    assert ev_dc.reason == "dead_cat_net_pump_72h_below_15pct"

    # 2. Stale peak (MIRA-style): 48h peak 1.85 is only 0.74x of 98h high 2.50 (< 0.90) -> BLOCKED!
    bars_stale = _pre_loser_candles(T0, base=1.00, peak=1.85, stale_high_98h=2.50)
    ev_stale = evaluate_pbu_candidate(
        "MIRAUSDT",
        bars_stale,
        now=T0,
        quote=_quote("MIRAUSDT", str(bars_stale[-1].close)),
        tick_size=D("0.0001"),
        policy=policy,
        market_breadth_24h_pct=D("40.0"),
        btc_ret_6h_pct=D("0.0"),
    )
    assert ev_stale.qualified is False
    assert ev_stale.reason == "stale_peak_98h_ratio_below_090"

    # 3. CYSUSDT-style support-floor entry: genuine +62% pump (72h open 1.00) already dumped -32.1% to 1.10 (+10% above base < +15%)
    bars_cys = _htf_v5_candles(
        T0, low_base=1.00, peak=1.62, final_close=1.10, dead_cat_open_72h=1.00
    )
    ev_cys = evaluate_pbu_candidate(
        "CYSUSDT",
        bars_cys,
        now=T0,
        quote=_quote("CYSUSDT", str(bars_cys[-1].close), chg_24h="-25.0"),
        tick_size=D("0.0001"),
        policy=policy,
        market_breadth_24h_pct=D("40.0"),
        btc_ret_6h_pct=D("0.0"),
        btc_below_1h_ema20=True,
        btc_1h_ema20_known=True,
    )
    assert ev_cys.qualified is False
    assert ev_cys.reason == "support_floor_already_unwound"

    # 4. SKYAIUSDT-style massive blow-off: +140% pump at -37.5% DD still sits +50% above base (>= +20%) -> ALLOWED!
    bars_skyai = _htf_v5_candles(T0, low_base=1.00, peak=2.40, final_close=1.50)
    ev_skyai = evaluate_pbu_candidate(
        "SKYAIUSDT",
        bars_skyai,
        now=T0,
        quote=_quote("SKYAIUSDT", str(bars_skyai[-1].close), chg_24h="-20.0"),
        tick_size=D("0.0001"),
        policy=policy,
        market_breadth_24h_pct=D("40.0"),
        btc_ret_6h_pct=D("0.0"),
        btc_below_1h_ema20=True,
        btc_1h_ema20_known=True,
    )
    assert ev_skyai.qualified is True, f"SKYAI cushion should pass, got {ev_skyai.reason}"
    assert ev_skyai.track is PbuTrack.HTF_DOWNTREND_FAILED_RETEST


def test_v5_phase2_btc_1h_ema20_guard_is_strictly_fail_closed() -> None:
    policy = _v5_policy()
    bars = _htf_v5_candles(T0, low_base=1.00, peak=2.00, final_close=1.42)
    q = _quote("HTFUSDT", str(bars[-1].close), chg_24h="-15.0")

    # Missing BTC telemetry -> fail-closed!
    ev_miss = evaluate_pbu_candidate(
        "HTFUSDT",
        bars,
        now=T0,
        quote=q,
        tick_size=D("0.0001"),
        policy=policy,
        market_breadth_24h_pct=D("40.0"),
        btc_ret_6h_pct=D("0.0"),
        btc_below_1h_ema20=None,
        btc_1h_ema20_known=False,
    )
    assert ev_miss.qualified is False
    assert ev_miss.reason == "btc_1h_ema20_unavailable"

    # Rising BTC (above 1H EMA20) -> blocked!
    ev_up = evaluate_pbu_candidate(
        "HTFUSDT",
        bars,
        now=T0,
        quote=q,
        tick_size=D("0.0001"),
        policy=policy,
        market_breadth_24h_pct=D("40.0"),
        btc_ret_6h_pct=D("0.0"),
        btc_below_1h_ema20=False,
        btc_1h_ema20_known=True,
    )
    assert ev_up.qualified is False
    assert ev_up.reason == "btc_above_1h_ema20_headwind"

    # Falling BTC (below 1H EMA20) -> admitted!
    ev_dn = evaluate_pbu_candidate(
        "HTFUSDT",
        bars,
        now=T0,
        quote=q,
        tick_size=D("0.0001"),
        policy=policy,
        market_breadth_24h_pct=D("40.0"),
        btc_ret_6h_pct=D("0.0"),
        btc_below_1h_ema20=True,
        btc_1h_ema20_known=True,
    )
    assert ev_dn.qualified is True


# ---------------------------------------------------------------------------
# 6. Causal MTF RSI Gate (1W < 45 OR 1D 7d-Peak >= 65) + Service & SQLite Round-Trip
# ---------------------------------------------------------------------------


def test_v5_mtf_rsi_gate_causality_wrong_interval_fail_closed_and_young_listing() -> None:
    # 1. Wrong interval (1H bars passed to 1D/1W) -> rejected fail-closed!
    hourly = _pre_loser_candles(T0)
    w, d, dp, passed, reason = compute_pbu_mtf_rsi_gate_state(
        candles_1d=hourly, candles_1w=hourly, now=T0
    )
    assert passed is None and reason == "insufficient_closed_1d_bars"

    # 2. Mid-range bull (1W RSI > 55, 1D 7d-peak ~50) with a HUGE forming daily spike -> forming spike IGNORED!
    flat_1d = _make_daily_bars(
        T0, [1.0 + (0.01 if i % 2 == 0 else -0.009) for i in range(30)], include_forming=True
    )
    bull_1w = _make_weekly_bars(T0, [1.0 + i * 0.08 for i in range(20)])
    w, d, dp, passed, reason = compute_pbu_mtf_rsi_gate_state(
        candles_1d=flat_1d, candles_1w=bull_1w, now=T0
    )
    assert w is not None and w > D("60.0")
    assert dp is not None and dp < D("65.0")
    assert passed is False and reason is None

    # 3. Macro bear (1W RSI < 45) passes even when 1D 7d-peak < 65
    bear_1w = _make_weekly_bars(T0, [2.0 - i * 0.06 for i in range(20)])
    w, d, dp, passed, reason = compute_pbu_mtf_rsi_gate_state(
        candles_1d=flat_1d, candles_1w=bear_1w, now=T0
    )
    assert w is not None and w < D("45.0")
    assert passed is True and reason is None

    # 4. Young listing (<16w, only 20 daily bars + 2 weekly bars):
    #    passes when 1D 7d-peak >= 65, fails (False) when 1D 7d-peak < 65!
    overbought_1d = _make_daily_bars(T0, [1.0 + i * 0.12 for i in range(20)])
    short_1w = _make_weekly_bars(T0, [1.0, 1.8])
    w_y, d_y, dp_y, pass_y, r_y = compute_pbu_mtf_rsi_gate_state(
        candles_1d=overbought_1d, candles_1w=short_1w, now=T0
    )
    assert w_y is None and dp_y is not None and dp_y >= D("65.0")
    assert pass_y is True and r_y == "young_listing_insufficient_1w_bars"

    flat_young_1d = _make_daily_bars(
        T0, [1.0 + (0.01 if i % 2 == 0 else -0.009) for i in range(20)]
    )
    _, _, _, pass_y_flat, r_y_flat = compute_pbu_mtf_rsi_gate_state(
        candles_1d=flat_young_1d, candles_1w=short_1w, now=T0
    )
    assert pass_y_flat is False and r_y_flat == "young_listing_insufficient_1w_bars"


@pytest.mark.asyncio
async def test_v5_service_enforces_mtf_rsi_fail_closed_persists_sqlite_and_summarizes_cohorts(
    tmp_path: Path,
) -> None:
    bars_pre = _pre_loser_candles(T0, with_retest=True)
    btc_down = _htf_v5_candles(T0, low_base=60000.0, peak=66000.0, final_close=61000.0)
    overbought_1d = _make_daily_bars(T0, [1.0 + i * 0.10 for i in range(30)])
    flat_1d = _make_daily_bars(T0, [1.0 + (0.01 if i % 2 == 0 else -0.009) for i in range(30)])
    bull_1w = _make_weekly_bars(T0, [1.0 + i * 0.08 for i in range(20)])

    class _MtfMarket:
        def __init__(self, d1_map: dict[str, list[Candle]], w1_map: dict[str, list[Candle]]) -> None:
            self._d1 = d1_map
            self._w1 = w1_map

        async def instruments(self) -> list[Instrument]:
            return [_inst("BTCUSDT"), _inst("GOODUSDT"), _inst("MIDBULLUSDT"), _inst("BROKENUSDT")]

        async def quotes(self, instruments: list[Instrument]) -> list[Quote]:
            return [
                _quote("BTCUSDT", "61000", vol_24h="5000000000", chg_24h="-2.0"),
                _quote("GOODUSDT", str(bars_pre[-1].close), chg_24h="18.0"),
                _quote("MIDBULLUSDT", str(bars_pre[-1].close), chg_24h="18.0"),
                _quote("BROKENUSDT", str(bars_pre[-1].close), chg_24h="18.0"),
            ]

        async def candles(self, instrument: Instrument, interval: str, limit: int = 100) -> list[Candle]:
            sym = instrument.id.symbol
            if interval == "1h":
                return btc_down if sym == "BTCUSDT" else bars_pre
            if interval == "1d":
                if sym == "BROKENUSDT":
                    raise RuntimeError("1d api timeout")
                return self._d1[sym]
            if interval == "1w":
                return self._w1[sym]
            return []

    db = tmp_path / "v5_mtf.sqlite3"
    store = PostBlowoffUnwindWatchStore(db)
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        state_db_path=db,
        post_blowoff_unwind_watch_enabled=True,
        pbu_v5_high_conviction_htf_enabled=True,
    )
    svc = PostBlowoffUnwindWatchService(store, settings)
    market = _MtfMarket(
        {"GOODUSDT": overbought_1d, "MIDBULLUSDT": flat_1d},
        {"GOODUSDT": bull_1w, "MIDBULLUSDT": bull_1w},
    )

    cyc = await svc.run_cycle(market, evaluated_at=T0, capture_mtf_rsi=True)  # type: ignore[arg-type]
    assert cyc["policy_version"] == POLICY_VERSION
    assert cyc["admission_policy_id"] == PBU_ADMISSION_POLICY_V50_PRELOSER
    # Only GOODUSDT passes MTF RSI; MIDBULLUSDT blocked (failed); BROKENUSDT blocked (fail-closed!)
    assert cyc["enrolled_count"] == 1
    assert cyc["rejection_counts"].get("mtf_rsi_gate_failed") == 1
    assert cyc["rejection_counts"].get("mtf_rsi_unavailable") == 1
    assert cyc["mtf_rsi_challenger"]["enforced"] is True
    assert cyc["mtf_rsi_challenger"]["passed_this_cycle"] == 1
    assert cyc["mtf_rsi_challenger"]["blocked_failed_this_cycle"] == 1
    assert cyc["mtf_rsi_challenger"]["blocked_missing_this_cycle"] == 1

    # Verify SQLite persistence round-trip and cohort/readiness fields
    reloaded = PostBlowoffUnwindWatchStore(db).active_episodes()
    assert len(reloaded) == 1
    ep = reloaded[0]
    assert ep.symbol == "GOODUSDT"
    assert ep.track is PbuTrack.PRE_LOSER_TREND_BREAK
    assert ep.mtf_rsi_gate_passed is True
    assert ep.rsi_1d_peak_7d is not None and ep.rsi_1d_peak_7d >= D("65.0")
    assert ep.rsi_1w is not None

    summary = summarize_pbu_episodes(reloaded)
    assert summary["validation_status"] == "shadow_research_only"
    assert summary["live_radar_unaffected"] is True
    assert summary["by_quality"]["unified_blowoff_pre_loser_track"]["total_episodes"] == 1
    assert summary["by_quality"]["unified_blowoff_mtf_rsi_passed"]["total_episodes"] == 1
    assert "partial33_trail_eligible" in summary["graduation_readiness"]


# ---------------------------------------------------------------------------
# 7 & 8. Stage-0 36h EARLY_WATCH Persistence, cycles_staged Purity & TopGainerShortWatch v3
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v5_stage0_early_watch_36h_rollover_bridge_and_cycles_staged_purity(
    tmp_path: Path,
) -> None:
    """Verify EARLY_WATCH blow-off is pinned across the +10%->-8% blind zone without polluting cycles_staged."""
    db = tmp_path / "rollover.sqlite3"
    store = PostBlowoffUnwindWatchStore(db)
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        state_db_path=db,
        post_blowoff_unwind_watch_enabled=True,
        pbu_v5_high_conviction_htf_enabled=True,
    )
    svc = PostBlowoffUnwindWatchService(store, settings)

    # Cycle 1 (T0): COOLUSDT is pumping (+45% 24h), above 1H EMA20 -> EARLY_WATCH
    bars_ew = _pre_loser_candles(T0, base=1.00, peak=1.85, hours_since_peak=1, with_retest=False)
    # Push last bar above EMA20 so it classifies cleanly as EARLY_WATCH
    bars_ew[-1] = replace(
        bars_ew[-1],
        open=D("1.7500"),
        high=D("1.8400"),
        low=D("1.7400"),
        close=D("1.8200"),
    )
    btc_bars = _htf_v5_candles(T0, low_base=60000.0, peak=66000.0, final_close=61000.0)
    fillers = [f"FILL{i:02d}USDT" for i in range(45)]

    class _RolloverMarket:
        def __init__(self, now_ts: datetime, cool_chg: str, cool_bars: list[Candle]) -> None:
            self._now = now_ts
            self._cool_chg = cool_chg
            self._cool_bars = cool_bars

        async def instruments(self) -> list[Instrument]:
            return [_inst("BTCUSDT"), _inst("COOLUSDT")] + [_inst(s) for s in fillers]

        async def quotes(self, instruments: list[Instrument]) -> list[Quote]:
            return [
                _quote("BTCUSDT", "61000", now=self._now, vol_24h="5000000000", chg_24h="-2.0"),
                _quote("COOLUSDT", str(self._cool_bars[-1].close), now=self._now, chg_24h=self._cool_chg),
                *[
                    _quote(s, "1.0000", now=self._now, vol_24h="30000000", chg_24h=f"{-15.0 - i * 0.2:.2f}")
                    for i, s in enumerate(fillers)
                ],
            ]

        async def candles(self, instrument: Instrument, interval: str, limit: int = 100) -> list[Candle]:
            if instrument.id.symbol == "BTCUSDT":
                return btc_bars
            if instrument.id.symbol == "COOLUSDT":
                return self._cool_bars
            return bars_ew[:20]

    cyc1 = await svc.run_cycle(_RolloverMarket(T0, "45.0", bars_ew), evaluated_at=T0)  # type: ignore[arg-type]
    assert cyc1["early_watch_count"] == 1
    recs1 = store.recent_staging_records(now=T0, max_age_hours=36)
    assert "COOLUSDT" in recs1
    assert recs1["COOLUSDT"]["stage"] == "early_watch"
    assert recs1["COOLUSDT"]["cycles_staged"] == 0  # Purity: EARLY_WATCH never increments cycles_staged!

    # Cycle 2 (T0 + 12h): COOLUSDT cooled to +4.0% 24h (inside the +10% -> -8% blind zone, behind 45 losers!),
    # YET it is still pinned via `early_watch_pinned_symbols` and advances into EXHAUSTION_STAGING (cycles_staged == 1)!
    t12 = T0 + timedelta(hours=12)
    bars_stage = _pre_loser_candles(t12, base=1.00, peak=1.85, hours_since_peak=10, with_retest=False)
    btc_bars_12 = _htf_v5_candles(t12, low_base=60000.0, peak=66000.0, final_close=61000.0)
    btc_bars = btc_bars_12
    cyc2 = await svc.run_cycle(_RolloverMarket(t12, "4.0", bars_stage), evaluated_at=t12)  # type: ignore[arg-type]
    assert cyc2["persisted_early_watch_pinned_count"] == 1
    assert cyc2["staging_count"] == 1
    assert cyc2["staging_candidates"][0]["symbol"] == "COOLUSDT"
    recs2 = store.recent_staging_records(now=t12, max_age_hours=36)
    assert recs2["COOLUSDT"]["stage"] == "exhaustion_staging"
    assert recs2["COOLUSDT"]["cycles_staged"] == 1  # Started cleanly at 1 on exhaustion_staging!

    # Cycle 3 (T0 + 13h): Ordered retest prints -> enrolls with prior_staging_cycles == 1!
    t13 = T0 + timedelta(hours=13)
    bars_go = _pre_loser_candles(t13, base=1.00, peak=1.85, hours_since_peak=11, with_retest=True)
    btc_bars = _htf_v5_candles(t13, low_base=60000.0, peak=66000.0, final_close=61000.0)
    cyc3 = await svc.run_cycle(
        _RolloverMarket(t13, "2.0", bars_go),  # type: ignore[arg-type]
        evaluated_at=t13,
        capture_mtf_rsi=False,
    )
    assert cyc3["enrolled_count"] == 1
    ep = store.active_episodes()[0]
    assert ep.symbol == "COOLUSDT"
    assert ep.track is PbuTrack.PRE_LOSER_TREND_BREAK
    assert ep.prior_staging_cycles == 1


@pytest.mark.asyncio
async def test_v5_pure_crypto_hygiene_and_top_gainer_v3_microcap_retirement(tmp_path: Path) -> None:
    # 1. Non-crypto perps excluded from BOTH PBU Stage 0 and TopGainerShortWatch selection.
    insts = [
        _inst("SOXLUSDT", "SOXL"),
        _inst("NVDAUSDT", "NVDA"),
        _inst("PAXGUSDT", "PAXG"),
        _inst("UVXYUSDT", "UVXY"),
        _inst("SQQQUSDT", "SQQQ"),
        _inst("LIQUIDUSDT", "LIQUID"),
        _inst("MICROUSDT", "MICRO"),
    ]
    quotes = {
        "SOXLUSDT": _quote("SOXLUSDT", "40.0", vol_24h="90000000", chg_24h="35.0"),
        "NVDAUSDT": _quote("NVDAUSDT", "140.0", vol_24h="90000000", chg_24h="25.0"),
        "PAXGUSDT": _quote("PAXGUSDT", "2700.0", vol_24h="90000000", chg_24h="20.0"),
        "UVXYUSDT": _quote("UVXYUSDT", "22.0", vol_24h="90000000", chg_24h="40.0"),
        "SQQQUSDT": _quote("SQQQUSDT", "18.0", vol_24h="90000000", chg_24h="22.0"),
        "LIQUIDUSDT": _quote("LIQUIDUSDT", "2.50", vol_24h="45000000", chg_24h="28.0"),
        "MICROUSDT": _quote("MICROUSDT", "0.20", vol_24h="1200000", chg_24h="60.0"),
    }
    pbu_plan = plan_pbu_stage0_instruments(insts, quotes, _v5_policy(), now=T0)
    assert [i.id.symbol for i in pbu_plan.instruments] == ["LIQUIDUSDT"]

    v3_policy = TopGainerWatchPolicy(
        version="top-gainer-short-watch-v3-liquid-crypto",
        min_quote_volume_24h=D("20000000"),
        min_24h_gain_pct=D("15.0"),
        max_watch_hours=36,
    )
    tg_sel = select_top_gainer_instruments(insts, quotes, v3_policy)
    assert [i.id.symbol for i in tg_sel] == ["LIQUIDUSDT"]

    # 2. Early invalidation when an unarmed TopGainerShortWatch has already unwound <= -38% from peak.
    ep_watch = advance_top_gainer_watch_episode(
        None,
        symbol="LIQUIDUSDT",
        base_asset="LIQUID",
        quote=_quote("LIQUIDUSDT", "2.00", chg_24h="30.0"),
        diagnostic={"gates_passed": False, "blocker": "no_short_archetype"},
        opportunity=None,
        evaluated_at=T0,
        policy=v3_policy,
    )
    ep_unwound = advance_top_gainer_watch_episode(
        ep_watch,
        symbol="LIQUIDUSDT",
        base_asset="LIQUID",
        quote=_quote("LIQUIDUSDT", "1.20", now=T0 + timedelta(hours=2), chg_24h="-10.0"),
        diagnostic={"gates_passed": False, "blocker": "no_short_archetype"},
        opportunity=None,
        evaluated_at=T0 + timedelta(hours=2),
        policy=v3_policy,
    )
    assert ep_unwound.state is TopGainerWatchState.INVALIDATED
    assert ep_unwound.invalidation_reason == "blowoff_already_unwound_38pct"

    # 3. Prior-policy v2 micro-cap & non-crypto active rows retire cleanly on Cycle 1 without "degraded"
    #    and immediately free capacity to admit fresh liquid $20M+ crypto gainers!
    tg_db = tmp_path / "tg_v3.sqlite3"
    tg_store = TopGainerShortWatchStore(tg_db)
    old_rows = [
        TopGainerWatchEpisode(
            episode_id=f"old-micro-{i}",
            symbol=f"MICRO{i}USDT",
            base_asset=f"MICRO{i}",
            state=TopGainerWatchState.WATCHING,
            enrolled_at=T0 - timedelta(hours=2),
            updated_at=T0 - timedelta(hours=1),
            anchor_price=D("0.10"),
            anchor_24h_pct=D("25.0"),
            peak_price=D("0.12"),
            peak_24h_pct=D("30.0"),
            latest_price=D("0.11"),
            latest_24h_pct=D("22.0"),
            policy_version="top-gainer-short-watch-v2-current-quality",
        )
        for i in range(29)
    ] + [
        TopGainerWatchEpisode(
            episode_id="old-soxl",
            symbol="SOXLUSDT",
            base_asset="SOXL",
            state=TopGainerWatchState.WATCHING,
            enrolled_at=T0 - timedelta(hours=2),
            updated_at=T0 - timedelta(hours=1),
            anchor_price=D("40.0"),
            anchor_24h_pct=D("20.0"),
            peak_price=D("42.0"),
            peak_24h_pct=D("22.0"),
            latest_price=D("41.0"),
            latest_24h_pct=D("18.0"),
            policy_version="top-gainer-short-watch-v2-current-quality",
        )
    ]
    tg_store.save_cycle(
        {"cycle_id": "v2-clogged", "evaluated_at": (T0 - timedelta(hours=1)).isoformat()},
        old_rows,
    )

    class _TgMarket:
        def __init__(self) -> None:
            self._insts = [
                _inst("BTCUSDT"),
                _inst("SOXLUSDT", "SOXL"),
                _inst("FRESH1USDT", "FRESH1"),
                *[_inst(f"MICRO{i}USDT", f"MICRO{i}") for i in range(29)],
            ]

        async def instruments(self) -> list[Instrument]:
            return self._insts

        async def quotes(self, instruments: list[Instrument]) -> list[Quote]:
            return [
                _quote("BTCUSDT", "61000", vol_24h="5000000000", chg_24h="-1.0"),
                _quote("SOXLUSDT", "41.0", vol_24h="90000000", chg_24h="18.0"),
                _quote("FRESH1USDT", "3.20", vol_24h="60000000", chg_24h="32.0"),
                *[_quote(f"MICRO{i}USDT", "0.11", vol_24h="1500000", chg_24h="22.0") for i in range(29)],
            ]

        async def candles(self, instrument: Instrument, interval: str, limit: int = 100) -> list[Candle]:
            return []

    class _Macro:
        async def get_context(self) -> MacroSentimentContext:
            return MacroSentimentContext()

    tg_svc = TopGainerShortWatchService(
        tg_store,
        Settings(_env_file=None, state_db_path=tg_db),  # type: ignore[call-arg]
        policy=v3_policy,
        macro_provider=_Macro(),
    )
    snap = await tg_svc.run_cycle(_TgMarket(), evaluated_at=T0)  # type: ignore[arg-type]
    assert snap["policy_version"] == "top-gainer-short-watch-v3-liquid-crypto"
    assert snap["latest_cycle"]["status"] == "completed"
    assert snap["latest_cycle"]["unavailable_active_count"] == 0
    assert snap["latest_cycle"]["superseded_retired_count"] == 30
    assert [w["symbol"] for w in snap["watching"]] == ["FRESH1USDT"]
    assert all(
        inv["invalidation_reason"] == "superseded_by_liquid_crypto_policy"
        for inv in snap["invalidated"]
    )
