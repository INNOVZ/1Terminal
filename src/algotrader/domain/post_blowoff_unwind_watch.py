"""Pure domain policy, 3-track post-gainer confirmation engine, and state machine for Shadow PBU Watch.

Implements the complete empirically validated Post-Gainer -> Top-Loser confirmation funnel:
  - Stage 0 (`EARLY_WATCH`): Liquid (>=$20M) top gainers (>=+25% prior pump or >=40% 48h range).
  - Stage 1 (`EXHAUSTION_STAGING`): >=4h off peak, -10% to -20% drawdown, below 1H EMA20 & 24h VWAP.
  - Stage 2 (`CONFIRMED_SHORT`, shadow-only):
      * Track 1 (`fast_blowoff_failure`): 1-7h off peak, dd [-35%, -12%], < 1H EMA20 & < Peak-AVWAP, ret4<0, ret1<0.
      * Track 2 (`failed_lh_12h_breakdown`): >=8h off peak, dd [-40%, -15%], 4h high <= -5% below peak, < 1H EMA50, broke prior 12h low.
      * Track 3 (`pbu_v6_highvol40`): 48h range >= 40%, dd [-50%, -15%], pos48 <= 0.35, < 24h SMA, ret4<0, ret1<0.
  - Stage 3 (Risk & Exit): 3.5x 1H ATR stop (clamped 4%-15%), 2.0R target, 24h max horizon.

Strictly isolated shadow research lane: never publishes to live 5/5 ON_RADAR and never modifies
long/buy or upper-range distribution screening rules.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import uuid4

from algotrader.domain.execution_brackets import valid_execution_prices
from algotrader.domain.indicators import atr, ema, macd, rsi
from algotrader.domain.models import Candle, Direction, Instrument, MarketKind, Quote, Venue
from algotrader.domain.pbu_outcome_minutes import (
    HOUR,
    MINUTE,
    PbuOutcomeMinutes,
    closed_minute_window,
    hour_floor,
    minute_floor,
)
from algotrader.domain.pbu_rebound import PbuReboundEvidence
from algotrader.domain.precision import ceil_to_increment, floor_to_increment

ZERO = Decimal("0")
HUNDRED = Decimal("100")
POLICY_VERSION = "pbu-shadow-watch-v5.0-unified-preloser"
PBU_ADMISSION_POLICY_BROAD = "pbu-adm-v1-broad"
PBU_ADMISSION_POLICY_PUMP20 = "pbu-adm-v2-pump20"
PBU_ADMISSION_POLICY_V42_UNIFIED = "pbu-adm-v3-unified-blowoff"
PBU_ADMISSION_POLICY_V50_PRELOSER = "pbu-adm-v5-unified-preloser"
PBU_PRIOR_PUMP_WINDOW_SPEC = "48h_peak_vs_low_from_up_to_72h_closed_1h_history"
PBU_MTF_RSI_FORMULA_SPEC = "closed_1w_rsi14_lt45_or_closed_1d_7d_peak_rsi14_ge65_v1"
BREAKDOWN_RULE_VERSION = "ordered-retest-floor-1h-close-v1"
PBU_NON_CRYPTO_BASES: frozenset[str] = frozenset(
    {
        # Stablecoins & fiat-pegged assets
        "USDT",
        "USDC",
        "FDUSD",
        "BUSD",
        "TUSD",
        "USDP",
        "DAI",
        "EUR",
        "USD1",
        "USDE",
        "BFUSD",
        "RLUSD",
        # Commodities / metals / energy perps
        "PAXG",
        "XAU",
        "XAG",
        "XPT",
        "XPD",
        "COPPER",
        "CL",
        "BZ",
        "USO",
        # Equity / ETF / index perps on Binance USD-M
        "SPY",
        "QQQ",
        "IWM",
        "DIA",
        "SOXL",
        "SOXS",
        "SQQQ",
        "TQQQ",
        "UVXY",
        "VIX",
        "NVDA",
        "AAPL",
        "MSFT",
        "AMZN",
        "GOOG",
        "GOOGL",
        "META",
        "TSLA",
        "NFLX",
        "AMD",
        "INTC",
        "PLTR",
        "MSTR",
        "COIN",
        "HOOD",
        "CRCL",
        "MU",
        "AVGO",
        "ORCL",
        "SMCI",
        "ARM",
        "TSM",
        "BABA",
        "GME",
        "AMC",
        "NVDL",
        "TSLL",
        "BTCDOM",
        "DEFI",
    }
)
PBU_NON_CRYPTO_OR_BENCHMARK_BASES: frozenset[str] = PBU_NON_CRYPTO_BASES | frozenset(
    {"BTC", "ETH"}
)


class PbuWatchState(StrEnum):
    WATCHING = "watching"
    TARGET_REACHED = "target_reached"
    STOP_BREACHED = "stop_breached"
    EXPIRED_24H = "expired_24h"
    INVALIDATED = "invalidated"


class PbuTrack(StrEnum):
    PRE_LOSER_TREND_BREAK = "pre_loser_trend_break"
    HTF_DOWNTREND_FAILED_RETEST = "htf_downtrend_failed_retest"
    FAST_BLOWOFF_FAILURE = "fast_blowoff_failure"
    FAILED_LH_12H_BREAKDOWN = "failed_lh_12h_breakdown"
    PBU_V6_HIGHVOL40 = "pbu_v6_highvol40"


class PbuFunnelStage(StrEnum):
    UNQUALIFIED = "unqualified"
    EARLY_WATCH = "early_watch"
    EXHAUSTION_STAGING = "exhaustion_staging"
    CONFIRMED_SHORT = "confirmed_short"


TERMINAL_PBU_STATES = frozenset(
    {
        PbuWatchState.TARGET_REACHED,
        PbuWatchState.STOP_BREACHED,
        PbuWatchState.EXPIRED_24H,
        PbuWatchState.INVALIDATED,
    }
)

PBU_EMA20_DIST_CAP_SHADOW_PCT = Decimal("6.0")
PBU_EMA20_DIST_FORMULA_SPEC = "rejection_close_below_ema20_1h_99bar_pct_v1"
PBU_NET_PUMP_VS_72H_OPEN_MIN_PCT = Decimal("15.0")
PBU_PEAK_VS_98H_HIGH_MIN_RATIO = Decimal("0.90")
PBU_NET_PUMP_FORMULA_SPEC = "h48_vs_open_72h_pct_v1"
PBU_BREADTH_CHALLENGER_CAPS_PCT: tuple[Decimal, ...] = (
    Decimal("50.0"),
    Decimal("55.0"),
    Decimal("65.0"),
)
PBU_CLOSED_4H_EMA50_FORMULA_SPEC = "entry_below_closed_4h_ema50_99bar_v1"
PBU_BTC_1H_EMA20_FORMULA_SPEC = "btc_closed_1h_below_ema20_99bar_v1"
PBU_PARTIAL_075R_TRAIL_SPEC = "p33_t1_075r_nextbar_trail_075r_t2_2r_v1"
PBU_PARTIAL_25R_COMPLETE_STATES = frozenset(
    {"target_25r", "be_stop", "stop_breached", "expired_24h"}
)


def compute_pbu_rejection_ema20_distance_pct(
    rejection_close: Decimal | None,
    ema20_1h: Decimal | None,
) -> Decimal | None:
    """Signed % distance of the last closed 1H rejection close below Atlas's 99-bar 1H EMA20.

    Positive when `rejection_close < ema20_1h`: `(ema20_1h - rejection_close) / ema20_1h * 100`.
    """
    if (
        rejection_close is None
        or ema20_1h is None
        or not rejection_close.is_finite()
        or not ema20_1h.is_finite()
        or rejection_close <= ZERO
        or ema20_1h <= ZERO
    ):
        return None
    return ((ema20_1h - rejection_close) / ema20_1h * HUNDRED).quantize(Decimal("0.0001"))


def passes_pbu_ema20_distance_cap(
    dist_below_1h_ema20_pct: Decimal | float | str | None,
    *,
    max_pct: Decimal = PBU_EMA20_DIST_CAP_SHADOW_PCT,
) -> bool | None:
    """Return True/False when rejection-bar EMA20 distance is recorded, else None."""
    if dist_below_1h_ema20_pct is None or isinstance(dist_below_1h_ema20_pct, bool):
        return None
    try:
        val = Decimal(str(dist_below_1h_ema20_pct))
    except Exception:
        return None
    if not val.is_finite():
        return None
    return val <= max_pct


def passes_pbu_breadth_cap(
    market_breadth_24h_pct: Decimal | float | str | None,
    *,
    max_pct: Decimal,
) -> bool | None:
    """Return True/False when enrollment 24h market breadth is recorded, else None."""
    if market_breadth_24h_pct is None or isinstance(market_breadth_24h_pct, bool):
        return None
    try:
        val = Decimal(str(market_breadth_24h_pct))
    except Exception:
        return None
    if not val.is_finite():
        return None
    return val <= max_pct


def passes_pbu_breadth_floor(
    market_breadth_24h_pct: Decimal | float | str | None,
    *,
    min_pct: Decimal = Decimal("25.0"),
) -> bool | None:
    """Return True/False when enrollment 24h market breadth is recorded, else None (anti-washout challenger)."""
    if market_breadth_24h_pct is None or isinstance(market_breadth_24h_pct, bool):
        return None
    try:
        val = Decimal(str(market_breadth_24h_pct))
    except Exception:
        return None
    if not val.is_finite():
        return None
    return val >= min_pct


def has_verified_pbu_peak_98h_freshness(
    peak_vs_98h_high_ratio: Decimal | float | int | str | None,
    *,
    min_ratio: Decimal = PBU_PEAK_VS_98H_HIGH_MIN_RATIO,
) -> bool | None:
    """Return True/False when 48h peak vs 98h high ratio is recorded, else None (short/legacy history).

    Blocks stale lower-high bounces inside an earlier multi-day crash (e.g. MIRAUSDT at 0.6026)
    from surfacing on the main Watchlist.
    """
    if peak_vs_98h_high_ratio is None or isinstance(peak_vs_98h_high_ratio, bool):
        return None
    try:
        val = Decimal(str(peak_vs_98h_high_ratio))
    except Exception:
        return None
    if not val.is_finite():
        return None
    return val >= min_ratio


def compute_pbu_closed_4h_ema50_state(
    *,
    entry_price: Decimal,
    candles_4h: Sequence[Candle],
    now: datetime,
    period: int = 50,
) -> tuple[Decimal | None, bool | None, str | None]:
    """Evaluate strictly closed 4H EMA50 (`closed_at <= now`) relative to frozen entry price."""
    if not entry_price.is_finite() or entry_price <= ZERO:
        return None, None, "invalid_entry_price"
    ref_now = now.astimezone(UTC)
    by_open: dict[datetime, Candle] = {}
    for bar in candles_4h:
        if (
            not bar.closed
            or bar.opened_at.tzinfo is None
            or bar.closed_at.tzinfo is None
            or not bar.close.is_finite()
            or bar.close <= ZERO
        ):
            continue
        opened = bar.opened_at.astimezone(UTC)
        closed = bar.closed_at.astimezone(UTC)
        if closed > ref_now:
            continue
        if abs((closed - opened).total_seconds() - 14400) > 2:
            continue
        by_open[opened] = bar
    valid_4h = [by_open[ts] for ts in sorted(by_open)]
    if len(valid_4h) < period:
        return None, None, "insufficient_closed_4h_bars"
    # Verify the latest closed 4H bar is fresh (within one 4H period + 5m grace) and tail is contiguous.
    last_closed = valid_4h[-1].closed_at.astimezone(UTC)
    if not (timedelta(0) <= (ref_now - last_closed) <= timedelta(hours=4, minutes=5)):
        return None, None, "stale_closed_4h_bars"
    tail = valid_4h[-period:]
    for prev_bar, cur_bar in zip(tail, tail[1:], strict=False):
        gap_s = (cur_bar.opened_at.astimezone(UTC) - prev_bar.opened_at.astimezone(UTC)).total_seconds()
        if abs(gap_s - 14400) > 2:
            return None, None, "non_contiguous_4h_bars"
    ema50_series = ema([c.close for c in valid_4h], period)
    ema50_val = ema50_series[-1]
    if not ema50_val.is_finite() or ema50_val <= ZERO:
        return None, None, "invalid_4h_ema50"
    return ema50_val, bool(entry_price < ema50_val), None


def compute_pbu_btc_closed_1h_ema20_state(
    candles_1h: Sequence[Candle],
    *,
    now: datetime,
    period: int = 20,
) -> tuple[Decimal | None, bool | None, str | None]:
    """Evaluate strictly closed BTC 1H EMA20 (`closed_at <= now`, up to 99 bars) as shadow context."""
    if not candles_1h:
        return None, None, "missing_btc_1h_bars"
    ref_now = now.astimezone(UTC)
    by_open: dict[datetime, Candle] = {}
    for bar in candles_1h:
        if (
            not bar.closed
            or bar.opened_at.tzinfo is None
            or bar.closed_at.tzinfo is None
            or not bar.close.is_finite()
            or bar.close <= ZERO
        ):
            continue
        opened = bar.opened_at.astimezone(UTC)
        closed = bar.closed_at.astimezone(UTC)
        if closed > ref_now:
            continue
        if abs((closed - opened).total_seconds() - 3600) > 2:
            continue
        by_open[opened] = bar
    valid_1h = [by_open[ts] for ts in sorted(by_open)][-99:]
    if len(valid_1h) < period:
        return None, None, "insufficient_closed_1h_bars"
    last_closed = valid_1h[-1].closed_at.astimezone(UTC)
    if not (timedelta(0) <= (ref_now - last_closed) <= timedelta(hours=1, minutes=5)):
        return None, None, "stale_closed_1h_bars"
    tail = valid_1h[-period:]
    for prev_bar, cur_bar in zip(tail, tail[1:], strict=False):
        gap_s = (cur_bar.opened_at.astimezone(UTC) - prev_bar.opened_at.astimezone(UTC)).total_seconds()
        if abs(gap_s - 3600) > 2:
            return None, None, "non_contiguous_1h_bars"
    ema20_series = ema([c.close for c in valid_1h], period)
    ema20_val = ema20_series[-1]
    if not ema20_val.is_finite() or ema20_val <= ZERO:
        return None, None, "invalid_1h_ema20"
    return ema20_val, bool(valid_1h[-1].close < ema20_val), None


def compute_pbu_mtf_rsi_gate_state(
    *,
    candles_1d: Sequence[Candle],
    candles_1w: Sequence[Candle],
    now: datetime,
    weekly_rsi_max: Decimal = Decimal("45.0"),
    daily_7d_peak_rsi_min: Decimal = Decimal("65.0"),
    period: int = 14,
) -> tuple[Decimal | None, Decimal | None, Decimal | None, bool | None, str | None]:
    """Evaluate strictly causal MTF RSI gate (`1W RSI14 < 45 OR 1D 7d-Peak RSI14 >= 65`).

    Only closed bars (`closed_at <= now`) with exact 1D (86400s) / 1W (604800s) durations are used.
    Returns `(rsi_1w, rsi_1d, rsi_1d_peak_7d, passed, missing_reason)` and fails closed (`passed=None`)
    on missing, wrong-interval, stale, or non-contiguous feeds. Young listings (<16w history) evaluate
    cleanly on their daily 7d-peak RSI14 without blocking genuine parabolic overbought blow-offs.
    """
    ref_now = now.astimezone(UTC)

    def _clean_bars(raw: Sequence[Candle], expected_seconds: int) -> list[Candle]:
        by_open: dict[datetime, Candle] = {}
        for bar in raw:
            if (
                not bar.closed
                or bar.opened_at.tzinfo is None
                or bar.closed_at.tzinfo is None
                or not bar.close.is_finite()
                or bar.close <= ZERO
            ):
                continue
            opened = bar.opened_at.astimezone(UTC)
            closed = bar.closed_at.astimezone(UTC)
            if closed > ref_now:
                continue
            if abs((closed - opened).total_seconds() - expected_seconds) > 60:
                continue
            by_open[opened] = bar
        return [by_open[ts] for ts in sorted(by_open)]

    valid_1d = _clean_bars(candles_1d, 86400)
    valid_1w = _clean_bars(candles_1w, 604800)

    # Evaluate 1W RSI14 when enough fresh, contiguous closed weekly bars exist.
    rsi_1w: Decimal | None = None
    weekly_err: str | None = None
    if len(valid_1w) >= period + 1:
        last_1w_closed = valid_1w[-1].closed_at.astimezone(UTC)
        if not (timedelta(0) <= (ref_now - last_1w_closed) <= timedelta(days=7, minutes=5)):
            weekly_err = "stale_closed_1w_bars"
        else:
            tail_1w = valid_1w[-(period + 1) :]
            contiguous_1w = all(
                abs((b.opened_at.astimezone(UTC) - a.opened_at.astimezone(UTC)).total_seconds() - 604800)
                <= 60
                for a, b in zip(tail_1w, tail_1w[1:], strict=False)
            )
            if not contiguous_1w:
                weekly_err = "non_contiguous_1w_bars"
            else:
                val_1w = rsi([c.close for c in valid_1w], period)[-1]
                if val_1w.is_finite():
                    rsi_1w = val_1w.quantize(Decimal("0.01"))
                else:
                    weekly_err = "invalid_1w_rsi"
    else:
        weekly_err = "insufficient_closed_1w_bars"

    # Daily closed bars are required for causal 7d-peak overbought detection.
    if len(valid_1d) < period + 1:
        return rsi_1w, None, None, None, "insufficient_closed_1d_bars"
    last_1d_closed = valid_1d[-1].closed_at.astimezone(UTC)
    if not (timedelta(0) <= (ref_now - last_1d_closed) <= timedelta(days=1, minutes=5)):
        return rsi_1w, None, None, None, "stale_closed_1d_bars"
    check_1d_len = min(len(valid_1d), period + 7)
    tail_1d = valid_1d[-check_1d_len:]
    if not all(
        abs((b.opened_at.astimezone(UTC) - a.opened_at.astimezone(UTC)).total_seconds() - 86400)
        <= 60
        for a, b in zip(tail_1d, tail_1d[1:], strict=False)
    ):
        return rsi_1w, None, None, None, "non_contiguous_1d_bars"

    rsi_1d_series = rsi([c.close for c in valid_1d], period)
    rsi_1d_raw = rsi_1d_series[-1]
    warmed_1d_tail = rsi_1d_series[max(period, len(rsi_1d_series) - 7) :]
    if not rsi_1d_raw.is_finite() or not warmed_1d_tail or not all(v.is_finite() for v in warmed_1d_tail):
        return rsi_1w, None, None, None, "invalid_1d_rsi"
    rsi_1d = rsi_1d_raw.quantize(Decimal("0.01"))
    rsi_1d_peak_7d = max(warmed_1d_tail).quantize(Decimal("0.01"))
    daily_ob_ok = rsi_1d_peak_7d >= daily_7d_peak_rsi_min

    if rsi_1w is not None:
        return rsi_1w, rsi_1d, rsi_1d_peak_7d, bool(rsi_1w < weekly_rsi_max or daily_ob_ok), None

    # Weekly RSI unavailable: distinguish genuine young listing (<16w) from broken/stale 1W feed.
    if weekly_err == "insufficient_closed_1w_bars":
        if not candles_1w and len(valid_1d) >= 112:
            if daily_ob_ok:
                return None, rsi_1d, rsi_1d_peak_7d, True, "missing_1w_bars"
            return None, rsi_1d, rsi_1d_peak_7d, None, "missing_1w_bars"
        return (
            None,
            rsi_1d,
            rsi_1d_peak_7d,
            bool(daily_ob_ok),
            "young_listing_insufficient_1w_bars",
        )
    if daily_ob_ok:
        return None, rsi_1d, rsi_1d_peak_7d, True, weekly_err
    return None, rsi_1d, rsi_1d_peak_7d, None, weekly_err


def has_complete_pbu_25r_outcome(episode: PbuWatchEpisode) -> bool:
    """True iff the independent 24h / 33%@0.75R + BE -> 2.5R arm completed its own causal path."""
    return (
        episode.partial_t1_075r_t2_25r_be_simulated_r is not None
        and episode.partial_t1_075r_t2_25r_state in PBU_PARTIAL_25R_COMPLETE_STATES
    )


@dataclass(frozen=True)
class PbuWatchPolicy:
    """Versioned parameters for the Shadow Short Watchlist -> Confirmed Short funnel (`v3`)."""

    version: str = POLICY_VERSION
    confirmation_mode: str = "htf_failed_retest"  # "htf_failed_retest" (v3) or "legacy_pbu_3track" (v2)
    min_quote_volume_24h: Decimal = Decimal("20000000")
    max_spread_bps: Decimal = Decimal("50")
    # v3/v4 Watchlist -> Confirmed Short (HTF Downtrend + Ordered Green-Bounce 1H EMA20 Retest)
    retest_min_range_48h_pct: Decimal = Decimal("20.0")
    retest_min_rsi_1h: Decimal = Decimal("30.0")
    retest_ema20_tolerance: Decimal = Decimal("0.99")
    require_ordered_green_ema20_touch: bool = True
    # v4.1 fast-blowoff EMA-lag override (validated on 29d replay: 4/4, +4.88R, 61.9% pooled WR, PF 1.54):
    # allows steep blow-offs (>=60% prior pump, < EMA20/EMA50/EMA80/VWAP, EMA20 falling >=3 bars)
    # to stage and confirm on an ordered green-bounce EMA20 touch before EMA20 finishes crossing < EMA50.
    allow_steep_blowoff_ema_lag: bool = True
    steep_blowoff_min_pump_pct: Decimal = Decimal("60.0")
    require_known_market_breadth: bool = True
    max_market_breadth_24h_pct: Decimal = Decimal("65.0")
    # Tier-A conviction telemetry thresholds (shadow-tracked alongside Tier-B)
    tier_a_max_volume_decay: Decimal = Decimal("0.70")
    be_shadow_trigger_r: Decimal = Decimal("0.75")
    partial_t1_trigger_r: Decimal = Decimal("1.0")
    partial_t1_075r_trigger_r: Decimal = Decimal("0.75")
    partial_t1_075r_fraction: Decimal = Decimal("0.33")
    partial_t1_075r_t2_25r_target_r: Decimal = Decimal("2.5")
    # Prior gainer / blow-off regime thresholds (Stage 0 early watch & legacy v2 tracks)
    min_prior_pump_pct: Decimal = Decimal("25.0")
    min_range_48h_pct: Decimal = Decimal("40.0")
    # Legacy Track 1: Fast Blow-Off Failure (1-7h off peak, Peak-AVWAP & 1H EMA20 lost)
    track1_min_hours_since_peak: int = 1
    track1_max_hours_since_peak: int = 7
    track1_min_drawdown_pct: Decimal = Decimal("-35.0")
    track1_max_drawdown_pct: Decimal = Decimal("-12.0")
    # Legacy Track 2: Failed Lower-High + 12h Swing-Low Breakdown (>=8h off peak, < 1H EMA50)
    track2_min_hours_since_peak: int = 8
    track2_min_drawdown_pct: Decimal = Decimal("-40.0")
    track2_max_drawdown_pct: Decimal = Decimal("-15.0")
    track2_max_lh_vs_peak_pct: Decimal = Decimal("-5.0")
    track2_swing_low_lookback_hours: int = 12
    # Legacy Track 3: Lower-Range Second-Leg Unwind (V6_HighVol40)
    min_drawdown_from_peak_pct: Decimal = Decimal("-50.0")
    max_drawdown_from_peak_pct: Decimal = Decimal("-15.0")
    max_pos_in_range_48h: Decimal = Decimal("0.35")
    # Stage-1 Exhaustion Staging diagnostic bounds (Watchlist only)
    staging_min_hours_since_peak: int = 4
    staging_min_drawdown_pct: Decimal = Decimal("-20.0")
    staging_max_drawdown_pct: Decimal = Decimal("-10.0")
    # Optional 1H MACD falling gate (default False: logged as telemetry after multi-window audit)
    require_macd_1h_falling: bool = False
    # ATR-scaled risk bracket & horizon
    atr_period: int = 14
    atr_stop_multiplier: Decimal = Decimal("3.5")
    min_stop_pct: Decimal = Decimal("0.04")
    max_stop_pct: Decimal = Decimal("0.15")
    target_rr_multiple: Decimal = Decimal("2.0")
    friction_fraction: Decimal = Decimal("0.002")
    horizon_hours: int = 24
    cooldown_hours: int = 48
    # Reset active cooldown after a STOP_BREACHED episode if the symbol makes a fresh parabolic peak
    # >= 1.15x the prior episode's peak (prevents being locked out of the real blow-off leg).
    cooldown_reset_new_peak_multiplier: Decimal = Decimal("1.15")
    # Bounded capacities
    max_active_watches: int = 20
    # Reserve 12/20 slots for verified unified blow-off new admissions; non-priority capped at 8/20.
    non_priority_max_active_watches: int = 8
    max_candidates_per_cycle: int = 40
    stage0_loser_slots: int = 25
    stage0_gainer_slots: int = 10
    stage0_fresh_gainer_reserve: int = 6
    stage0_gainer_min_24h_pct: Decimal = Decimal("10.0")
    # v4.2 unified blow-off admission gates: enforce >=20% prior pump and <+3pp 6h rebound veto
    # by default (cuts empirically proven -11.7R combined bleed across 59 live episodes).
    enforce_prior_blowoff_pump_enrollment: bool = True
    enforce_rebound_veto_enrollment: bool = True
    # v5.0 Phase-1 Pre-Loser Trend-Break parameters (catches cooling top gainers BEFORE EMA20<EMA50 & ret24<0)
    enable_pre_loser_trend_break: bool = True
    pre_loser_min_pump_pct: Decimal = Decimal("40.0")
    pre_loser_rebound_min_pump_pct: Decimal = Decimal("50.0")
    pre_loser_rebound_max_rel_6h_pp: Decimal = Decimal("-2.0")
    pre_loser_max_volume_decay: Decimal = Decimal("0.45")
    pre_loser_min_hours_since_peak: int = 3
    pre_loser_max_hours_since_peak: int = 24
    pre_loser_min_drawdown_pct: Decimal = Decimal("-35.0")
    pre_loser_max_drawdown_pct: Decimal = Decimal("-10.0")
    pre_loser_max_lh_vs_peak_pct: Decimal = Decimal("-5.0")
    # v5.0 Phase-2 High-Conviction HTF Retest & anti-fakeout hardening flags
    # (default False/None on bare PbuWatchPolicy() for legacy v4 test compat; enabled in production via Settings)
    enforce_dead_cat_and_stale_peak_enrollment: bool = False
    require_btc_below_1h_ema20_htf: bool = False
    htf_max_volume_decay: Decimal | None = None
    htf_min_drawdown_pct: Decimal | None = None
    htf_deep_drawdown_min_remaining_pump_pct: Decimal = Decimal("20.0")
    require_mtf_macro_or_daily_ob_gate: bool = False
    mtf_weekly_rsi_max: Decimal = Decimal("45.0")
    mtf_daily_7d_peak_rsi_min: Decimal = Decimal("65.0")
    min_closed_1h_bars: int = 50
    quote_max_age_seconds: float = 300.0
    quote_max_future_seconds: float = 60.0

    @property
    def admission_policy_id(self) -> str:
        if (
            self.enforce_prior_blowoff_pump_enrollment
            and self.enforce_rebound_veto_enrollment
            and (
                self.enforce_dead_cat_and_stale_peak_enrollment
                or self.require_btc_below_1h_ema20_htf
                or self.require_mtf_macro_or_daily_ob_gate
            )
        ):
            return PBU_ADMISSION_POLICY_V50_PRELOSER
        if self.enforce_prior_blowoff_pump_enrollment and self.enforce_rebound_veto_enrollment:
            return PBU_ADMISSION_POLICY_V42_UNIFIED
        if self.enforce_prior_blowoff_pump_enrollment:
            return PBU_ADMISSION_POLICY_PUMP20
        return PBU_ADMISSION_POLICY_BROAD

    def __post_init__(self) -> None:
        if self.confirmation_mode not in ("htf_failed_retest", "legacy_pbu_3track"):
            raise ValueError("confirmation_mode must be 'htf_failed_retest' or 'legacy_pbu_3track'")
        if self.stage0_fresh_gainer_reserve < 0:
            raise ValueError("stage0_fresh_gainer_reserve must be non-negative")
        if self.min_quote_volume_24h <= ZERO:
            raise ValueError("min_quote_volume_24h must be positive")
        if self.min_range_48h_pct <= ZERO or self.min_prior_pump_pct <= ZERO or self.retest_min_range_48h_pct <= ZERO:
            raise ValueError("volatility/pump thresholds must be positive")
        if not (self.min_drawdown_from_peak_pct < self.max_drawdown_from_peak_pct < ZERO):
            raise ValueError("invalid drawdown_from_peak_pct bounds")
        if not (ZERO < self.max_pos_in_range_48h <= Decimal("1")):
            raise ValueError("max_pos_in_range_48h must be in (0, 1]")
        if not (ZERO < self.min_stop_pct <= self.max_stop_pct < Decimal("0.5")):
            raise ValueError("invalid ATR stop bounds")
        if self.target_rr_multiple <= ZERO:
            raise ValueError("target_rr_multiple must be positive")
        if self.partial_t1_075r_trigger_r <= ZERO or not (ZERO < self.partial_t1_075r_fraction < Decimal("1")):
            raise ValueError("invalid partial_t1_075r parameters")
        if self.partial_t1_075r_t2_25r_target_r <= self.partial_t1_075r_trigger_r:
            raise ValueError("partial_t1_075r_t2_25r_target_r must exceed partial_t1_075r_trigger_r")
        if self.horizon_hours < 1 or self.cooldown_hours < 1:
            raise ValueError("horizon_hours and cooldown_hours must be positive")
        if self.max_active_watches < 1 or self.max_candidates_per_cycle < 1:
            raise ValueError("watch capacities must be positive")
        if self.non_priority_max_active_watches < 0:
            raise ValueError("non_priority_max_active_watches must be non-negative")
        if self.min_closed_1h_bars < 50:
            raise ValueError("min_closed_1h_bars must be at least 50 for 1H EMA50 warmup")


DEFAULT_PBU_POLICY = PbuWatchPolicy()


@dataclass(frozen=True)
class PbuBracket:
    entry_price: Decimal
    stop_price: Decimal
    target_price: Decimal
    atr_1h: Decimal
    risk_fraction: Decimal


@dataclass(frozen=True)
class PbuBreakdownSourceBar:
    opened_at: datetime
    closed_at: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal

    def as_dict(self) -> dict[str, str]:
        return {
            "opened_at": self.opened_at.isoformat(),
            "closed_at": self.closed_at.isoformat(),
            "open": str(self.open),
            "high": str(self.high),
            "low": str(self.low),
            "close": str(self.close),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, str]) -> PbuBreakdownSourceBar:
        return cls(
            opened_at=datetime.fromisoformat(data["opened_at"]),
            closed_at=datetime.fromisoformat(data["closed_at"]),
            open=Decimal(data["open"]),
            high=Decimal(data["high"]),
            low=Decimal(data["low"]),
            close=Decimal(data["close"]),
        )


@dataclass(frozen=True)
class PbuBreakdownTrigger:
    price: Decimal
    price_tick: Decimal
    retest_ema20: Decimal
    source_bars: tuple[PbuBreakdownSourceBar, ...]
    frozen_at: datetime
    rule_version: str = BREAKDOWN_RULE_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {
            "price": str(self.price),
            "price_tick": str(self.price_tick),
            "retest_ema20": str(self.retest_ema20),
            "source_bars": [bar.as_dict() for bar in self.source_bars],
            "frozen_at": self.frozen_at.isoformat(),
            "rule_version": self.rule_version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PbuBreakdownTrigger:
        return cls(
            price=Decimal(data["price"]),
            price_tick=Decimal(data["price_tick"]),
            retest_ema20=Decimal(data["retest_ema20"]),
            source_bars=tuple(PbuBreakdownSourceBar.from_dict(bar) for bar in data["source_bars"]),
            frozen_at=datetime.fromisoformat(data["frozen_at"]),
            rule_version=str(data["rule_version"]),
        )


@dataclass(frozen=True)
class PbuBreakdownObservation:
    bar_closed_at: datetime
    observed_at: datetime
    close_price: Decimal

    def as_dict(self) -> dict[str, str]:
        return {
            "bar_closed_at": self.bar_closed_at.isoformat(),
            "observed_at": self.observed_at.isoformat(),
            "close_price": str(self.close_price),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, str]) -> PbuBreakdownObservation:
        return cls(
            bar_closed_at=datetime.fromisoformat(data["bar_closed_at"]),
            observed_at=datetime.fromisoformat(data["observed_at"]),
            close_price=Decimal(data["close_price"]),
        )


@dataclass(frozen=True)
class PbuEvaluation:
    symbol: str
    qualified: bool
    reason: str
    stage: PbuFunnelStage = PbuFunnelStage.UNQUALIFIED
    track: PbuTrack | None = None
    bracket: PbuBracket | None = None
    peak_price: Decimal | None = None
    hours_since_peak: int | None = None
    pre_peak_pump_pct: Decimal | None = None
    net_pump_vs_72h_open_pct: Decimal | None = None
    peak_vs_98h_high_ratio: Decimal | None = None
    range_48h_pct: Decimal | None = None
    drawdown_from_peak_pct: Decimal | None = None
    pos_in_range_48h: Decimal | None = None
    ret_1h_pct: Decimal | None = None
    ret_4h_pct: Decimal | None = None
    sma_24h: Decimal | None = None
    ema20_1h: Decimal | None = None
    dist_below_1h_ema20_pct: Decimal | None = None
    market_breadth_24h_pct: Decimal | None = None
    ema50_1h: Decimal | None = None
    ema80_1h: Decimal | None = None
    peak_avwap: Decimal | None = None
    vwap_24h: Decimal | None = None
    quote_volume_24h: Decimal | None = None
    breakdown_rvol_12h: Decimal | None = None
    volume_decay_ratio: Decimal | None = None
    rsi_1h: Decimal | None = None
    rsi_drop_from_peak_48h: Decimal | None = None
    macd_hist_1h: Decimal | None = None
    macd_1h_falling: bool | None = None
    rel_ret_6h_vs_btc: Decimal | None = None
    conviction_tier: str | None = None
    breakdown_trigger: PbuBreakdownTrigger | None = None
    projected_levels: Mapping[str, Any] | None = None
    htf_pump_14d_pct: Decimal | None = None
    htf_dd_14d_pct: Decimal | None = None
    htf_pos_14d: Decimal | None = None
    enrollment_derivatives: PbuEnrollmentDerivatives | None = None
    admission_policy_id: str | None = None

    def stage_summary_dict(self, *, base_asset: str, last_price: Decimal) -> dict[str, Any]:
        below_ema80 = bool(last_price < self.ema80_1h) if self.ema80_1h is not None else None
        inferred_tier = self.conviction_tier
        if inferred_tier is None and below_ema80 is not None and self.volume_decay_ratio is not None:
            inferred_tier = (
                "tier_a"
                if (below_ema80 and self.volume_decay_ratio <= DEFAULT_PBU_POLICY.tier_a_max_volume_decay)
                else "tier_b"
            )
        payload: dict[str, Any] = {
            "symbol": self.symbol,
            "base_asset": base_asset,
            "stage": self.stage.value,
            "reason": self.reason,
            "track": self.track.value if self.track is not None else None,
            "conviction_tier": inferred_tier,
            "last_price": float(last_price),
            "peak_price": float(self.peak_price) if self.peak_price is not None else None,
            "hours_since_peak": self.hours_since_peak,
            "pre_peak_pump_pct": (
                round(float(self.pre_peak_pump_pct), 2) if self.pre_peak_pump_pct is not None else None
            ),
            "net_pump_vs_72h_open_pct": (
                round(float(self.net_pump_vs_72h_open_pct), 2)
                if self.net_pump_vs_72h_open_pct is not None
                else None
            ),
            "peak_vs_98h_high_ratio": (
                round(float(self.peak_vs_98h_high_ratio), 4)
                if self.peak_vs_98h_high_ratio is not None
                else None
            ),
            "true_net_pump_ge_15": has_verified_pbu_net_pump(self.net_pump_vs_72h_open_pct),
            "range_48h_pct": (
                round(float(self.range_48h_pct), 2) if self.range_48h_pct is not None else None
            ),
            "drawdown_from_peak_pct": (
                round(float(self.drawdown_from_peak_pct), 2)
                if self.drawdown_from_peak_pct is not None
                else None
            ),
            "pos_in_range_48h": (
                round(float(self.pos_in_range_48h), 4) if self.pos_in_range_48h is not None else None
            ),
            "quote_volume_24h": (
                float(self.quote_volume_24h) if self.quote_volume_24h is not None else None
            ),
            "breakdown_rvol_12h": (
                round(float(self.breakdown_rvol_12h), 3)
                if self.breakdown_rvol_12h is not None
                else None
            ),
            "volume_decay_ratio": (
                round(float(self.volume_decay_ratio), 3)
                if self.volume_decay_ratio is not None
                else None
            ),
            "rsi_1h": round(float(self.rsi_1h), 2) if self.rsi_1h is not None else None,
            "rsi_drop_from_peak_48h": (
                round(float(self.rsi_drop_from_peak_48h), 2)
                if self.rsi_drop_from_peak_48h is not None
                else None
            ),
            "macd_1h_falling": self.macd_1h_falling,
            "rel_ret_6h_vs_btc": (
                round(float(self.rel_ret_6h_vs_btc), 2)
                if self.rel_ret_6h_vs_btc is not None
                else None
            ),
            "ema20_1h": float(self.ema20_1h) if self.ema20_1h is not None else None,
            "dist_below_1h_ema20_pct": (
                round(float(self.dist_below_1h_ema20_pct), 2)
                if self.dist_below_1h_ema20_pct is not None
                else None
            ),
            "ema20_dist_le_6": passes_pbu_ema20_distance_cap(self.dist_below_1h_ema20_pct),
            "market_breadth_24h_pct": (
                round(float(self.market_breadth_24h_pct), 2)
                if self.market_breadth_24h_pct is not None
                else None
            ),
            "ema50_1h": float(self.ema50_1h) if self.ema50_1h is not None else None,
            "vwap_24h": float(self.vwap_24h) if self.vwap_24h is not None else None,
            "below_ema80": (
                bool(last_price < self.ema80_1h) if self.ema80_1h is not None else None
            ),
            "htf_pump_14d_pct": (
                round(float(self.htf_pump_14d_pct), 2) if self.htf_pump_14d_pct is not None else None
            ),
            "htf_dd_14d_pct": (
                round(float(self.htf_dd_14d_pct), 2) if self.htf_dd_14d_pct is not None else None
            ),
            "htf_pos_14d": (
                round(float(self.htf_pos_14d), 4) if self.htf_pos_14d is not None else None
            ),
            "enrollment_derivatives": (
                self.enrollment_derivatives.as_dict()
                if self.enrollment_derivatives is not None
                else None
            ),
            "admission_policy_id": self.admission_policy_id,
        }
        if self.projected_levels:
            payload.update(self.projected_levels)
        return payload


ENROLLMENT_DERIVATIVES_SCHEMA = "pbu-enrollment-derivatives-v1"
ENROLLMENT_RATIO_METRIC_NAME = "binance_taker_buy_sell_ratio_1h_4h"


@dataclass(frozen=True)
class PbuEnrollmentDerivatives:
    """Bounded observation-only derivatives telemetry captured at PBU enrollment (never a veto)."""

    schema: str = ENROLLMENT_DERIVATIVES_SCHEMA
    captured_at: datetime | None = None
    snapshot_observed_at: datetime | None = None
    funding_rate: Decimal | None = None
    basis_rate: Decimal | None = None
    open_interest_change_1h: Decimal | None = None
    open_interest_change_4h: Decimal | None = None
    open_interest_change_24h: Decimal | None = None
    taker_buy_sell_ratio_1h: Decimal | None = None
    taker_buy_sell_ratio_4h: Decimal | None = None
    ratio_metric_name: str = ENROLLMENT_RATIO_METRIC_NAME
    component_observed_at: Mapping[str, datetime | None] | None = None
    degraded_telemetry: bool = False
    missing_reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        components = (
            {
                k: (v.astimezone(UTC).isoformat() if v is not None else None)
                for k, v in self.component_observed_at.items()
            }
            if self.component_observed_at is not None
            else None
        )
        return {
            "schema": self.schema,
            "captured_at": self.captured_at.astimezone(UTC).isoformat() if self.captured_at else None,
            "snapshot_observed_at": (
                self.snapshot_observed_at.astimezone(UTC).isoformat()
                if self.snapshot_observed_at
                else None
            ),
            "funding_rate": float(self.funding_rate) if self.funding_rate is not None else None,
            "basis_rate": float(self.basis_rate) if self.basis_rate is not None else None,
            "open_interest_change_1h": (
                float(self.open_interest_change_1h) if self.open_interest_change_1h is not None else None
            ),
            "open_interest_change_4h": (
                float(self.open_interest_change_4h) if self.open_interest_change_4h is not None else None
            ),
            "open_interest_change_24h": (
                float(self.open_interest_change_24h) if self.open_interest_change_24h is not None else None
            ),
            "taker_buy_sell_ratio_1h": (
                float(self.taker_buy_sell_ratio_1h) if self.taker_buy_sell_ratio_1h is not None else None
            ),
            "taker_buy_sell_ratio_4h": (
                float(self.taker_buy_sell_ratio_4h) if self.taker_buy_sell_ratio_4h is not None else None
            ),
            "ratio_metric_name": self.ratio_metric_name,
            "component_observed_at": components,
            "degraded_telemetry": self.degraded_telemetry,
            "missing_reason": self.missing_reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PbuEnrollmentDerivatives:
        def _opt_dt(val: Any) -> datetime | None:
            return datetime.fromisoformat(str(val)) if isinstance(val, str) and val else None

        def _opt_dec(val: Any) -> Decimal | None:
            if val is None:
                return None
            d = Decimal(str(val))
            return d if d.is_finite() else None

        raw_comp = data.get("component_observed_at")
        components = (
            {str(k): _opt_dt(v) for k, v in raw_comp.items()}
            if isinstance(raw_comp, Mapping)
            else None
        )
        return cls(
            schema=str(data.get("schema") or ENROLLMENT_DERIVATIVES_SCHEMA),
            captured_at=_opt_dt(data.get("captured_at")),
            snapshot_observed_at=_opt_dt(data.get("snapshot_observed_at")),
            funding_rate=_opt_dec(data.get("funding_rate")),
            basis_rate=_opt_dec(data.get("basis_rate")),
            open_interest_change_1h=_opt_dec(data.get("open_interest_change_1h")),
            open_interest_change_4h=_opt_dec(data.get("open_interest_change_4h")),
            open_interest_change_24h=_opt_dec(data.get("open_interest_change_24h")),
            taker_buy_sell_ratio_1h=_opt_dec(data.get("taker_buy_sell_ratio_1h")),
            taker_buy_sell_ratio_4h=_opt_dec(data.get("taker_buy_sell_ratio_4h")),
            ratio_metric_name=str(data.get("ratio_metric_name") or ENROLLMENT_RATIO_METRIC_NAME),
            component_observed_at=components,
            degraded_telemetry=bool(data.get("degraded_telemetry", False)),
            missing_reason=str(data["missing_reason"]) if data.get("missing_reason") is not None else None,
        )


@dataclass(frozen=True)
class PbuWatchEpisode:
    """One shadow-tracked 24h Post-Gainer confirmed short episode with immutable frozen bracket."""

    episode_id: str
    symbol: str
    base_asset: str
    state: PbuWatchState
    enrolled_at: datetime
    expires_at: datetime
    updated_at: datetime
    entry_price: Decimal
    stop_price: Decimal
    target_price: Decimal
    atr_1h: Decimal
    risk_fraction: Decimal
    range_48h_pct: Decimal
    drawdown_from_peak_pct: Decimal
    pos_in_range_48h: Decimal
    quote_volume_24h: Decimal
    latest_price: Decimal
    track: PbuTrack = PbuTrack.PBU_V6_HIGHVOL40
    peak_price: Decimal = ZERO
    hours_since_peak: int = 0
    pre_peak_pump_pct: Decimal = ZERO
    net_pump_vs_72h_open_pct: Decimal | None = None
    peak_vs_98h_high_ratio: Decimal | None = None
    breakdown_rvol_12h: Decimal | None = None
    volume_decay_ratio: Decimal | None = None
    rsi_1h: Decimal | None = None
    rsi_drop_from_peak_48h: Decimal | None = None
    macd_hist_1h: Decimal | None = None
    conviction_tier: str = "tier_b"
    conviction_score_raw: int | None = None
    rel_ret_6h_vs_btc: Decimal | None = None
    below_ema80: bool | None = None
    dist_below_1h_ema20_pct: Decimal | None = None
    enrollment_market_breadth_24h_pct: Decimal | None = None
    ema50_4h: Decimal | None = None
    below_closed_4h_ema50: bool | None = None
    closed_4h_ema50_missing_reason: str | None = None
    btc_ema20_1h: Decimal | None = None
    btc_below_1h_ema20: bool | None = None
    btc_1h_ema20_missing_reason: str | None = None
    rsi_1w: Decimal | None = None
    rsi_1d: Decimal | None = None
    rsi_1d_peak_7d: Decimal | None = None
    mtf_rsi_gate_passed: bool | None = None
    mtf_rsi_missing_reason: str | None = None
    entry_bid_price: Decimal | None = None
    entry_spread_bps: Decimal | None = None
    prior_staging_cycles: int = 0
    be_stop_armed: bool = False
    be_simulated_r: Decimal | None = None
    partial_t1_armed: bool = False
    partial_t1_be_simulated_r: Decimal | None = None
    partial_t1_075r_armed: bool = False
    partial_t1_075r_be_simulated_r: Decimal | None = None
    partial_t1_075r_trail_armed: bool = False
    partial_t1_075r_trail_best_low: Decimal | None = None
    partial_t1_075r_trail_stop_price: Decimal | None = None
    partial_t1_075r_trail_simulated_r: Decimal | None = None
    partial_t1_075r_t2_25r_armed: bool = False
    partial_t1_075r_t2_25r_be_simulated_r: Decimal | None = None
    partial_t1_075r_t2_25r_state: str | None = None
    partial_t1_075r_t2_25r_resolved_at: datetime | None = None
    current_return_pct: Decimal = ZERO
    peak_mfe_pct: Decimal = ZERO
    worst_mae_pct: Decimal = ZERO
    resolved_at: datetime | None = None
    resolved_price: Decimal | None = None
    resolved_return_pct: Decimal | None = None
    realized_r: Decimal | None = None
    resolution_reason: str | None = None
    coverage_complete: bool = True
    coverage_gap_reason: str | None = None
    evaluation_count: int = 1
    policy_version: str = POLICY_VERSION
    breakdown_trigger: PbuBreakdownTrigger | None = None
    breakdown_observation: PbuBreakdownObservation | None = None
    entry_minute_bars: tuple[Candle, ...] = ()
    resolved_price_as_of: datetime | None = None
    minute_expiry_pending: bool = False
    rebound_evidence: PbuReboundEvidence | None = None
    outcome_measurement_version: str | None = None
    htf_pump_14d_pct: Decimal | None = None
    htf_dd_14d_pct: Decimal | None = None
    htf_pos_14d: Decimal | None = None
    enrollment_derivatives: PbuEnrollmentDerivatives | None = None
    admission_policy_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        tick = self.breakdown_trigger.price_tick if self.breakdown_trigger else None
        targets = compute_pbu_target_ladder(
            self.entry_price, self.stop_price, self.target_price, tick=tick
        )
        risk_dist = self.stop_price - self.entry_price
        rr_ratio = (
            round(float((self.entry_price - self.target_price) / risk_dist), 2)
            if risk_dist > ZERO and self.entry_price > self.target_price
            else 0.0
        )
        first_bid_net_rr = (
            _pbu_remaining_net_rr(
                reference_price=self.entry_bid_price,
                stop_price=self.stop_price,
                target_price=self.target_price,
            )
            if self.entry_bid_price is not None
            else None
        )
        return {
            "episode_id": self.episode_id,
            "symbol": self.symbol,
            "base_asset": self.base_asset,
            "direction": "short",
            "shadow_only": True,
            "track": self.track.value,
            "state": self.state.value,
            "enrolled_at": self.enrolled_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "entry_price": float(self.entry_price),
            "stop_price": float(self.stop_price),
            "target_price": float(self.target_price),
            "targets": [float(t) for t in targets],
            "risk_reward_ratio": rr_ratio,
            "atr_1h": float(self.atr_1h),
            "risk_pct": round(float(self.risk_fraction * HUNDRED), 2),
            "peak_price": float(self.peak_price),
            "hours_since_peak": self.hours_since_peak,
            "pre_peak_pump_pct": round(float(self.pre_peak_pump_pct), 2),
            "net_pump_vs_72h_open_pct": (
                round(float(self.net_pump_vs_72h_open_pct), 2)
                if self.net_pump_vs_72h_open_pct is not None
                else None
            ),
            "peak_vs_98h_high_ratio": (
                round(float(self.peak_vs_98h_high_ratio), 4)
                if self.peak_vs_98h_high_ratio is not None
                else None
            ),
            "true_net_pump_ge_15": has_verified_pbu_net_pump(self.net_pump_vs_72h_open_pct),
            "breakdown_rvol_12h": (
                round(float(self.breakdown_rvol_12h), 3)
                if self.breakdown_rvol_12h is not None
                else None
            ),
            "volume_decay_ratio": (
                round(float(self.volume_decay_ratio), 3)
                if self.volume_decay_ratio is not None
                else None
            ),
            "rsi_1h": round(float(self.rsi_1h), 2) if self.rsi_1h is not None else None,
            "rsi_drop_from_peak_48h": (
                round(float(self.rsi_drop_from_peak_48h), 2)
                if self.rsi_drop_from_peak_48h is not None
                else None
            ),
            "macd_hist_1h": float(self.macd_hist_1h) if self.macd_hist_1h is not None else None,
            "conviction_tier": self.conviction_tier,
            "conviction_score_raw": (
                self.conviction_score_raw
                if self.conviction_score_raw is not None
                else compute_pbu_conviction_score_raw(self)
            ),
            "conviction_score_max": PBU_CONVICTION_SCORE_RAW_MAX,
            "rel_ret_6h_vs_btc": (
                round(float(self.rel_ret_6h_vs_btc), 2)
                if self.rel_ret_6h_vs_btc is not None
                else None
            ),
            "below_ema80": self.below_ema80,
            "dist_below_1h_ema20_pct": (
                round(float(self.dist_below_1h_ema20_pct), 2)
                if self.dist_below_1h_ema20_pct is not None
                else None
            ),
            "ema20_dist_le_6": passes_pbu_ema20_distance_cap(self.dist_below_1h_ema20_pct),
            "enrollment_market_breadth_24h_pct": (
                round(float(self.enrollment_market_breadth_24h_pct), 2)
                if self.enrollment_market_breadth_24h_pct is not None
                else None
            ),
            "breadth_le_50": passes_pbu_breadth_cap(
                self.enrollment_market_breadth_24h_pct, max_pct=Decimal("50.0")
            ),
            "breadth_le_55": passes_pbu_breadth_cap(
                self.enrollment_market_breadth_24h_pct, max_pct=Decimal("55.0")
            ),
            "ema50_4h": float(self.ema50_4h) if self.ema50_4h is not None else None,
            "below_closed_4h_ema50": self.below_closed_4h_ema50,
            "closed_4h_ema50_missing_reason": self.closed_4h_ema50_missing_reason,
            "btc_ema20_1h": float(self.btc_ema20_1h) if self.btc_ema20_1h is not None else None,
            "btc_below_1h_ema20": self.btc_below_1h_ema20,
            "btc_1h_ema20_missing_reason": self.btc_1h_ema20_missing_reason,
            "rsi_1w": round(float(self.rsi_1w), 2) if self.rsi_1w is not None else None,
            "rsi_1d": round(float(self.rsi_1d), 2) if self.rsi_1d is not None else None,
            "rsi_1d_peak_7d": (
                round(float(self.rsi_1d_peak_7d), 2) if self.rsi_1d_peak_7d is not None else None
            ),
            "mtf_rsi_gate_passed": self.mtf_rsi_gate_passed,
            "mtf_rsi_missing_reason": self.mtf_rsi_missing_reason,
            "entry_bid_price": (
                float(self.entry_bid_price) if self.entry_bid_price is not None else None
            ),
            "entry_spread_bps": (
                round(float(self.entry_spread_bps), 2) if self.entry_spread_bps is not None else None
            ),
            "first_bid_net_rr": float(first_bid_net_rr) if first_bid_net_rr is not None else None,
            "prior_staging_cycles": self.prior_staging_cycles,
            "be_stop_armed": self.be_stop_armed,
            "be_simulated_r": (
                round(float(self.be_simulated_r), 3) if self.be_simulated_r is not None else None
            ),
            "partial_t1_armed": self.partial_t1_armed,
            "partial_t1_be_simulated_r": (
                round(float(self.partial_t1_be_simulated_r), 3)
                if self.partial_t1_be_simulated_r is not None
                else None
            ),
            "partial_t1_075r_armed": self.partial_t1_075r_armed,
            "partial_t1_075r_be_simulated_r": (
                round(float(self.partial_t1_075r_be_simulated_r), 3)
                if self.partial_t1_075r_be_simulated_r is not None
                else None
            ),
            "partial_t1_075r_trail_armed": self.partial_t1_075r_trail_armed,
            "partial_t1_075r_trail_best_low": (
                float(self.partial_t1_075r_trail_best_low)
                if self.partial_t1_075r_trail_best_low is not None
                else None
            ),
            "partial_t1_075r_trail_stop_price": (
                float(self.partial_t1_075r_trail_stop_price)
                if self.partial_t1_075r_trail_stop_price is not None
                else None
            ),
            "partial_t1_075r_trail_simulated_r": (
                round(float(self.partial_t1_075r_trail_simulated_r), 3)
                if self.partial_t1_075r_trail_simulated_r is not None
                else None
            ),
            "partial_t1_075r_t2_25r_armed": self.partial_t1_075r_t2_25r_armed,
            "partial_t1_075r_t2_25r_be_simulated_r": (
                round(float(self.partial_t1_075r_t2_25r_be_simulated_r), 3)
                if self.partial_t1_075r_t2_25r_be_simulated_r is not None
                else None
            ),
            "partial_t1_075r_t2_25r_state": self.partial_t1_075r_t2_25r_state,
            "partial_t1_075r_t2_25r_resolved_at": (
                self.partial_t1_075r_t2_25r_resolved_at.isoformat()
                if self.partial_t1_075r_t2_25r_resolved_at is not None
                else None
            ),
            "range_48h_pct": round(float(self.range_48h_pct), 2),
            "drawdown_from_peak_pct": round(float(self.drawdown_from_peak_pct), 2),
            "pos_in_range_48h": round(float(self.pos_in_range_48h), 4),
            "quote_volume_24h": float(self.quote_volume_24h),
            "latest_price": float(self.latest_price),
            "current_return_pct": round(float(self.current_return_pct), 2),
            "peak_mfe_pct": round(float(self.peak_mfe_pct), 2),
            "worst_mae_pct": round(float(self.worst_mae_pct), 2),
            "resolved_at": self.resolved_at.isoformat() if self.resolved_at else None,
            **({"resolved_price_as_of": self.resolved_price_as_of.isoformat()} if self.resolved_price_as_of else {}),
            **({"minute_expiry_pending": True} if self.minute_expiry_pending else {}),
            "resolved_price": float(self.resolved_price) if self.resolved_price is not None else None,
            "resolved_return_pct": (
                round(float(self.resolved_return_pct), 2)
                if self.resolved_return_pct is not None
                else None
            ),
            "realized_r": (
                round(float(self.realized_r), 3) if self.realized_r is not None else None
            ),
            "resolution_reason": self.resolution_reason,
            "coverage_complete": self.coverage_complete,
            "coverage_gap_reason": self.coverage_gap_reason,
            "evaluation_count": self.evaluation_count,
            "policy_version": self.policy_version,
            "breakdown_trigger": self.breakdown_trigger.as_dict() if self.breakdown_trigger else None,
            "breakdown_observation": (
                self.breakdown_observation.as_dict() if self.breakdown_observation else None
            ),
            "htf_pump_14d_pct": (
                round(float(self.htf_pump_14d_pct), 2) if self.htf_pump_14d_pct is not None else None
            ),
            "htf_dd_14d_pct": (
                round(float(self.htf_dd_14d_pct), 2) if self.htf_dd_14d_pct is not None else None
            ),
            "htf_pos_14d": (
                round(float(self.htf_pos_14d), 4) if self.htf_pos_14d is not None else None
            ),
            "enrollment_derivatives": (
                self.enrollment_derivatives.as_dict()
                if self.enrollment_derivatives is not None
                else None
            ),
            "admission_policy_id": self.admission_policy_id,
        }


def _short_return_pct(entry: Decimal, price: Decimal) -> Decimal:
    if entry <= ZERO or price <= ZERO:
        return ZERO
    return ((entry - price) / entry * HUNDRED).quantize(Decimal("0.01"))


def _compute_vwap(bars: Sequence[Candle]) -> Decimal:
    """Compute quote-weighted VWAP (falls back to typical-price * volume when quote_volume is 0)."""
    total_q = ZERO
    total_v = ZERO
    three = Decimal("3")
    for c in bars:
        if c.volume <= ZERO:
            continue
        q = c.quote_volume if c.quote_volume > ZERO else ((c.high + c.low + c.close) / three) * c.volume
        total_q += q
        total_v += c.volume
    if total_v <= ZERO:
        return bars[-1].close if bars else ZERO
    return total_q / total_v


def _validated_closed_1h_bars(raw: Sequence[Candle], now: datetime) -> list[Candle]:
    """Keep strictly closed, contiguous, finite, UTC-aware 1H bars up to `now`."""
    bars = sorted(
        (
            c
            for c in raw
            if c.closed
            and c.opened_at.tzinfo is not None
            and c.closed_at.tzinfo is not None
            and c.closed_at.astimezone(UTC) <= now
        ),
        key=lambda c: c.closed_at,
    )
    if not bars:
        return []
    if not timedelta(0) <= now - bars[-1].closed_at.astimezone(UTC) <= timedelta(seconds=3900):
        return []
    for c in bars:
        if (
            not all(x.is_finite() for x in (c.open, c.high, c.low, c.close, c.volume))
            or not ZERO < c.low <= min(c.open, c.close) <= max(c.open, c.close) <= c.high
            or c.volume < ZERO
            or abs((c.closed_at - c.opened_at).total_seconds() - 3600) > 2
        ):
            return []
    if any(
        abs((b.opened_at - a.opened_at).total_seconds() - 3600) > 2
        for a, b in zip(bars, bars[1:], strict=False)
    ):
        return []
    return bars


def _is_fresh_liquid_quote(quote: Quote | None, now: datetime, policy: PbuWatchPolicy) -> bool:
    if quote is None:
        return False
    if quote.observed_at.tzinfo is None or not quote.is_valid_book:
        return False
    if not quote.is_fresh_at(
        now,
        max_age_seconds=policy.quote_max_age_seconds,
        max_future_seconds=policy.quote_max_future_seconds,
    ):
        return False
    return (
        quote.last.is_finite()
        and quote.last > ZERO
        and quote.quote_volume_24h.is_finite()
        and quote.quote_volume_24h >= policy.min_quote_volume_24h
        and quote.spread_bps.is_finite()
        and quote.spread_bps <= policy.max_spread_bps
    )


@dataclass(frozen=True)
class PbuStage0Plan:
    """Explicit Stage-0 selection result and final-fetch budget accounting."""

    instruments: tuple[Instrument, ...]
    max_candidates_per_cycle: int
    active_refresh_count: int
    fresh_budget: int
    fresh_gainer_reserve: int
    handoffs_eligible: int
    handoffs_selected: int
    handoffs_deferred: int
    fresh_gainers_eligible: int
    fresh_gainers_selected: int
    fresh_gainers_deferred: int
    fallback_losers_selected: int
    fallback_movers_selected: int

    def as_dict(self, *, total_1h_kline_calls: int | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "max_candidates_per_cycle": self.max_candidates_per_cycle,
            "active_refresh_count": self.active_refresh_count,
            "fresh_budget": self.fresh_budget,
            "fresh_gainer_reserve": self.fresh_gainer_reserve,
            "handoffs_eligible": self.handoffs_eligible,
            "handoffs_selected": self.handoffs_selected,
            "handoffs_deferred": self.handoffs_deferred,
            "fresh_gainers_eligible": self.fresh_gainers_eligible,
            "fresh_gainers_selected": self.fresh_gainers_selected,
            "fresh_gainers_deferred": self.fresh_gainers_deferred,
            "fallback_losers_selected": self.fallback_losers_selected,
            "fallback_movers_selected": self.fallback_movers_selected,
            "total_selected": len(self.instruments),
        }
        if total_1h_kline_calls is not None:
            payload["total_1h_kline_calls"] = total_1h_kline_calls
        return payload


def plan_pbu_stage0_instruments(
    instruments: Sequence[Instrument],
    quotes: Mapping[str, Quote],
    policy: PbuWatchPolicy,
    *,
    now: datetime,
    pinned_symbols: Sequence[str] = (),
    handoff_symbols: Sequence[str] = (),
    active_refresh_symbols: Sequence[str] | None = None,
) -> PbuStage0Plan:
    """Deterministically plan bounded Stage-0 candidates with protected fresh-gainer slots.

    Budget accounting charges EVERY active refresh (including active episodes that fail
    fresh-admission spread/liquidity checks) before allocating remaining `fresh_budget`:
      1. Active pinned PBU episodes (`pinned_symbols`).
      2. Protected fresh 24h top-gainer reserve (`stage0_fresh_gainer_reserve` for non-handoff
         liquid symbols with `chg >= stage0_gainer_min_24h_pct`), so a full handoff queue can
         never starve brand-new intraday blow-offs.
      3. `TopGainerShortWatch` + recent staging handoffs (`handoff_symbols`, preserving caller
         priority order) up to `fresh_budget - fresh_reserve`.
      4. Additional fresh 24h gainers into any remaining slack, then fallback 24h losers and
         top `abs(chg_24h)` movers up to `fresh_budget`.
    """
    active_refresh_set = (
        set(active_refresh_symbols)
        if active_refresh_symbols is not None
        else set(pinned_symbols)
    )
    active_refresh_count = len(active_refresh_set)
    if policy.max_candidates_per_cycle <= 0:
        return PbuStage0Plan(
            instruments=(),
            max_candidates_per_cycle=policy.max_candidates_per_cycle,
            active_refresh_count=active_refresh_count,
            fresh_budget=0,
            fresh_gainer_reserve=policy.stage0_fresh_gainer_reserve,
            handoffs_eligible=0,
            handoffs_selected=0,
            handoffs_deferred=0,
            fresh_gainers_eligible=0,
            fresh_gainers_selected=0,
            fresh_gainers_deferred=0,
            fallback_losers_selected=0,
            fallback_movers_selected=0,
        )
    ref_now = now.astimezone(UTC)
    best_by_base: dict[str, tuple[Decimal, int, Instrument]] = {}
    all_by_symbol: dict[str, Instrument] = {inst.id.symbol: inst for inst in instruments}
    for inst in instruments:
        if (
            not inst.trading
            or inst.market_kind != MarketKind.FUTURES
            or inst.id.venue != Venue.BINANCE_USDM
            or inst.quote_asset not in ("USDT", "USDC")
            or inst.base_asset.upper() in PBU_NON_CRYPTO_OR_BENCHMARK_BASES
        ):
            continue
        q = quotes.get(inst.id.symbol)
        if not _is_fresh_liquid_quote(q, ref_now, policy):
            continue
        assert q is not None
        pref = 1 if inst.quote_asset == "USDT" else 0
        existing = best_by_base.get(inst.base_asset)
        if existing is None or (q.quote_volume_24h, pref) > (existing[0], existing[1]):
            best_by_base[inst.base_asset] = (q.quote_volume_24h, pref, inst)

    eligible_by_symbol = {item[2].id.symbol: item[2] for item in best_by_base.values()}
    selected: list[Instrument] = []
    seen_symbols: set[str] = set()
    seen_bases: set[str] = set()

    # Reserve symbols & base assets already occupied by active refreshes (even if illiquid).
    reserved_bases: set[str] = {
        all_by_symbol[sym].base_asset for sym in active_refresh_set if sym in all_by_symbol
    }
    eligible_pins_added = 0
    for sym in pinned_symbols:
        pinned_inst = eligible_by_symbol.get(sym)
        if (
            pinned_inst is None
            or pinned_inst.id.symbol in seen_symbols
            or pinned_inst.base_asset in seen_bases
            or len(selected) >= policy.max_candidates_per_cycle
        ):
            continue
        selected.append(pinned_inst)
        seen_symbols.add(pinned_inst.id.symbol)
        seen_bases.add(pinned_inst.base_asset)
        eligible_pins_added += 1

    # Charge EVERY active refresh (both eligible and illiquid) before sizing fresh_budget.
    charged_active_slots = max(eligible_pins_added, active_refresh_count)
    fresh_budget = max(0, policy.max_candidates_per_cycle - charged_active_slots)

    excluded_syms = seen_symbols | active_refresh_set
    excluded_bases = seen_bases | reserved_bases

    # 1. Eligible handoffs (preserving caller priority order, deduplicated by symbol/base).
    eligible_handoffs: list[Instrument] = []
    handoff_syms: set[str] = set()
    handoff_bases: set[str] = set()
    for sym in handoff_symbols:
        handoff_inst = eligible_by_symbol.get(sym)
        if (
            handoff_inst is None
            or handoff_inst.id.symbol in excluded_syms
            or handoff_inst.base_asset in excluded_bases
            or handoff_inst.id.symbol in handoff_syms
            or handoff_inst.base_asset in handoff_bases
        ):
            continue
        eligible_handoffs.append(handoff_inst)
        handoff_syms.add(handoff_inst.id.symbol)
        handoff_bases.add(handoff_inst.base_asset)

    # 2. Eligible fresh 24h gainers (non-pinned, non-handoff, chg >= stage0_gainer_min_24h_pct),
    #    plus fallback losers & movers, all with stable deterministic tie-breaking.
    fresh_gainer_rows: list[tuple[Decimal, Decimal, str, Instrument]] = []
    loser_rows: list[tuple[Decimal, Decimal, str, Instrument]] = []
    mover_rows: list[tuple[Decimal, Decimal, str, Instrument]] = []
    for sym, inst in eligible_by_symbol.items():
        if sym in excluded_syms or inst.base_asset in excluded_bases:
            continue
        q = quotes[sym]
        chg = q.price_change_pct_24h
        if chg is None or not chg.is_finite():
            continue
        if (
            chg >= policy.stage0_gainer_min_24h_pct
            and sym not in handoff_syms
            and inst.base_asset not in handoff_bases
        ):
            fresh_gainer_rows.append((-chg, -q.quote_volume_24h, sym, inst))
        loser_rows.append((chg, -q.quote_volume_24h, sym, inst))
        mover_rows.append((-abs(chg), -q.quote_volume_24h, sym, inst))

    fresh_gainer_rows.sort(key=lambda item: (item[0], item[1], item[2]))
    loser_rows.sort(key=lambda item: (item[0], item[1], item[2]))
    mover_rows.sort(key=lambda item: (item[0], item[1], item[2]))

    fresh_selected_count = 0

    def _try_add_fresh(candidate_inst: Instrument) -> bool:
        nonlocal fresh_selected_count
        if (
            fresh_selected_count >= fresh_budget
            or candidate_inst.id.symbol in excluded_syms
            or candidate_inst.base_asset in excluded_bases
            or candidate_inst.id.symbol in seen_symbols
            or candidate_inst.base_asset in seen_bases
        ):
            return False
        selected.append(candidate_inst)
        seen_symbols.add(candidate_inst.id.symbol)
        seen_bases.add(candidate_inst.base_asset)
        fresh_selected_count += 1
        return True

    # Protect up to `stage0_fresh_gainer_reserve` slots for eligible non-handoff fresh gainers.
    protected_fresh_slots = min(
        policy.stage0_fresh_gainer_reserve,
        len(fresh_gainer_rows),
        fresh_budget,
    )
    handoff_cap = max(0, fresh_budget - protected_fresh_slots)

    handoffs_selected = 0
    for inst in eligible_handoffs:
        if handoffs_selected >= handoff_cap:
            break
        if _try_add_fresh(inst):
            handoffs_selected += 1

    fresh_gainers_selected = 0
    gainer_cap = max(protected_fresh_slots, policy.stage0_gainer_slots)
    for _, _, _, inst in fresh_gainer_rows:
        if fresh_gainers_selected >= gainer_cap:
            break
        if _try_add_fresh(inst):
            fresh_gainers_selected += 1

    # If extra slack remains and more eligible handoffs were deferred, admit them before losers.
    if fresh_selected_count < fresh_budget and handoffs_selected < len(eligible_handoffs):
        for inst in eligible_handoffs:
            if fresh_selected_count >= fresh_budget:
                break
            if _try_add_fresh(inst):
                handoffs_selected += 1

    fallback_losers_selected = 0
    for _, _, _, inst in loser_rows:
        if fallback_losers_selected >= policy.stage0_loser_slots or fresh_selected_count >= fresh_budget:
            break
        if _try_add_fresh(inst):
            fallback_losers_selected += 1

    fallback_movers_selected = 0
    for _, _, _, inst in mover_rows:
        if fresh_selected_count >= fresh_budget:
            break
        if _try_add_fresh(inst):
            fallback_movers_selected += 1

    return PbuStage0Plan(
        instruments=tuple(selected),
        max_candidates_per_cycle=policy.max_candidates_per_cycle,
        active_refresh_count=active_refresh_count,
        fresh_budget=fresh_budget,
        fresh_gainer_reserve=policy.stage0_fresh_gainer_reserve,
        handoffs_eligible=len(eligible_handoffs),
        handoffs_selected=handoffs_selected,
        handoffs_deferred=max(0, len(eligible_handoffs) - handoffs_selected),
        fresh_gainers_eligible=len(fresh_gainer_rows),
        fresh_gainers_selected=fresh_gainers_selected,
        fresh_gainers_deferred=max(0, len(fresh_gainer_rows) - fresh_gainers_selected),
        fallback_losers_selected=fallback_losers_selected,
        fallback_movers_selected=fallback_movers_selected,
    )


def select_pbu_stage0_instruments(
    instruments: Sequence[Instrument],
    quotes: Mapping[str, Quote],
    policy: PbuWatchPolicy,
    *,
    now: datetime,
    pinned_symbols: Sequence[str] = (),
    handoff_symbols: Sequence[str] = (),
) -> tuple[Instrument, ...]:
    """Deterministically select bounded liquid USD-M candidates with protected fresh-gainer slots."""
    return plan_pbu_stage0_instruments(
        instruments,
        quotes,
        policy,
        now=now,
        pinned_symbols=pinned_symbols,
        handoff_symbols=handoff_symbols,
    ).instruments


def _build_pbu_bracket(
    *,
    bars: Sequence[Candle],
    quote: Quote,
    tick_size: Decimal,
    policy: PbuWatchPolicy,
) -> tuple[PbuBracket | None, str | None]:
    atr_series = atr(bars, policy.atr_period)
    atr_1h = atr_series[-1] if atr_series else ZERO
    if not atr_1h.is_finite() or atr_1h <= ZERO:
        return None, "atr_unavailable"
    entry = floor_to_increment(quote.last, tick_size)
    if entry <= ZERO:
        return None, "invalid_entry_price"
    raw_risk = policy.atr_stop_multiplier * atr_1h / entry
    risk_fraction = min(policy.max_stop_pct, max(policy.min_stop_pct, raw_risk))
    stop_price = ceil_to_increment(entry * (Decimal("1") + risk_fraction), tick_size)
    target_price = floor_to_increment(
        entry * (Decimal("1") - policy.target_rr_multiple * risk_fraction), tick_size
    )
    if not valid_execution_prices(Direction.SHORT, entry, stop_price, (target_price,)):
        return None, "invalid_execution_bracket"
    actual_risk = (stop_price - entry) / entry
    if actual_risk <= ZERO:
        return None, "invalid_execution_bracket"
    return (
        PbuBracket(
            entry_price=entry,
            stop_price=stop_price,
            target_price=target_price,
            atr_1h=atr_1h,
            risk_fraction=actual_risk,
        ),
        None,
    )


def _freeze_breakdown_trigger(
    bars: Sequence[Candle],
    *,
    now: datetime,
    tick: Decimal,
    retest_ema20: Decimal,
    bracket: PbuBracket,
) -> PbuBreakdownTrigger | None:
    """A close must break the lowest wick of the ordered retest and rejection sequence."""
    boundary = now.replace(minute=0, second=0, microsecond=0)
    if abs((boundary - bars[-1].closed_at).total_seconds()) > 2:
        return None
    floor = min(bar.low for bar in bars)
    trigger_price = ceil_to_increment(floor, tick) - tick
    if not bracket.target_price < trigger_price < bracket.stop_price:
        return None
    return PbuBreakdownTrigger(
        price=trigger_price,
        price_tick=tick,
        retest_ema20=retest_ema20,
        source_bars=tuple(
            PbuBreakdownSourceBar(
                bar.opened_at.astimezone(UTC), bar.closed_at.astimezone(UTC),
                bar.open, bar.high, bar.low, bar.close,
            )
            for bar in bars
        ),
        frozen_at=now,
    )


def compute_pbu_target_ladder(
    entry: Decimal,
    stop: Decimal,
    target_2r: Decimal,
    *,
    tick: Decimal | None = None,
) -> tuple[Decimal, ...]:
    """Build strictly ordered 3-tier short targets `[T1 (1.0R), T2 (frozen 2.0R), T3 (3.0R)]`."""
    if not all(v.is_finite() and v > ZERO for v in (entry, stop, target_2r)):
        return ()
    risk = stop - entry
    if risk <= ZERO or target_2r >= entry:
        return (target_2r,) if ZERO < target_2r < entry else ()

    def _norm(px: Decimal) -> Decimal:
        if tick is not None and tick.is_finite() and tick > ZERO:
            return floor_to_increment(px, tick)
        return px.quantize(Decimal("0.00000001"))

    t1 = _norm(entry - risk)
    t3 = _norm(entry - Decimal("3") * risk)
    ordered: list[Decimal] = []
    if target_2r < t1 < entry:
        ordered.append(t1)
    ordered.append(target_2r)
    if ZERO < t3 < target_2r:
        ordered.append(t3)
    return tuple(ordered)


def compute_pbu_stage_preview_levels(
    *,
    bars: Sequence[Candle],
    quote: Quote,
    tick_size: Decimal,
    policy: PbuWatchPolicy,
) -> dict[str, Any] | None:
    """Compute non-binding structural short trigger & 3-tier targets for staged Watchlist cards."""
    bracket, _ = _build_pbu_bracket(bars=bars, quote=quote, tick_size=tick_size, policy=policy)
    if bracket is None or not bars:
        return None
    recent_low = min(c.low for c in bars[-4:])
    raw_trigger = recent_low - Decimal("0.05") * bracket.atr_1h
    trigger = floor_to_increment(raw_trigger, tick_size)
    if trigger >= bracket.entry_price:
        trigger = floor_to_increment(bracket.entry_price - Decimal("0.10") * bracket.atr_1h, tick_size)
    if trigger >= bracket.entry_price:
        trigger = floor_to_increment(bracket.entry_price - tick_size, tick_size)
    if trigger <= bracket.target_price:
        trigger = floor_to_increment(
            bracket.entry_price - Decimal("0.25") * (bracket.entry_price - bracket.target_price),
            tick_size,
        )
    if not bracket.target_price < trigger < bracket.entry_price:
        return None
    targets = compute_pbu_target_ladder(
        bracket.entry_price, bracket.stop_price, bracket.target_price, tick=tick_size
    )
    risk_dist = bracket.stop_price - bracket.entry_price
    rr_ratio = (
        round(float((bracket.entry_price - bracket.target_price) / risk_dist), 2)
        if risk_dist > ZERO
        else 0.0
    )
    return {
        "tick_size": str(tick_size),
        "projected_entry": float(bracket.entry_price),
        "projected_stop": float(bracket.stop_price),
        "projected_trigger": float(trigger),
        "projected_targets": [float(t) for t in targets],
        "risk_pct": round(float(bracket.risk_fraction * HUNDRED), 2),
        "risk_reward_ratio": rr_ratio,
    }


PBU_GRADUATION_MIN_LIVE_NET_RR = Decimal("1.25")
PBU_GRADUATION_MAX_REL_6H_PP = Decimal("3.0")
PBU_GRADUATION_FRICTION = Decimal("0.002")
PBU_GRADUATION_MIN_PRIOR_PUMP_PCT = Decimal("20.0")
PBU_WATCHLIST_STAGE_MIN_DRAWDOWN_PCT = Decimal("-50.0")
PBU_WATCHLIST_STAGE_MAX_BELOW_EMA20_PCT = Decimal("8.0")
PBU_WATCHLIST_STAGE_BLOWOFF_MAX_BELOW_EMA20_PCT = Decimal("10.0")


def compute_pbu_htf_14d_context(
    candles_1d: Sequence[Candle],
    *,
    now: datetime,
    peak_price_48h: Decimal | None,
    close_now: Decimal | None,
) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    """Compute causal 14-day HTF (pre_peak_pump_pct, drawdown_pct, pos_in_range) from closed 1D bars."""
    if close_now is None or not close_now.is_finite() or close_now <= ZERO:
        return None, None, None
    ref_now = now.astimezone(UTC)
    closed_daily = sorted(
        (
            c
            for c in candles_1d
            if c.closed
            and c.opened_at.tzinfo is not None
            and c.closed_at.tzinfo is not None
            and c.closed_at.astimezone(UTC) <= ref_now
            and all(x.is_finite() for x in (c.open, c.high, c.low, c.close))
            and ZERO < c.low <= min(c.open, c.close) <= max(c.open, c.close) <= c.high
            and abs((c.closed_at - c.opened_at).total_seconds() - 86400) <= 300
        ),
        key=lambda c: c.closed_at,
    )
    if len(closed_daily) < 5:
        return None, None, None
    win14 = closed_daily[-14:]
    pk_idx = max(range(len(win14)), key=lambda idx: win14[idx].high)
    pk14 = win14[pk_idx].high
    if peak_price_48h is not None and peak_price_48h.is_finite() and peak_price_48h > pk14:
        pk14 = peak_price_48h
    pre_low14 = min(c.low for c in win14[: pk_idx + 1])
    lo14 = min(min(c.low for c in win14), close_now)
    if pk14 <= ZERO or pre_low14 <= ZERO:
        return None, None, None
    pump_14d = ((pk14 / pre_low14 - Decimal("1")) * HUNDRED).quantize(Decimal("0.01"))
    dd_14d = ((close_now / pk14 - Decimal("1")) * HUNDRED).quantize(Decimal("0.01"))
    pos_14d = (
        ((close_now - lo14) / (pk14 - lo14)).quantize(Decimal("0.0001"))
        if pk14 > lo14
        else ZERO
    )
    return pump_14d, dd_14d, pos_14d


def has_verified_pbu_prior_pump(pre_peak_pump_pct: Decimal | float | int | None) -> bool:
    """The Watchlist requires a recent 72-hour pump of at least 20%."""
    if not isinstance(pre_peak_pump_pct, (Decimal, int, float)) or isinstance(pre_peak_pump_pct, bool):
        return False
    pump = Decimal(str(pre_peak_pump_pct))
    return pump.is_finite() and pump >= PBU_GRADUATION_MIN_PRIOR_PUMP_PCT


def has_verified_pbu_net_pump(
    net_pump_vs_72h_open_pct: Decimal | float | int | str | None,
    *,
    min_pct: Decimal = PBU_NET_PUMP_VS_72H_OPEN_MIN_PCT,
) -> bool | None:
    """Return True/False when `h48` vs 72h-open net pump is recorded, else None (legacy rows).

    Distinguishes true top-gainer blow-off peaks from dead-cat bounces inside a deeper crash.
    """
    if net_pump_vs_72h_open_pct is None or isinstance(net_pump_vs_72h_open_pct, bool):
        return None
    try:
        val = Decimal(str(net_pump_vs_72h_open_pct))
    except Exception:
        return None
    if not val.is_finite():
        return None
    return val >= min_pct


def is_actionable_pbu_watchlist_stage(row: Mapping[str, Any]) -> bool:
    """Return True iff a staged PBU candidate is a fresh unified post-blowoff top gainer coiled near 1H EMA20."""
    if row.get("stage") != PbuFunnelStage.EXHAUSTION_STAGING.value:
        return False
    if row.get("reason") != "awaiting_ordered_ema20_retest":
        return False
    # Require a recent blow-off pump. The legacy 14-day metric is display history.
    pump_val = row.get("pre_peak_pump_pct")
    if not has_verified_pbu_prior_pump(pump_val):
        return False
    # Block dead-cat bounces inside deeper crashes (h48 < open_72h * 1.15) and stale lower-highs
    # (h48 < max_high_98h * 0.90) from the main Watchlist.
    if has_verified_pbu_net_pump(row.get("net_pump_vs_72h_open_pct")) is False:
        return False
    if has_verified_pbu_peak_98h_freshness(row.get("peak_vs_98h_high_ratio")) is False:
        return False
    rsi_val = row.get("rsi_1h")
    if isinstance(rsi_val, (int, float)) and rsi_val < 30.0:
        return False
    dd_val = row.get("drawdown_from_peak_pct")
    if isinstance(dd_val, (int, float)) and Decimal(str(dd_val)) < PBU_WATCHLIST_STAGE_MIN_DRAWDOWN_PCT:
        return False
    rel_btc = row.get("rel_ret_6h_vs_btc")
    if isinstance(rel_btc, (int, float)) and Decimal(str(rel_btc)) >= PBU_GRADUATION_MAX_REL_6H_PP:
        return False
    last_px = row.get("last_price")
    ema20 = row.get("ema20_1h")
    if (
        isinstance(last_px, (int, float))
        and isinstance(ema20, (int, float))
        and last_px > 0
        and ema20 > 0
    ):
        below_ema20_pct = (ema20 - last_px) / ema20 * 100.0
        eff_pump = Decimal(str(pump_val))
        max_below = (
            PBU_WATCHLIST_STAGE_BLOWOFF_MAX_BELOW_EMA20_PCT
            if eff_pump >= DEFAULT_PBU_POLICY.steep_blowoff_min_pump_pct
            else PBU_WATCHLIST_STAGE_MAX_BELOW_EMA20_PCT
        )
        if Decimal(str(below_ema20_pct)) > max_below:
            return False
    return True


def _pbu_remaining_net_rr(
    *,
    reference_price: Decimal,
    stop_price: Decimal,
    target_price: Decimal,
) -> Decimal | None:
    if not all(v.is_finite() and v > ZERO for v in (reference_price, stop_price, target_price)):
        return None
    if not target_price < reference_price < stop_price:
        return None
    friction = reference_price * PBU_GRADUATION_FRICTION
    denom = stop_price - reference_price + friction
    if denom <= ZERO:
        return None
    return ((reference_price - target_price - friction) / denom).quantize(Decimal("0.01"))


def evaluate_pbu_radar_graduation(
    episode: PbuWatchEpisode,
    *,
    current_policy_version: str,
    now: datetime,
) -> tuple[str, str, Decimal | None]:
    """Classify the PBU Watchlist projection. Radar qualification belongs to the short screener."""
    if episode.state is not PbuWatchState.WATCHING:
        return "RESOLVED", f"episode_{episode.state.value}", None
    ref_now = now.astimezone(UTC)
    rem_rr = _pbu_remaining_net_rr(
        reference_price=episode.latest_price,
        stop_price=episode.stop_price,
        target_price=episode.target_price,
    )
    if (
        episode.policy_version != current_policy_version
        or not episode.coverage_complete
        or episode.updated_at > ref_now
        or ref_now - episode.updated_at > timedelta(minutes=75)
        or episode.minute_expiry_pending
        or ref_now >= episode.expires_at
    ):
        return "SHADOW_ONLY", "coverage_or_policy_ineligible", rem_rr
    if episode.breakdown_trigger is None:
        return "SHADOW_ONLY", "no_frozen_breakdown_trigger", rem_rr
    if not has_verified_pbu_prior_pump(episode.pre_peak_pump_pct):
        return "SHADOW_ONLY", "prior_pump_below_threshold", rem_rr
    if has_verified_pbu_net_pump(episode.net_pump_vs_72h_open_pct) is False:
        return "SHADOW_ONLY", "dead_cat_bounce_below_net_72h_pump", rem_rr
    if has_verified_pbu_peak_98h_freshness(episode.peak_vs_98h_high_ratio) is False:
        return "SHADOW_ONLY", "stale_lower_high_below_98h_peak", rem_rr
    if (
        episode.rel_ret_6h_vs_btc is not None
        and episode.rel_ret_6h_vs_btc >= PBU_GRADUATION_MAX_REL_6H_PP
    ):
        return "SHADOW_ONLY", "rebound_veto_rel6h_above_3pp", rem_rr
    if rem_rr is None or rem_rr < PBU_GRADUATION_MIN_LIVE_NET_RR:
        return "SHADOW_ONLY", "remaining_net_rr_below_1_25", rem_rr
    risk_dist = episode.stop_price - episode.entry_price
    if risk_dist > ZERO and episode.latest_price > episode.entry_price + Decimal("0.50") * risk_dist:
        return "SHADOW_ONLY", "adverse_squeeze_over_0_5r", rem_rr
    if episode.breakdown_observation is not None:
        return "WATCHLIST", "breakdown_recorded_awaiting_independent_radar_qualification", rem_rr
    return "WATCHLIST", "awaiting_closed_bar_breakdown", rem_rr


def pbu_radar_lane(
    episode: PbuWatchEpisode,
    *,
    current_policy_version: str,
    now: datetime,
) -> str:
    """Classify PBU episode into graduation lane (`WATCHLIST` | `SHADOW_ONLY` | `RESOLVED`)."""
    lane, _, _ = evaluate_pbu_radar_graduation(
        episode, current_policy_version=current_policy_version, now=now
    )
    return lane


def build_pbu_episode_checklist(
    episode: PbuWatchEpisode,
    *,
    current_policy_version: str,
    now: datetime,
) -> list[dict[str, Any]]:
    """Build 5-gate institutional verification checklist for a confirmed PBU short episode."""
    ref_now = now.astimezone(UTC)
    lane, grad_reason, rem_rr = evaluate_pbu_radar_graduation(
        episode, current_policy_version=current_policy_version, now=ref_now
    )
    track_label = episode.track.value.replace("_", " ").title()
    ema80_note = (
        "Below 1H EMA80"
        if episode.below_ema80 is True
        else "Above 1H EMA80"
        if episode.below_ema80 is False
        else "EMA80 warmup"
    )
    htf_dd_note = (
        f" · 14d DD {float(episode.htf_dd_14d_pct):.1f}%"
        if episode.htf_dd_14d_pct is not None
        else ""
    )
    gate1_ok = episode.policy_version == current_policy_version
    gate1 = {
        "title": "HTF Bearish Structure",
        "passed": gate1_ok,
        "status": "passed" if gate1_ok else "unknown",
        "detail": (
            f"{track_label} · Peak DD {float(episode.drawdown_from_peak_pct):.1f}%{htf_dd_note} · "
            f"48h Range {float(episode.range_48h_pct):.1f}% · {ema80_note}"
        ),
    }

    rsi_txt = f"1H RSI {float(episode.rsi_1h):.1f}" if episode.rsi_1h is not None else "1H RSI N/A"
    rvol_txt = (
        f"12h RVOL {float(episode.breakdown_rvol_12h):.2f}×"
        if episode.breakdown_rvol_12h is not None
        else "12h RVOL N/A"
    )
    retest_ema = (
        f" · Retest EMA20 ${episode.breakdown_trigger.retest_ema20}"
        if episode.breakdown_trigger is not None
        else ""
    )
    gate2 = {
        "title": "Ordered EMA20 Retest",
        "passed": True,
        "status": "passed",
        "detail": (
            f"Green bounce touched 1H EMA20 + red rejection · {rsi_txt} · {rvol_txt}{retest_ema}"
        ),
    }

    is_tier_a = episode.conviction_tier == "tier_a"
    has_prior_pump = has_verified_pbu_prior_pump(episode.pre_peak_pump_pct)
    net_pump_check = has_verified_pbu_net_pump(episode.net_pump_vs_72h_open_pct)
    dead_cat_bounce = net_pump_check is False
    stale_lower_high = has_verified_pbu_peak_98h_freshness(episode.peak_vs_98h_high_ratio) is False
    decay_txt = (
        f"Vol decay {float(episode.volume_decay_ratio):.2f}×"
        if episode.volume_decay_ratio is not None
        else "Vol decay N/A"
    )
    btc_txt = (
        f"6h vs BTC {float(episode.rel_ret_6h_vs_btc):+.1f} pp"
        if episode.rel_ret_6h_vs_btc is not None
        else "6h vs BTC N/A"
    )
    net_72h_txt = (
        f" · 72h net {float(episode.net_pump_vs_72h_open_pct):+.1f}%"
        if episode.net_pump_vs_72h_open_pct is not None
        else ""
    )
    pk_98h_txt = (
        f" · 98h peak {float(episode.peak_vs_98h_high_ratio):.2f}×"
        if episode.peak_vs_98h_high_ratio is not None
        else ""
    )
    pump_txt = (
        f"Pump +{float(episode.pre_peak_pump_pct):.1f}%{net_72h_txt}{pk_98h_txt} (14d +{float(episode.htf_pump_14d_pct):.1f}%)"
        if episode.htf_pump_14d_pct is not None
        else f"Pump +{float(episode.pre_peak_pump_pct):.1f}%{net_72h_txt}{pk_98h_txt}"
    )
    rebound_vetoed = (
        episode.rel_ret_6h_vs_btc is not None
        and episode.rel_ret_6h_vs_btc >= PBU_GRADUATION_MAX_REL_6H_PP
    )
    gate3_ok = has_prior_pump and not dead_cat_bounce and not stale_lower_high and not rebound_vetoed
    gate3 = {
        "title": "Tier-A Blow-Off & Rebound Guard",
        "passed": gate3_ok,
        "status": "passed" if gate3_ok else "failed",
        "detail": (
            f"Rebound veto (>= +3pp vs BTC) · {btc_txt} · {pump_txt} · {decay_txt}"
            if rebound_vetoed
            else (
                f"Dead-cat bounce (72h net < +15%) · {pump_txt} · {decay_txt} · {btc_txt}"
                if dead_cat_bounce
                else (
                    f"Stale lower-high (98h peak ratio < 0.90) · {pump_txt} · {decay_txt} · {btc_txt}"
                    if stale_lower_high
                    else f"{'TIER A' if is_tier_a else 'TIER B'} · {pump_txt} · {decay_txt} · {btc_txt}"
                )
            )
        ),
    }

    has_trigger = episode.breakdown_trigger is not None
    risk_dist = episode.stop_price - episode.entry_price
    adverse_squeezed = (
        risk_dist > ZERO and episode.latest_price > episode.entry_price + Decimal("0.50") * risk_dist
    )
    rr_ok = rem_rr is not None and rem_rr >= PBU_GRADUATION_MIN_LIVE_NET_RR
    rr_txt = f"Live Net R:R {float(rem_rr):.2f}:1" if rem_rr is not None else "Live Net R:R N/A"
    gate4_ok = has_trigger and rr_ok and not adverse_squeezed
    gate4 = {
        "title": "Frozen Bracket & Actionable R:R",
        "passed": gate4_ok,
        "status": "passed" if gate4_ok else ("unknown" if not has_trigger else "failed"),
        "detail": (
            f"Adverse squeeze > 0.50R toward stop · 1H Shelf ${episode.breakdown_trigger.price} · "
            f"Risk {float(episode.risk_fraction * HUNDRED):.1f}%"
            if adverse_squeezed and episode.breakdown_trigger is not None
            else (
                f"1H Shelf ${episode.breakdown_trigger.price} · {rr_txt} (>= 1.25) · "
                f"Risk {float(episode.risk_fraction * HUNDRED):.1f}%"
                if episode.breakdown_trigger is not None
                else (
                    f"Legacy pre-trigger record · {rr_txt} · "
                    f"Risk {float(episode.risk_fraction * HUNDRED):.1f}%"
                )
            )
        ),
    }

    gate5 = {
        "title": "Independent Radar Qualification",
        "passed": False,
        "status": "unknown" if episode.state is PbuWatchState.WATCHING else "failed",
        "detail": grad_reason.replace("_", " "),
    }

    return [gate1, gate2, gate3, gate4, gate5]


def build_pbu_stage_checklist(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Build 5-gate verification checklist for a staged (`exhaustion_staging` / `early_watch`) PBU item."""
    is_staging = row.get("stage") == PbuFunnelStage.EXHAUSTION_STAGING.value
    reason = str(row.get("reason") or "awaiting_confirmation").replace("_", " ")
    dd = row.get("drawdown_from_peak_pct")
    rng = row.get("range_48h_pct")
    rsi_val = row.get("rsi_1h")
    btc_val = row.get("rel_ret_6h_vs_btc")
    proj_trigger = row.get("projected_trigger")
    risk_pct = row.get("risk_pct")
    htf_dd = row.get("htf_dd_14d_pct")
    htf_dd_txt = f" · 14d DD {htf_dd:.1f}%" if isinstance(htf_dd, (int, float)) else ""

    is_pre_loser_stage = row.get("track") == PbuTrack.PRE_LOSER_TREND_BREAK.value
    gate1 = {
        "title": "HTF Bearish Structure",
        "passed": is_staging,
        "status": "passed" if is_staging else "failed",
        "detail": (
            f"Pre-Loser Trend Break (< 1H EMA20 & Peak-AVWAP) · Peak DD {dd}%{htf_dd_txt} · 48h Range {rng}%"
            if is_staging and is_pre_loser_stage
            else (
                f"Below 1H EMA20/EMA50 & 24h VWAP · Peak DD {dd}%{htf_dd_txt} · 48h Range {rng}%"
                if is_staging
                else f"Early Watch · Peak DD {dd}%{htf_dd_txt} · 48h Range {rng}% · {reason}"
            )
        ),
    }
    gate2 = {
        "title": "Ordered EMA20 Retest",
        "passed": False,
        "status": "failed",
        "detail": (
            f"Pending ({reason})"
            + (f" · 1H RSI {rsi_val}" if rsi_val is not None else "")
        ),
    }
    pump_val = row.get("pre_peak_pump_pct")
    htf_pump_val = row.get("htf_pump_14d_pct")
    vol_dec = row.get("volume_decay_ratio")
    below_ema80 = row.get("below_ema80")
    is_tier_a = (
        row.get("conviction_tier") == "tier_a"
        or (
            below_ema80 is True
            and isinstance(vol_dec, (int, float))
            and Decimal(str(vol_dec)) <= DEFAULT_PBU_POLICY.tier_a_max_volume_decay
        )
    )
    has_pump = has_verified_pbu_prior_pump(pump_val)
    net_pump_val = row.get("net_pump_vs_72h_open_pct")
    dead_cat_bounce = has_verified_pbu_net_pump(net_pump_val) is False
    peak_98h_val = row.get("peak_vs_98h_high_ratio")
    stale_lower_high = has_verified_pbu_peak_98h_freshness(peak_98h_val) is False
    rebound_vetoed = isinstance(btc_val, (int, float)) and Decimal(str(btc_val)) >= PBU_GRADUATION_MAX_REL_6H_PP
    gate3_ok = (
        is_staging
        and has_pump
        and not dead_cat_bounce
        and not stale_lower_high
        and not rebound_vetoed
        and row.get("reason") not in ("broad_market_rally_guard", "market_breadth_unavailable")
    )
    net_txt = f" · 72h net {net_pump_val:+.1f}%" if isinstance(net_pump_val, (int, float)) else ""
    pk98_txt = f" · 98h peak {peak_98h_val:.2f}×" if isinstance(peak_98h_val, (int, float)) else ""
    pump_txt = (
        f"Pump +{pump_val:.1f}%{net_txt}{pk98_txt} (14d +{htf_pump_val:.1f}%)"
        if isinstance(pump_val, (int, float)) and isinstance(htf_pump_val, (int, float))
        else f"Pump +{pump_val:.1f}%{net_txt}{pk98_txt}"
        if isinstance(pump_val, (int, float))
        else "Pump N/A"
    )
    dec_txt = f"Vol decay {vol_dec:.2f}×" if isinstance(vol_dec, (int, float)) else "Vol decay N/A"
    btc_txt = f"6h vs BTC {btc_val:+.1f} pp" if isinstance(btc_val, (int, float)) else "6h vs BTC N/A"
    gate3 = {
        "title": "Tier-A Blow-Off & Rebound Guard",
        "passed": gate3_ok,
        "status": "passed" if gate3_ok else ("unknown" if row.get("reason") == "market_breadth_unavailable" else "failed"),
        "detail": (
            f"Dead-cat bounce (72h net < +15%) · {pump_txt} · {dec_txt} · {btc_txt}"
            if dead_cat_bounce
            else (
                f"Stale lower-high (98h peak ratio < 0.90) · {pump_txt} · {dec_txt} · {btc_txt}"
                if stale_lower_high
                else f"{'TIER A' if is_tier_a else 'TIER B'} · {pump_txt} · {dec_txt} · {btc_txt}"
            )
        ),
    }
    has_proj = isinstance(proj_trigger, (int, float)) and proj_trigger > 0
    gate4 = {
        "title": "Frozen Bracket & Actionable R:R",
        "passed": False,
        "status": "unknown" if has_proj else "failed",
        "detail": (
            f"Projected 1H shelf ${proj_trigger} · Est. risk {risk_pct}% (freezes on EMA20 rejection)"
            if has_proj
            else "Bracket freezes once ordered EMA20 retest & rejection confirm"
        ),
    }
    gate5 = {
        "title": "Independent Radar Qualification",
        "passed": False,
        "status": "unknown",
        "detail": "Awaiting an EMA20 rejection and independent short qualification",
    }
    return [gate1, gate2, gate3, gate4, gate5]


def compute_market_breadth_24h_pct(quotes: Mapping[str, Quote]) -> Decimal | None:
    """Compute the percentage of fresh USD-M quotes that are positive over the last 24 hours."""
    total = 0
    up = 0
    for q in quotes.values():
        chg = q.price_change_pct_24h
        if chg is None or not chg.is_finite():
            continue
        total += 1
        if chg > ZERO:
            up += 1
    if total == 0:
        return None
    return (Decimal(str(up)) / Decimal(str(total)) * HUNDRED).quantize(Decimal("0.1"))


def evaluate_pbu_candidate(
    symbol: str,
    candles_1h: Sequence[Candle],
    *,
    now: datetime,
    quote: Quote | None,
    tick_size: Decimal,
    policy: PbuWatchPolicy = DEFAULT_PBU_POLICY,
    market_breadth_24h_pct: Decimal | None = None,
    btc_ret_6h_pct: Decimal | None = None,
    btc_below_1h_ema20: bool | None = None,
    btc_1h_ema20_known: bool = False,
) -> PbuEvaluation:
    """Evaluate causal Short Watchlist -> Confirmed Short funnel (`v4` Ordered Retest or legacy `v2`)."""
    if now.tzinfo is None or now.utcoffset() is None:
        return PbuEvaluation(symbol=symbol, qualified=False, reason="naive_evaluation_time")
    ref_now = now.astimezone(UTC)
    if not tick_size.is_finite() or tick_size <= ZERO:
        return PbuEvaluation(symbol=symbol, qualified=False, reason="invalid_tick_size")
    if not _is_fresh_liquid_quote(quote, ref_now, policy):
        return PbuEvaluation(symbol=symbol, qualified=False, reason="quote_unavailable_or_illiquid")
    assert quote is not None

    bars = _validated_closed_1h_bars(candles_1h, ref_now)
    if len(bars) < policy.min_closed_1h_bars:
        return PbuEvaluation(symbol=symbol, qualified=False, reason="insufficient_1h_history")

    win48 = bars[-48:]
    peak_offset = max(range(len(win48)), key=lambda idx: win48[idx].high)
    h48 = win48[peak_offset].high
    l48 = min(c.low for c in win48)
    close_now = bars[-1].close
    if l48 <= ZERO or h48 <= l48 or close_now <= ZERO:
        return PbuEvaluation(symbol=symbol, qualified=False, reason="degenerate_48h_range")

    hours_since_peak = (len(win48) - 1) - peak_offset
    # Measure prior pump into the 48h peak from a window beginning up to 72h before evaluation
    # (uses shorter available closed 1H history when len(bars) < 72; see PBU_PRIOR_PUMP_WINDOW_SPEC).
    peak_global_idx = len(bars) - 48 + peak_offset
    pre_start = max(0, len(bars) - 72)
    pre_peak_bars = bars[pre_start : peak_global_idx + 1]
    pre_peak_low = min((c.low for c in pre_peak_bars), default=l48)
    pre_peak_pump_pct = (
        (h48 / pre_peak_low - Decimal("1")) * HUNDRED if pre_peak_low > ZERO else ZERO
    )
    # Require full contiguous 72h / 98h history before populating labeled net-72h and 98h-ratio
    # metrics; shorter or gapped history stays explicitly `None` (unknown) rather than mislabeled.
    net_pump_vs_72h_open_pct: Decimal | None = None
    if len(bars) >= 72:
        span_72h_s = (bars[-1].opened_at - bars[-72].opened_at).total_seconds()
        open_72h = bars[-72].open
        if abs(span_72h_s - 71 * 3600) <= 2 and open_72h.is_finite() and open_72h > ZERO:
            net_pump_vs_72h_open_pct = ((h48 / open_72h - Decimal("1")) * HUNDRED).quantize(
                Decimal("0.01")
            )
    peak_vs_98h_high_ratio: Decimal | None = None
    if len(bars) >= 98:
        span_98h_s = (bars[-1].opened_at - bars[-98].opened_at).total_seconds()
        max_high_98h = max((c.high for c in bars[-98:]), default=h48)
        if abs(span_98h_s - 97 * 3600) <= 2 and max_high_98h.is_finite() and max_high_98h > ZERO:
            peak_vs_98h_high_ratio = (h48 / max_high_98h).quantize(Decimal("0.0001"))

    range_48h_pct = (h48 / l48 - Decimal("1")) * HUNDRED
    drawdown_pct = (close_now / h48 - Decimal("1")) * HUNDRED
    pos_48h = (close_now - l48) / (h48 - l48)
    sma_24h = sum((c.close for c in bars[-24:]), ZERO) / Decimal("24")
    ret_1h_pct = (close_now / bars[-2].close - Decimal("1")) * HUNDRED
    ret_4h_pct = (close_now / bars[-5].close - Decimal("1")) * HUNDRED

    closes = [c.close for c in bars]
    ema20_series = ema(closes, 20)
    ema20_1h = ema20_series[-1]
    ema50_1h = ema(closes, 50)[-1]
    ema80_1h = ema(closes, 80)[-1] if len(closes) >= 80 else None
    peak_avwap = _compute_vwap(win48[peak_offset:])
    vwap_24h = _compute_vwap(bars[-24:])
    ret_6h_pct = (
        (close_now / bars[-7].close - Decimal("1")) * HUNDRED
        if len(bars) >= 7 and bars[-7].close > ZERO
        else None
    )
    rel_ret_6h_vs_btc = (
        ret_6h_pct - btc_ret_6h_pct
        if ret_6h_pct is not None and btc_ret_6h_pct is not None
        else None
    )

    # Momentum & volume-dynamics telemetry (and 1H MACD falling confirmation gate)
    _, _, macd_hist_series = macd(closes)
    macd_hist_1h = macd_hist_series[-1]
    macd_hist_1h_prev = macd_hist_series[-2]
    macd_1h_falling = macd_hist_1h < macd_hist_1h_prev

    rsi_series = rsi(closes, 14)
    rsi_1h = rsi_series[-1]
    rsi_peak_48h = max(rsi_series[-48:])
    rsi_drop_from_peak_48h = rsi_1h - rsi_peak_48h

    def _bar_turnover(bar: Candle) -> Decimal:
        return bar.quote_volume if bar.quote_volume > ZERO else bar.volume * bar.close

    prev_12h_turn = sum((_bar_turnover(c) for c in bars[-13:-1]), ZERO) / Decimal("12")
    breakdown_rvol_12h = (
        _bar_turnover(bars[-1]) / prev_12h_turn if prev_12h_turn > ZERO else Decimal("1")
    )
    pk_vol_win = win48[max(0, peak_offset - 1) : min(len(win48), peak_offset + 3)]
    pk_avg_turn = (
        sum((_bar_turnover(c) for c in pk_vol_win), ZERO) / Decimal(str(len(pk_vol_win)))
        if pk_vol_win
        else ZERO
    )
    rec4_avg_turn = sum((_bar_turnover(c) for c in bars[-4:]), ZERO) / Decimal("4")
    volume_decay_ratio = rec4_avg_turn / pk_avg_turn if pk_avg_turn > ZERO else Decimal("1")

    # Track-2 structural signals: failed 4h lower high & 12h swing-low breakdown
    h4_recent = max(c.high for c in bars[-4:])
    lh_vs_peak_pct = (h4_recent / h48 - Decimal("1")) * HUNDRED
    prior_12h_bars = bars[-(policy.track2_swing_low_lookback_hours + 1) : -1]
    prior_12h_low = min(c.low for c in prior_12h_bars)
    broke_12h_low = close_now < prior_12h_low

    has_prior_pump = pre_peak_pump_pct >= policy.min_prior_pump_pct
    has_high_vol_range = range_48h_pct >= policy.min_range_48h_pct

    preview_levels = compute_pbu_stage_preview_levels(
        bars=bars, quote=quote, tick_size=tick_size, policy=policy
    )
    base_kwargs: dict[str, Any] = {
        "symbol": symbol,
        "peak_price": h48,
        "hours_since_peak": hours_since_peak,
        "pre_peak_pump_pct": pre_peak_pump_pct,
        "net_pump_vs_72h_open_pct": net_pump_vs_72h_open_pct,
        "peak_vs_98h_high_ratio": peak_vs_98h_high_ratio,
        "range_48h_pct": range_48h_pct,
        "drawdown_from_peak_pct": drawdown_pct,
        "pos_in_range_48h": pos_48h,
        "ret_1h_pct": ret_1h_pct,
        "ret_4h_pct": ret_4h_pct,
        "sma_24h": sma_24h,
        "ema20_1h": ema20_1h,
        "dist_below_1h_ema20_pct": compute_pbu_rejection_ema20_distance_pct(close_now, ema20_1h),
        "market_breadth_24h_pct": (
            market_breadth_24h_pct.quantize(Decimal("0.01"))
            if market_breadth_24h_pct is not None and market_breadth_24h_pct.is_finite()
            else None
        ),
        "ema50_1h": ema50_1h,
        "ema80_1h": ema80_1h,
        "peak_avwap": peak_avwap,
        "vwap_24h": vwap_24h,
        "quote_volume_24h": quote.quote_volume_24h,
        "breakdown_rvol_12h": breakdown_rvol_12h,
        "volume_decay_ratio": volume_decay_ratio,
        "rsi_1h": rsi_1h,
        "rsi_drop_from_peak_48h": rsi_drop_from_peak_48h,
        "macd_hist_1h": macd_hist_1h,
        "macd_1h_falling": macd_1h_falling,
        "rel_ret_6h_vs_btc": rel_ret_6h_vs_btc,
        "projected_levels": preview_levels,
    }

    # Evaluate confirmation according to `policy.confirmation_mode`.
    if policy.confirmation_mode == "htf_failed_retest":
        ret_24h_pct = (
            (close_now / bars[-25].close - Decimal("1")) * HUNDRED
            if len(bars) >= 25 and bars[-25].close > ZERO
            else ZERO
        )
        htf_bearish_stack = close_now < ema20_1h < ema50_1h
        ema20_falling_3 = (
            len(ema20_series) >= 4
            and ema20_series[-1] < ema20_series[-2] < ema20_series[-3] < ema20_series[-4]
        )
        steep_blowoff_collapse = (
            policy.allow_steep_blowoff_ema_lag
            and not htf_bearish_stack
            and pre_peak_pump_pct >= policy.steep_blowoff_min_pump_pct
            and close_now < ema20_1h
            and close_now < ema50_1h
            and (ema80_1h is not None and close_now < ema80_1h)
            and ema20_falling_3
        )
        below_vwap_24h = close_now < vwap_24h
        has_retest_volatility = range_48h_pct >= policy.retest_min_range_48h_pct
        remaining_pump_above_base_pct = (
            (close_now / pre_peak_low - Decimal("1")) * HUNDRED if pre_peak_low > ZERO else ZERO
        )
        rejected_red = bars[-1].close < bars[-1].open and close_now < bars[-2].close
        retest_index = None
        if policy.require_ordered_green_ema20_touch:
            # Causal ordered retest: the SAME prior green candle (t-3..t-1) must touch its
            # contemporaneous 1H EMA20 before the red rejection bar t.
            retest_index = next(
                (
                    idx
                    for idx in range(len(bars) - 2, len(bars) - 5, -1)
                    if bars[idx].close > bars[idx].open
                    and bars[idx].high >= ema20_series[idx] * policy.retest_ema20_tolerance
                ),
                None,
            )
            retest_ok = retest_index is not None and rejected_red
            fail_retest_reason = "awaiting_ordered_ema20_retest"
        else:
            recent_high_3h = max(c.high for c in bars[-3:])
            touched_ema20 = recent_high_3h >= ema20_1h * policy.retest_ema20_tolerance
            had_green_bounce = any(c.close > c.open for c in bars[-4:-1])
            retest_ok = touched_ema20 and had_green_bounce and rejected_red
            fail_retest_reason = "awaiting_failed_ema20_retest"

        if (
            (htf_bearish_stack or steep_blowoff_collapse)
            and below_vwap_24h
            and ret_24h_pct < ZERO
            and has_retest_volatility
        ):
            if policy.enforce_prior_blowoff_pump_enrollment and not has_verified_pbu_prior_pump(
                pre_peak_pump_pct
            ):
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.UNQUALIFIED,
                    reason="no_prior_blowoff_pump_72h",
                    **base_kwargs,
                )
            if policy.enforce_dead_cat_and_stale_peak_enrollment:
                if has_verified_pbu_net_pump(net_pump_vs_72h_open_pct) is not True:
                    return PbuEvaluation(
                        qualified=False,
                        stage=PbuFunnelStage.UNQUALIFIED,
                        reason="dead_cat_net_pump_72h_below_15pct",
                        **base_kwargs,
                    )
                if has_verified_pbu_peak_98h_freshness(peak_vs_98h_high_ratio) is not True:
                    return PbuEvaluation(
                        qualified=False,
                        stage=PbuFunnelStage.UNQUALIFIED,
                        reason="stale_peak_98h_ratio_below_090",
                        **base_kwargs,
                    )
            support_floor_unwound = policy.htf_min_drawdown_pct is not None and (
                (
                    drawdown_pct < policy.htf_min_drawdown_pct
                    and remaining_pump_above_base_pct
                    < policy.htf_deep_drawdown_min_remaining_pump_pct
                )
                or (
                    drawdown_pct <= Decimal("-30.0")
                    and remaining_pump_above_base_pct < Decimal("15.0")
                )
            )
            if support_floor_unwound:
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.UNQUALIFIED,
                    reason="support_floor_already_unwound",
                    **base_kwargs,
                )
            if (
                policy.htf_max_volume_decay is not None
                and volume_decay_ratio > policy.htf_max_volume_decay
            ):
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.EXHAUSTION_STAGING,
                    reason="volume_not_decayed_above_060",
                    **base_kwargs,
                )
            if (
                policy.enforce_rebound_veto_enrollment
                and rel_ret_6h_vs_btc is not None
                and rel_ret_6h_vs_btc >= PBU_GRADUATION_MAX_REL_6H_PP
            ):
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.EXHAUSTION_STAGING,
                    reason="rebound_veto_rel6h_above_3pp",
                    **base_kwargs,
                )
            if rsi_1h < policy.retest_min_rsi_1h:
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.EXHAUSTION_STAGING,
                    reason="oversold_awaiting_bounce",
                    **base_kwargs,
                )
            if policy.require_known_market_breadth and market_breadth_24h_pct is None:
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.EXHAUSTION_STAGING,
                    reason="market_breadth_unavailable",
                    **base_kwargs,
                )
            if (
                market_breadth_24h_pct is not None
                and market_breadth_24h_pct > policy.max_market_breadth_24h_pct
            ):
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.EXHAUSTION_STAGING,
                    reason="broad_market_rally_guard",
                    **base_kwargs,
                )
            if policy.require_btc_below_1h_ema20_htf:
                if not btc_1h_ema20_known or btc_below_1h_ema20 is None:
                    return PbuEvaluation(
                        qualified=False,
                        stage=PbuFunnelStage.EXHAUSTION_STAGING,
                        reason="btc_1h_ema20_unavailable",
                        **base_kwargs,
                    )
                if btc_below_1h_ema20 is False:
                    return PbuEvaluation(
                        qualified=False,
                        stage=PbuFunnelStage.EXHAUSTION_STAGING,
                        reason="btc_above_1h_ema20_headwind",
                        **base_kwargs,
                    )

            if not retest_ok:
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.EXHAUSTION_STAGING,
                    reason=fail_retest_reason,
                    **base_kwargs,
                )
            if policy.require_macd_1h_falling and not macd_1h_falling:
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.EXHAUSTION_STAGING,
                    track=PbuTrack.HTF_DOWNTREND_FAILED_RETEST,
                    reason="macd_1h_not_falling",
                    **base_kwargs,
                )
            bracket, err = _build_pbu_bracket(
                bars=bars, quote=quote, tick_size=tick_size, policy=policy
            )
            if bracket is None:
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.EXHAUSTION_STAGING,
                    track=PbuTrack.HTF_DOWNTREND_FAILED_RETEST,
                    reason=err or "invalid_execution_bracket",
                    **base_kwargs,
                )
            is_tier_a = (
                ema80_1h is not None
                and close_now < ema80_1h
                and volume_decay_ratio <= policy.tier_a_max_volume_decay
            )
            qualified_track = (
                PbuTrack.HTF_DOWNTREND_FAILED_RETEST
                if htf_bearish_stack
                else PbuTrack.FAST_BLOWOFF_FAILURE
            )
            return PbuEvaluation(
                qualified=True,
                stage=PbuFunnelStage.CONFIRMED_SHORT,
                track=qualified_track,
                reason=f"qualified_{qualified_track.value}",
                bracket=bracket,
                conviction_tier="tier_a" if is_tier_a else "tier_b",
                breakdown_trigger=(
                    _freeze_breakdown_trigger(
                        bars[retest_index:], now=ref_now, tick=tick_size,
                        retest_ema20=ema20_series[retest_index], bracket=bracket,
                    )
                    if retest_index is not None else None
                ),
                **base_kwargs,
            )

        # Phase 1 (v5.0 Pre-Loser Trend-Break): catches cooling liquid top gainers (>=+40% pump)
        # that broke 1H EMA20 & Peak-AVWAP with lower high (<= -5%), volume decay (<= 0.45x),
        # and falling 1H EMA20 BEFORE EMA20 crosses < EMA50 and BEFORE 24h return turns red.
        ema20_rolling_down = len(ema20_series) >= 2 and ema20_series[-1] < ema20_series[-2]
        pre_loser_structure = (
            policy.enable_pre_loser_trend_break
            and pre_peak_pump_pct >= policy.pre_loser_min_pump_pct
            and policy.pre_loser_min_hours_since_peak
            <= hours_since_peak
            <= policy.pre_loser_max_hours_since_peak
            and policy.pre_loser_min_drawdown_pct
            <= drawdown_pct
            <= policy.pre_loser_max_drawdown_pct
            and lh_vs_peak_pct <= policy.pre_loser_max_lh_vs_peak_pct
            and close_now < ema20_1h
            and close_now < peak_avwap
            and ema20_rolling_down
            and volume_decay_ratio <= policy.pre_loser_max_volume_decay
        )
        if pre_loser_structure:
            dead_cat_fail = (
                has_verified_pbu_net_pump(net_pump_vs_72h_open_pct) is not True
                if policy.enforce_dead_cat_and_stale_peak_enrollment
                else (
                    net_pump_vs_72h_open_pct is not None
                    and not has_verified_pbu_net_pump(net_pump_vs_72h_open_pct)
                )
            )
            if dead_cat_fail:
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.UNQUALIFIED,
                    reason="dead_cat_net_pump_72h_below_15pct",
                    **base_kwargs,
                )
            stale_peak_fail = (
                has_verified_pbu_peak_98h_freshness(peak_vs_98h_high_ratio) is not True
                if policy.enforce_dead_cat_and_stale_peak_enrollment
                else (
                    peak_vs_98h_high_ratio is not None
                    and not has_verified_pbu_peak_98h_freshness(peak_vs_98h_high_ratio)
                )
            )
            if stale_peak_fail:
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.UNQUALIFIED,
                    reason="stale_peak_98h_ratio_below_090",
                    **base_kwargs,
                )
            if drawdown_pct <= Decimal("-30.0") and remaining_pump_above_base_pct < Decimal("15.0"):
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.UNQUALIFIED,
                    reason="support_floor_already_unwound",
                    **base_kwargs,
                )
            if (
                policy.enforce_rebound_veto_enrollment
                and rel_ret_6h_vs_btc is not None
                and rel_ret_6h_vs_btc >= PBU_GRADUATION_MAX_REL_6H_PP
            ):
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.EXHAUSTION_STAGING,
                    track=PbuTrack.PRE_LOSER_TREND_BREAK,
                    conviction_tier="tier_a",
                    reason="rebound_veto_rel6h_above_3pp",
                    **base_kwargs,
                )
            if rsi_1h < policy.retest_min_rsi_1h:
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.EXHAUSTION_STAGING,
                    track=PbuTrack.PRE_LOSER_TREND_BREAK,
                    conviction_tier="tier_a",
                    reason="oversold_awaiting_bounce",
                    **base_kwargs,
                )
            if policy.require_known_market_breadth and market_breadth_24h_pct is None:
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.EXHAUSTION_STAGING,
                    track=PbuTrack.PRE_LOSER_TREND_BREAK,
                    conviction_tier="tier_a",
                    reason="market_breadth_unavailable",
                    **base_kwargs,
                )
            if (
                market_breadth_24h_pct is not None
                and market_breadth_24h_pct > policy.max_market_breadth_24h_pct
            ):
                rebound_carveout_ok = (
                    pre_peak_pump_pct >= policy.pre_loser_rebound_min_pump_pct
                    and rel_ret_6h_vs_btc is not None
                    and rel_ret_6h_vs_btc <= policy.pre_loser_rebound_max_rel_6h_pp
                )
                if not rebound_carveout_ok:
                    return PbuEvaluation(
                        qualified=False,
                        stage=PbuFunnelStage.EXHAUSTION_STAGING,
                        track=PbuTrack.PRE_LOSER_TREND_BREAK,
                        conviction_tier="tier_a",
                        reason="broad_market_rally_guard",
                        **base_kwargs,
                    )
            if not retest_ok:
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.EXHAUSTION_STAGING,
                    track=PbuTrack.PRE_LOSER_TREND_BREAK,
                    conviction_tier="tier_a",
                    reason=fail_retest_reason,
                    **base_kwargs,
                )
            if not macd_1h_falling:
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.EXHAUSTION_STAGING,
                    track=PbuTrack.PRE_LOSER_TREND_BREAK,
                    conviction_tier="tier_a",
                    reason="pre_loser_macd_1h_not_falling",
                    **base_kwargs,
                )
            bracket, err = _build_pbu_bracket(
                bars=bars, quote=quote, tick_size=tick_size, policy=policy
            )
            if bracket is None:
                return PbuEvaluation(
                    qualified=False,
                    stage=PbuFunnelStage.EXHAUSTION_STAGING,
                    track=PbuTrack.PRE_LOSER_TREND_BREAK,
                    conviction_tier="tier_a",
                    reason=err or "invalid_execution_bracket",
                    **base_kwargs,
                )
            return PbuEvaluation(
                qualified=True,
                stage=PbuFunnelStage.CONFIRMED_SHORT,
                track=PbuTrack.PRE_LOSER_TREND_BREAK,
                reason=f"qualified_{PbuTrack.PRE_LOSER_TREND_BREAK.value}",
                bracket=bracket,
                conviction_tier="tier_a",
                breakdown_trigger=(
                    _freeze_breakdown_trigger(
                        bars[retest_index:],
                        now=ref_now,
                        tick=tick_size,
                        retest_ema20=ema20_series[retest_index],
                        bracket=bracket,
                    )
                    if retest_index is not None
                    else None
                ),
                **base_kwargs,
            )

        # Not in Stage-1 bearish HTF stack: classify Early Watch (prior gainers/volatile) vs Unqualified.
        if not has_retest_volatility and not has_prior_pump:
            return PbuEvaluation(
                qualified=False,
                stage=PbuFunnelStage.UNQUALIFIED,
                reason="range_48h_below_min_volatility",
                **base_kwargs,
            )
        if has_prior_pump or has_high_vol_range:
            return PbuEvaluation(
                qualified=False,
                stage=PbuFunnelStage.EARLY_WATCH,
                reason=(
                    "early_watch_above_htf_trend"
                    if not htf_bearish_stack
                    else "early_watch_awaiting_24h_red_and_vwap"
                ),
                **base_kwargs,
            )
        return PbuEvaluation(
            qualified=False,
            stage=PbuFunnelStage.UNQUALIFIED,
            reason="htf_trend_not_bearish",
            **base_kwargs,
        )

    # Legacy v2/v2.1 3-track mode (retained for A/B replay comparisons).
    matched_track: PbuTrack | None = None
    if (
        has_prior_pump
        and policy.track1_min_hours_since_peak <= hours_since_peak <= policy.track1_max_hours_since_peak
        and policy.track1_min_drawdown_pct <= drawdown_pct <= policy.track1_max_drawdown_pct
        and close_now < ema20_1h
        and close_now < peak_avwap
        and ret_4h_pct < ZERO
        and ret_1h_pct < ZERO
    ):
        matched_track = PbuTrack.FAST_BLOWOFF_FAILURE
    elif (
        has_prior_pump
        and hours_since_peak >= policy.track2_min_hours_since_peak
        and policy.track2_min_drawdown_pct <= drawdown_pct <= policy.track2_max_drawdown_pct
        and lh_vs_peak_pct <= policy.track2_max_lh_vs_peak_pct
        and close_now < ema50_1h
        and broke_12h_low
    ):
        matched_track = PbuTrack.FAILED_LH_12H_BREAKDOWN
    elif (
        has_high_vol_range
        and policy.min_drawdown_from_peak_pct <= drawdown_pct <= policy.max_drawdown_from_peak_pct
        and pos_48h <= policy.max_pos_in_range_48h
        and close_now < sma_24h
        and ret_4h_pct < ZERO
        and ret_1h_pct < ZERO
    ):
        matched_track = PbuTrack.PBU_V6_HIGHVOL40

    if matched_track is not None:
        if policy.require_macd_1h_falling and not macd_1h_falling:
            return PbuEvaluation(
                qualified=False,
                stage=PbuFunnelStage.EXHAUSTION_STAGING,
                track=matched_track,
                reason="macd_1h_not_falling",
                **base_kwargs,
            )
        bracket, err = _build_pbu_bracket(
            bars=bars, quote=quote, tick_size=tick_size, policy=policy
        )
        if bracket is None:
            return PbuEvaluation(
                qualified=False,
                stage=PbuFunnelStage.EXHAUSTION_STAGING,
                track=matched_track,
                reason=err or "invalid_execution_bracket",
                **base_kwargs,
            )
        return PbuEvaluation(
            qualified=True,
            stage=PbuFunnelStage.CONFIRMED_SHORT,
            track=matched_track,
            reason=f"qualified_{matched_track.value}",
            bracket=bracket,
            **base_kwargs,
        )

    # Not confirmed: classify Watchlist Funnel stage cleanly so callers see exact progress.
    if not has_prior_pump and not has_high_vol_range:
        return PbuEvaluation(
            qualified=False,
            stage=PbuFunnelStage.UNQUALIFIED,
            reason="range_48h_below_40pct",
            **base_kwargs,
        )
    if drawdown_pct < policy.min_drawdown_from_peak_pct:
        return PbuEvaluation(
            qualified=False,
            stage=PbuFunnelStage.UNQUALIFIED,
            reason="overextended_capitulation_floor",
            **base_kwargs,
        )
    if (
        has_prior_pump
        and hours_since_peak >= policy.staging_min_hours_since_peak
        and policy.staging_min_drawdown_pct <= drawdown_pct <= policy.staging_max_drawdown_pct
        and close_now < ema20_1h
        and close_now < vwap_24h
    ):
        return PbuEvaluation(
            qualified=False,
            stage=PbuFunnelStage.EXHAUSTION_STAGING,
            reason="staging_below_vwap24_and_ema20",
            **base_kwargs,
        )
    if drawdown_pct > policy.track1_max_drawdown_pct:
        return PbuEvaluation(
            qualified=False,
            stage=PbuFunnelStage.EARLY_WATCH,
            reason="drawdown_not_confirmed",
            **base_kwargs,
        )
    if ret_4h_pct >= ZERO or ret_1h_pct >= ZERO:
        return PbuEvaluation(
            qualified=False,
            stage=PbuFunnelStage.EARLY_WATCH,
            reason="momentum_not_rolling_over",
            **base_kwargs,
        )
    if pos_48h > policy.max_pos_in_range_48h:
        return PbuEvaluation(
            qualified=False,
            stage=PbuFunnelStage.EARLY_WATCH,
            reason="awaiting_breakdown_confirmation",
            **base_kwargs,
        )
    return PbuEvaluation(
        qualified=False,
        stage=PbuFunnelStage.EARLY_WATCH,
        reason="above_24h_sma",
        **base_kwargs,
    )


def create_pbu_episode(
    *,
    symbol: str,
    base_asset: str,
    evaluation: PbuEvaluation,
    now: datetime,
    policy: PbuWatchPolicy = DEFAULT_PBU_POLICY,
    prior_staging_cycles: int = 0,
    evidence_observed_at: datetime | None = None,
    entry_quote: Quote | None = None,
    btc_ema20_1h: Decimal | None = None,
    btc_below_1h_ema20: bool | None = None,
    btc_1h_ema20_missing_reason: str | None = None,
    rsi_1w: Decimal | None = None,
    rsi_1d: Decimal | None = None,
    rsi_1d_peak_7d: Decimal | None = None,
    mtf_rsi_gate_passed: bool | None = None,
    mtf_rsi_missing_reason: str | None = None,
) -> PbuWatchEpisode:
    """Create a fresh shadow PBU watch episode from a qualified multi-track evaluation."""
    if not evaluation.qualified or evaluation.bracket is None or evaluation.track is None:
        raise ValueError("cannot create PBU episode from unqualified evaluation")
    ref_now = now.astimezone(UTC)
    br = evaluation.bracket
    breakdown_trigger = evaluation.breakdown_trigger
    if breakdown_trigger is not None:
        breakdown_trigger = (
            replace(breakdown_trigger, frozen_at=max(ref_now, evidence_observed_at or ref_now))
            if breakdown_trigger.frozen_at == ref_now else None
        )
    below_ema80 = (
        bool(br.entry_price < evaluation.ema80_1h) if evaluation.ema80_1h is not None else None
    )
    entry_bid_price: Decimal | None = None
    entry_spread_bps: Decimal | None = None
    if (
        entry_quote is not None
        and entry_quote.is_valid_book
        and entry_quote.bid.is_finite()
        and entry_quote.bid > ZERO
        and entry_quote.ask.is_finite()
        and entry_quote.ask >= entry_quote.bid
        and entry_quote.observed_at.tzinfo is not None
        and entry_quote.is_fresh_at(
            ref_now,
            max_age_seconds=policy.quote_max_age_seconds,
            max_future_seconds=policy.quote_max_future_seconds,
        )
    ):
        entry_bid_price = entry_quote.bid
        mid_px = (entry_quote.bid + entry_quote.ask) / Decimal("2")
        if mid_px > ZERO:
            entry_spread_bps = (
                (entry_quote.ask - entry_quote.bid) / mid_px * Decimal("10000")
            ).quantize(Decimal("0.01"))
    return PbuWatchEpisode(
        episode_id=str(uuid4()),
        symbol=symbol,
        base_asset=base_asset,
        state=PbuWatchState.WATCHING,
        enrolled_at=ref_now,
        expires_at=ref_now + timedelta(hours=policy.horizon_hours),
        updated_at=ref_now,
        entry_price=br.entry_price,
        stop_price=br.stop_price,
        target_price=br.target_price,
        atr_1h=br.atr_1h,
        risk_fraction=br.risk_fraction,
        range_48h_pct=evaluation.range_48h_pct or ZERO,
        drawdown_from_peak_pct=evaluation.drawdown_from_peak_pct or ZERO,
        pos_in_range_48h=evaluation.pos_in_range_48h or ZERO,
        quote_volume_24h=evaluation.quote_volume_24h or ZERO,
        latest_price=br.entry_price,
        track=evaluation.track,
        peak_price=evaluation.peak_price or ZERO,
        hours_since_peak=evaluation.hours_since_peak or 0,
        pre_peak_pump_pct=evaluation.pre_peak_pump_pct or ZERO,
        net_pump_vs_72h_open_pct=evaluation.net_pump_vs_72h_open_pct,
        peak_vs_98h_high_ratio=evaluation.peak_vs_98h_high_ratio,
        breakdown_rvol_12h=evaluation.breakdown_rvol_12h,
        volume_decay_ratio=evaluation.volume_decay_ratio,
        rsi_1h=evaluation.rsi_1h,
        rsi_drop_from_peak_48h=evaluation.rsi_drop_from_peak_48h,
        macd_hist_1h=evaluation.macd_hist_1h,
        conviction_tier=evaluation.conviction_tier or "tier_b",
        conviction_score_raw=compute_pbu_conviction_score_raw_fields(
            conviction_tier=evaluation.conviction_tier or "tier_b",
            pre_peak_pump_pct=evaluation.pre_peak_pump_pct or ZERO,
            rel_ret_6h_vs_btc=evaluation.rel_ret_6h_vs_btc,
            hours_since_peak=evaluation.hours_since_peak or 0,
            rsi_1h=evaluation.rsi_1h,
            risk_fraction=br.risk_fraction,
        ),
        rel_ret_6h_vs_btc=evaluation.rel_ret_6h_vs_btc,
        below_ema80=below_ema80,
        dist_below_1h_ema20_pct=evaluation.dist_below_1h_ema20_pct,
        enrollment_market_breadth_24h_pct=evaluation.market_breadth_24h_pct,
        btc_ema20_1h=btc_ema20_1h,
        btc_below_1h_ema20=btc_below_1h_ema20,
        btc_1h_ema20_missing_reason=btc_1h_ema20_missing_reason,
        rsi_1w=rsi_1w,
        rsi_1d=rsi_1d,
        rsi_1d_peak_7d=rsi_1d_peak_7d,
        mtf_rsi_gate_passed=mtf_rsi_gate_passed,
        mtf_rsi_missing_reason=mtf_rsi_missing_reason,
        entry_bid_price=entry_bid_price,
        entry_spread_bps=entry_spread_bps,
        partial_t1_075r_t2_25r_state="pending",
        prior_staging_cycles=max(0, int(prior_staging_cycles)),
        current_return_pct=ZERO,
        peak_mfe_pct=ZERO,
        worst_mae_pct=ZERO,
        evaluation_count=1,
        policy_version=policy.version,
        breakdown_trigger=breakdown_trigger,
        htf_pump_14d_pct=evaluation.htf_pump_14d_pct,
        htf_dd_14d_pct=evaluation.htf_dd_14d_pct,
        htf_pos_14d=evaluation.htf_pos_14d,
        admission_policy_id=policy.admission_policy_id,
    )


def _realized_r(
    *,
    entry: Decimal,
    exit_price: Decimal,
    risk_fraction: Decimal,
    friction_fraction: Decimal,
) -> Decimal:
    if entry <= ZERO or risk_fraction <= ZERO:
        return ZERO
    raw_r = (entry - exit_price) / (entry * risk_fraction)
    fee_r = friction_fraction / risk_fraction
    return (raw_r - fee_r).quantize(Decimal("0.001"))


def advance_pbu_episode(
    episode: PbuWatchEpisode,
    *,
    now: datetime,
    quote: Quote | None,
    closed_1h_bars: Sequence[Candle] = (),
    policy: PbuWatchPolicy = DEFAULT_PBU_POLICY,
    evidence_observed_at: datetime | None = None,
    outcome_minutes: PbuOutcomeMinutes | None = None,
) -> PbuWatchEpisode:
    """Advance an active shadow PBU episode using intervening closed 1H bars and fresh quote.

    Conservative barrier ordering: if a single bar touches both stop and target, STOP wins.
    The original frozen bracket (entry/stop/target) is never mutated.
    """
    if episode.state in TERMINAL_PBU_STATES:
        return episode
    if episode.minute_expiry_pending:
        episode = replace(episode, minute_expiry_pending=False)
    ref_now = now.astimezone(UTC)
    enrolled_utc = episode.enrolled_at.astimezone(UTC)
    cutoff = min(ref_now, episode.expires_at)

    # First full 1H candle boundary at or after enrollment.
    if enrolled_utc.minute == 0 and enrolled_utc.second == 0 and enrolled_utc.microsecond == 0:
        expected_first_open = enrolled_utc
    else:
        expected_first_open = enrolled_utc.replace(minute=0, second=0, microsecond=0) + timedelta(
            hours=1
        )

    valid_closed = sorted(
        (
            c
            for c in closed_1h_bars
            if c.closed
            and c.opened_at.tzinfo is not None
            and c.closed_at.tzinfo is not None
            and c.high.is_finite()
            and c.low.is_finite()
            and c.close.is_finite()
            and c.low > ZERO
            and abs((c.closed_at - c.opened_at).total_seconds() - 3600) <= 2
        ),
        key=lambda c: c.closed_at,
    )

    coverage_complete = episode.coverage_complete
    coverage_gap_reason = episode.coverage_gap_reason
    spanning_bar: Candle | None = None
    entry_minutes: tuple[Candle, ...] = ()
    expiry_minutes: tuple[Candle, ...] = ()
    expiry_sample: Candle | None = None
    expiry_minute_failure: str | None = None
    repaired_entry_gap = False

    def touched(bar: Candle) -> bool:
        return bar.high >= episode.stop_price or bar.low <= episode.target_price

    # Off-hour enrollment: once the entry-spanning hour has closed (`cutoff >= expected_first_open`),
    # require that closed bar to be present and unambiguous (1H bars cannot prove whether a stop or
    # target touch inside the entry-spanning hour occurred before or after entry).
    if enrolled_utc < expected_first_open and cutoff >= expected_first_open:
        span_open = expected_first_open - timedelta(hours=1)
        spanning_bar = next(
            (
                bar
                for bar in valid_closed
                if abs((bar.opened_at.astimezone(UTC) - span_open).total_seconds()) <= 2
            ),
            None,
        )
        if outcome_minutes is not None and (
            episode.entry_minute_bars or spanning_bar is None or touched(spanning_bar)
        ):
            minute_bars = closed_minute_window(
                episode.entry_minute_bars or outcome_minutes.entry,
                minute_floor(enrolled_utc), expected_first_open, ref_now,
            )
            if minute_bars and minute_bars[0].opened_at < enrolled_utc and touched(minute_bars[0]):
                coverage_complete = False
                coverage_gap_reason = "entry_minute_barrier_ambiguous"
            elif minute_bars:
                entry_minutes = tuple(bar for bar in minute_bars if bar.opened_at >= enrolled_utc)
                if coverage_gap_reason in ("missing_entry_spanning_1h_bar", "entry_hour_barrier_ambiguous"):
                    repaired_entry_gap = True
                    coverage_complete, coverage_gap_reason = True, None
                episode = replace(episode, entry_minute_bars=minute_bars)
            else:
                coverage_complete = False
                coverage_gap_reason = coverage_gap_reason or (
                    "missing_entry_spanning_1h_bar" if spanning_bar is None else "entry_hour_barrier_ambiguous"
                )
        elif spanning_bar is None:
            coverage_complete = False
            coverage_gap_reason = coverage_gap_reason or "missing_entry_spanning_1h_bar"
        elif (
            spanning_bar.high >= episode.stop_price
            or spanning_bar.low <= episode.target_price
        ):
            coverage_complete = False
            coverage_gap_reason = coverage_gap_reason or "entry_hour_barrier_ambiguous"
    else:
        for bar in valid_closed:
            b_open = bar.opened_at.astimezone(UTC)
            b_close = bar.closed_at.astimezone(UTC)
            if b_open < enrolled_utc < b_close and (
                bar.high >= episode.stop_price or bar.low <= episode.target_price
            ):
                coverage_complete = False
                coverage_gap_reason = coverage_gap_reason or "entry_hour_barrier_ambiguous"
                break

    entry_coverage_complete = coverage_complete
    raw_post_bars = [
        c
        for c in valid_closed
        if c.opened_at.astimezone(UTC) >= expected_first_open
        and c.closed_at.astimezone(UTC) <= cutoff
    ]

    # Enforce strict contiguity from `expected_first_open` so missing earlier hours never allow a
    # later bar to silently score a target/stop or mask an intervening barrier touch.
    post_bars: list[Candle] = []
    if cutoff >= expected_first_open + timedelta(hours=1) - timedelta(seconds=2):
        if (
            not raw_post_bars
            or abs((raw_post_bars[0].opened_at.astimezone(UTC) - expected_first_open).total_seconds()) > 2
        ):
            coverage_complete = False
            coverage_gap_reason = coverage_gap_reason or "missing_initial_1h_bars"
        else:
            post_bars.append(raw_post_bars[0])
            for prev_bar, cur_bar in zip(raw_post_bars, raw_post_bars[1:], strict=False):
                gap_s = (
                    cur_bar.opened_at.astimezone(UTC) - prev_bar.opened_at.astimezone(UTC)
                ).total_seconds()
                if abs(gap_s - 3600) > 2:
                    coverage_complete = False
                    coverage_gap_reason = coverage_gap_reason or "missing_intervening_1h_bars"
                    break
                post_bars.append(cur_bar)

    expires_utc = episode.expires_at.astimezone(UTC)
    expiry_hour = hour_floor(expires_utc)
    if outcome_minutes is not None and ref_now >= expires_utc > expiry_hour:
        minute_end = minute_floor(expires_utc)
        if minute_end < expires_utc:
            minute_end += MINUTE
        tail = closed_minute_window(outcome_minutes.expiry, expiry_hour, minute_end, ref_now)
        if tail:
            expiry_minutes = tuple(bar for bar in tail if bar.closed_at <= expires_utc)
            if len(expiry_minutes) < len(tail) and touched(tail[-1]):
                expiry_minute_failure = "expiry_minute_barrier_ambiguous"
            elif expiry_minutes:
                expiry_sample = expiry_minutes[-1]
            elif post_bars and post_bars[-1].opened_at == expiry_hour - HOUR:
                expiry_sample = post_bars[-1]
        else:
            expiry_minute_failure = "missing_expiry_minute_evidence"

    mfe = ZERO if repaired_entry_gap else episode.peak_mfe_pct
    mae = ZERO if repaired_entry_gap else episode.worst_mae_pct
    latest_price = episode.latest_price
    # Replay +0.75R breakeven, 50% T1 (1.0R) + BE, and 33% T1 (0.75R) + BE shadow telemetry
    # idempotently from bar 0 across `outcome_path`, while preserving locked quote exits.
    be_simulated_r: Decimal | None = episode.be_simulated_r
    be_stop_armed = episode.be_stop_armed if be_simulated_r is not None else False
    be_stop_px = episode.entry_price * (Decimal("1") - policy.friction_fraction)
    partial_t1_be_simulated_r: Decimal | None = episode.partial_t1_be_simulated_r
    partial_t1_armed = episode.partial_t1_armed if partial_t1_be_simulated_r is not None else False
    t1_price = episode.entry_price * (
        Decimal("1") - episode.risk_fraction * policy.partial_t1_trigger_r
    )
    t1_leg_r = _realized_r(
        entry=episode.entry_price,
        exit_price=t1_price,
        risk_fraction=episode.risk_fraction,
        friction_fraction=policy.friction_fraction,
    )
    half = Decimal("2")

    def _blended_partial_r(rest_exit_px: Decimal) -> Decimal:
        rest_r = _realized_r(
            entry=episode.entry_price,
            exit_price=rest_exit_px,
            risk_fraction=episode.risk_fraction,
            friction_fraction=policy.friction_fraction,
        )
        return ((t1_leg_r + rest_r) / half).quantize(Decimal("0.001"))

    partial_t1_075r_be_simulated_r: Decimal | None = episode.partial_t1_075r_be_simulated_r
    partial_t1_075r_armed = (
        episode.partial_t1_075r_armed if partial_t1_075r_be_simulated_r is not None else False
    )
    t1_075_price = episode.entry_price * (
        Decimal("1") - episode.risk_fraction * policy.partial_t1_075r_trigger_r
    )
    t1_075_leg_r = _realized_r(
        entry=episode.entry_price,
        exit_price=t1_075_price,
        risk_fraction=episode.risk_fraction,
        friction_fraction=policy.friction_fraction,
    )
    t1_075_frac = policy.partial_t1_075r_fraction
    t1_075_rest_frac = Decimal("1") - t1_075_frac

    def _blended_partial_075_r(rest_exit_px: Decimal) -> Decimal:
        rest_r = _realized_r(
            entry=episode.entry_price,
            exit_price=rest_exit_px,
            risk_fraction=episode.risk_fraction,
            friction_fraction=policy.friction_fraction,
        )
        return (t1_075_frac * t1_075_leg_r + t1_075_rest_frac * rest_r).quantize(Decimal("0.001"))

    t2_25r_price = episode.entry_price * (
        Decimal("1") - episode.risk_fraction * policy.partial_t1_075r_t2_25r_target_r
    )
    trail_offset = Decimal("0.75") * episode.entry_price * episode.risk_fraction
    trail_sim: Decimal | None = episode.partial_t1_075r_trail_simulated_r
    trail_armed = episode.partial_t1_075r_trail_armed if trail_sim is not None else False
    trail_best_low: Decimal | None = (
        episode.partial_t1_075r_trail_best_low if trail_sim is not None else None
    )
    trail_stop_px: Decimal | None = (
        episode.partial_t1_075r_trail_stop_price if trail_sim is not None else None
    )
    r25_sim: Decimal | None = episode.partial_t1_075r_t2_25r_be_simulated_r
    r25_armed = episode.partial_t1_075r_t2_25r_armed if r25_sim is not None else False
    r25_state: str | None = (
        episode.partial_t1_075r_t2_25r_state if r25_sim is not None else "pending"
    )
    r25_resolved_at: datetime | None = (
        episode.partial_t1_075r_t2_25r_resolved_at if r25_sim is not None else None
    )
    trigger = episode.breakdown_trigger
    previous_close: Decimal | None = None
    if trigger and trigger.rule_version == BREAKDOWN_RULE_VERSION and not episode.breakdown_observation:
        if spanning_bar is not None:
            # A bar straddling enrollment can be a baseline, never the confirming bar.
            if spanning_bar.low <= spanning_bar.close <= spanning_bar.high:
                previous_close = spanning_bar.close
        elif enrolled_utc == expected_first_open:
            previous_close = trigger.source_bars[-1].close

    outcome_path = [
        *((bar, "entry_minute") for bar in entry_minutes),
        *((bar, "hourly") for bar in post_bars),
        *((bar, "expiry_minute") for bar in expiry_minutes),
    ]
    for bar, source in outcome_path:
        bar_mfe = _short_return_pct(episode.entry_price, bar.low)
        bar_mae = _short_return_pct(episode.entry_price, bar.high)
        if bar_mfe > mfe:
            mfe = bar_mfe
        if bar_mae < mae:
            mae = bar_mae
        latest_price = bar.close
        bar_coverage_complete = entry_coverage_complete if source == "entry_minute" else coverage_complete
        if source == "expiry_minute" and (
            not post_bars or post_bars[-1].opened_at != expiry_hour - HOUR
        ):
            # The last partial hour cannot bridge a missing complete hour.
            continue
        if not bar_coverage_complete:
            # Never certify a terminal barrier hit after an earlier unresolvable coverage gap.
            continue

        # Strictly causal +0.75R breakeven shadow telemetry (never mutates baseline bracket).
        if be_simulated_r is None:
            active_be_stop = be_stop_px if be_stop_armed else episode.stop_price
            if bar.high >= active_be_stop:
                be_simulated_r = _realized_r(
                    entry=episode.entry_price,
                    exit_price=active_be_stop,
                    risk_fraction=episode.risk_fraction,
                    friction_fraction=policy.friction_fraction,
                )
            elif bar.low <= episode.target_price:
                be_simulated_r = _realized_r(
                    entry=episode.entry_price,
                    exit_price=episode.target_price,
                    risk_fraction=episode.risk_fraction,
                    friction_fraction=policy.friction_fraction,
                )
            elif (
                not be_stop_armed
                and episode.entry_price > ZERO
                and episode.risk_fraction > ZERO
                and (episode.entry_price - bar.low) / (episode.entry_price * episode.risk_fraction)
                >= policy.be_shadow_trigger_r
            ):
                be_stop_armed = True

        # Strictly causal 50% T1 (1.0R) partial + BE on remaining 50% shadow telemetry.
        if partial_t1_be_simulated_r is None and episode.entry_price > ZERO and episode.risk_fraction > ZERO:
            if not partial_t1_armed:
                if bar.high >= episode.stop_price:
                    partial_t1_be_simulated_r = _realized_r(
                        entry=episode.entry_price,
                        exit_price=episode.stop_price,
                        risk_fraction=episode.risk_fraction,
                        friction_fraction=policy.friction_fraction,
                    )
                elif bar.low <= episode.target_price:
                    partial_t1_armed = True
                    partial_t1_be_simulated_r = _blended_partial_r(episode.target_price)
                elif bar.low <= t1_price:
                    partial_t1_armed = True
            else:
                if bar.high >= be_stop_px:
                    partial_t1_be_simulated_r = _blended_partial_r(be_stop_px)
                elif bar.low <= episode.target_price:
                    partial_t1_be_simulated_r = _blended_partial_r(episode.target_price)

        # Strictly causal 33% T1 (0.75R) partial + BE on remaining 67% -> 2.0R shadow telemetry.
        if partial_t1_075r_be_simulated_r is None and episode.entry_price > ZERO and episode.risk_fraction > ZERO:
            if not partial_t1_075r_armed:
                if bar.high >= episode.stop_price:
                    partial_t1_075r_be_simulated_r = _realized_r(
                        entry=episode.entry_price,
                        exit_price=episode.stop_price,
                        risk_fraction=episode.risk_fraction,
                        friction_fraction=policy.friction_fraction,
                    )
                elif bar.low <= episode.target_price:
                    partial_t1_075r_armed = True
                    partial_t1_075r_be_simulated_r = _blended_partial_075_r(episode.target_price)
                elif bar.low <= t1_075_price:
                    partial_t1_075r_armed = True
            else:
                if bar.high >= be_stop_px:
                    partial_t1_075r_be_simulated_r = _blended_partial_075_r(be_stop_px)
                elif bar.low <= episode.target_price:
                    partial_t1_075r_be_simulated_r = _blended_partial_075_r(episode.target_price)

        bar_ts = bar.closed_at.astimezone(UTC)
        # Strictly causal 33% T1 (0.75R) partial + next-bar 0.75R trail -> 2.0R shadow challenger.
        if trail_sim is None and episode.entry_price > ZERO and episode.risk_fraction > ZERO:
            trail_armed, trail_best_low, trail_stop_px, trail_sim = _step_partial_075r_trail_bar(
                bar=bar,
                armed=trail_armed,
                best_low=trail_best_low,
                trail_stop_px=trail_stop_px,
                entry=episode.entry_price,
                stop_price=episode.stop_price,
                be_stop_px=be_stop_px,
                t1_075_price=t1_075_price,
                target_price=episode.target_price,
                trail_offset=trail_offset,
                risk_fraction=episode.risk_fraction,
                friction_fraction=policy.friction_fraction,
                blended_partial_075_r=_blended_partial_075_r,
            )
        # Strictly causal 33% T1 (0.75R) partial + BE -> 2.5R paired challenger (independent path).
        if r25_sim is None and episode.entry_price > ZERO and episode.risk_fraction > ZERO:
            r25_armed, r25_sim, r25_state, r25_resolved_at = _step_partial_075r_25r_bar(
                bar=bar,
                bar_ts=bar_ts,
                armed=r25_armed,
                entry=episode.entry_price,
                stop_price=episode.stop_price,
                be_stop_px=be_stop_px,
                t1_075_price=t1_075_price,
                t2_25r_price=t2_25r_price,
                risk_fraction=episode.risk_fraction,
                friction_fraction=policy.friction_fraction,
                blended_partial_075_r=_blended_partial_075_r,
            )
        hit_stop = bar.high >= episode.stop_price
        hit_target = bar.low <= episode.target_price
        if source == "hourly" and trigger and previous_close is not None and episode.breakdown_observation is None:
            if not bar.open.is_finite() or not bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high:
                previous_close = None
            elif (
                not hit_stop and not hit_target
                and bar_ts > trigger.frozen_at
                and previous_close > trigger.price >= bar.close
            ):
                episode = replace(
                    episode,
                    breakdown_observation=PbuBreakdownObservation(
                        bar_ts, max(ref_now, evidence_observed_at or ref_now), bar.close,
                    ),
                )
            else:
                previous_close = bar.close
        if hit_stop:
            ret = _short_return_pct(episode.entry_price, episode.stop_price)
            res_r = _realized_r(
                entry=episode.entry_price,
                exit_price=episode.stop_price,
                risk_fraction=episode.risk_fraction,
                friction_fraction=policy.friction_fraction,
            )
            return replace(
                episode,
                state=PbuWatchState.STOP_BREACHED,
                updated_at=ref_now,
                latest_price=episode.stop_price,
                current_return_pct=ret,
                peak_mfe_pct=mfe,
                worst_mae_pct=min(mae, ret),
                resolved_at=bar_ts,
                resolved_price_as_of=bar_ts if source != "hourly" else None,
                resolved_price=episode.stop_price,
                resolved_return_pct=ret,
                realized_r=res_r,
                resolution_reason=(
                    ("stop_and_target_same_minute_conservative_stop" if hit_target else "short_stop_breached_minute")
                    if source != "hourly"
                    else ("stop_and_target_same_bar_conservative_stop" if hit_target else "short_stop_breached_bar")
                ),
                coverage_complete=True,
                coverage_gap_reason=None,
                be_stop_armed=be_stop_armed,
                be_simulated_r=be_simulated_r if be_simulated_r is not None else res_r,
                partial_t1_armed=partial_t1_armed,
                partial_t1_be_simulated_r=(
                    partial_t1_be_simulated_r if partial_t1_be_simulated_r is not None else res_r
                ),
                partial_t1_075r_armed=partial_t1_075r_armed,
                partial_t1_075r_be_simulated_r=(
                    partial_t1_075r_be_simulated_r
                    if partial_t1_075r_be_simulated_r is not None
                    else res_r
                ),
                partial_t1_075r_trail_armed=trail_armed,
                partial_t1_075r_trail_best_low=trail_best_low,
                partial_t1_075r_trail_stop_price=trail_stop_px,
                partial_t1_075r_trail_simulated_r=trail_sim if trail_sim is not None else res_r,
                partial_t1_075r_t2_25r_armed=r25_armed,
                partial_t1_075r_t2_25r_be_simulated_r=r25_sim if r25_sim is not None else res_r,
                partial_t1_075r_t2_25r_state=(
                    r25_state if r25_sim is not None else "stop_breached"
                ),
                partial_t1_075r_t2_25r_resolved_at=(
                    r25_resolved_at if r25_sim is not None else bar_ts
                ),
                evaluation_count=episode.evaluation_count + 1,
            )
        if hit_target:
            ret = _short_return_pct(episode.entry_price, episode.target_price)
            res_r = _realized_r(
                entry=episode.entry_price,
                exit_price=episode.target_price,
                risk_fraction=episode.risk_fraction,
                friction_fraction=policy.friction_fraction,
            )
            return replace(
                episode,
                state=PbuWatchState.TARGET_REACHED,
                updated_at=ref_now,
                latest_price=episode.target_price,
                current_return_pct=ret,
                peak_mfe_pct=max(mfe, ret),
                worst_mae_pct=mae,
                resolved_at=bar_ts,
                resolved_price_as_of=bar_ts if source != "hourly" else None,
                resolved_price=episode.target_price,
                resolved_return_pct=ret,
                realized_r=res_r,
                resolution_reason="short_target_reached_minute" if source != "hourly" else "short_target_reached_bar",
                coverage_complete=True,
                coverage_gap_reason=None,
                be_stop_armed=be_stop_armed,
                be_simulated_r=be_simulated_r if be_simulated_r is not None else res_r,
                partial_t1_armed=partial_t1_armed,
                partial_t1_be_simulated_r=(
                    partial_t1_be_simulated_r
                    if partial_t1_be_simulated_r is not None
                    else _blended_partial_r(episode.target_price)
                ),
                partial_t1_075r_armed=partial_t1_075r_armed,
                partial_t1_075r_be_simulated_r=(
                    partial_t1_075r_be_simulated_r
                    if partial_t1_075r_be_simulated_r is not None
                    else _blended_partial_075_r(episode.target_price)
                ),
                partial_t1_075r_trail_armed=trail_armed or True,
                partial_t1_075r_trail_best_low=(
                    min(trail_best_low, episode.target_price)
                    if trail_best_low is not None
                    else episode.target_price
                ),
                partial_t1_075r_trail_stop_price=trail_stop_px,
                partial_t1_075r_trail_simulated_r=(
                    trail_sim
                    if trail_sim is not None
                    else _blended_partial_075_r(episode.target_price)
                ),
                # Independent 2.5R runner path: never settle prematurely at 2.0R; remain "pending"
                # until 2.5R target, BE stop, or 24h expiry completes via `advance_pbu_25r_runner`.
                partial_t1_075r_t2_25r_armed=r25_armed or True,
                partial_t1_075r_t2_25r_be_simulated_r=r25_sim,
                partial_t1_075r_t2_25r_state=(
                    r25_state if r25_sim is not None else "pending"
                ),
                partial_t1_075r_t2_25r_resolved_at=r25_resolved_at if r25_sim is not None else None,
                evaluation_count=episode.evaluation_count + 1,
            )

    quote_obs_utc = (
        quote.observed_at.astimezone(UTC)
        if quote is not None and quote.observed_at.tzinfo is not None
        else None
    )
    # Active quote evidence must be both fresh relative to `ref_now` AND strictly observed within
    # the episode's own causal interval `[enrolled_at, expires_at]` (never pre-enrollment or post-expiry).
    fresh_quote_ok = (
        quote is not None
        and quote_obs_utc is not None
        and enrolled_utc <= quote_obs_utc <= expires_utc
        and quote.is_valid_book
        and quote.last.is_finite()
        and quote.last > ZERO
        and quote.is_fresh_at(
            ref_now,
            max_age_seconds=policy.quote_max_age_seconds,
            max_future_seconds=policy.quote_max_future_seconds,
        )
    )

    # Strict final-hour coverage check: every completed hour boundary up to `cutoff` MUST be
    # covered by contiguous closed 1H bars (no 3,900s missing-final-hour loophole!).
    last_bar_close = post_bars[-1].closed_at.astimezone(UTC) if post_bars else None
    latest_closed_boundary = cutoff.replace(minute=0, second=0, microsecond=0)
    bars_current_to_now = (
        latest_closed_boundary <= expected_first_open
        or (
            last_bar_close is not None
            and abs((latest_closed_boundary - last_bar_close).total_seconds()) <= 2
        )
    )

    if fresh_quote_ok and quote is not None:
        latest_price = quote.last
        q_ret = _short_return_pct(episode.entry_price, latest_price)
        if q_ret > mfe:
            mfe = q_ret
        if q_ret < mae:
            mae = q_ret
        if outcome_minutes is None and ref_now < episode.expires_at and coverage_complete and bars_current_to_now:
            # Lock quote-observed breakeven & 50% T1+BE shadow exits immediately if already armed.
            if be_simulated_r is None and be_stop_armed and latest_price >= be_stop_px:
                be_simulated_r = _realized_r(
                    entry=episode.entry_price,
                    exit_price=be_stop_px,
                    risk_fraction=episode.risk_fraction,
                    friction_fraction=policy.friction_fraction,
                )
            if partial_t1_be_simulated_r is None and partial_t1_armed and latest_price >= be_stop_px:
                partial_t1_be_simulated_r = _blended_partial_r(be_stop_px)
            if (
                partial_t1_075r_be_simulated_r is None
                and partial_t1_075r_armed
                and latest_price >= be_stop_px
            ):
                partial_t1_075r_be_simulated_r = _blended_partial_075_r(be_stop_px)
            if trail_sim is None and trail_armed:
                active_trail_stop = trail_stop_px if trail_stop_px is not None else be_stop_px
                if latest_price >= active_trail_stop:
                    trail_sim = _blended_partial_075_r(active_trail_stop)
            if r25_sim is None and r25_armed and latest_price >= be_stop_px:
                r25_sim = _blended_partial_075_r(be_stop_px)
                r25_state = "be_stop"
                r25_resolved_at = ref_now
            if latest_price >= episode.stop_price:
                res_r = _realized_r(
                    entry=episode.entry_price,
                    exit_price=latest_price,
                    risk_fraction=episode.risk_fraction,
                    friction_fraction=policy.friction_fraction,
                )
                return replace(
                    episode,
                    state=PbuWatchState.STOP_BREACHED,
                    updated_at=ref_now,
                    latest_price=latest_price,
                    current_return_pct=q_ret,
                    peak_mfe_pct=mfe,
                    worst_mae_pct=mae,
                    resolved_at=ref_now,
                    resolved_price=latest_price,
                    resolved_return_pct=q_ret,
                    realized_r=res_r,
                    resolution_reason="short_stop_breached_quote",
                    coverage_complete=coverage_complete,
                    coverage_gap_reason=coverage_gap_reason,
                    be_stop_armed=be_stop_armed,
                    be_simulated_r=be_simulated_r if be_simulated_r is not None else res_r,
                    partial_t1_armed=partial_t1_armed,
                    partial_t1_be_simulated_r=(
                        partial_t1_be_simulated_r if partial_t1_be_simulated_r is not None else res_r
                    ),
                    partial_t1_075r_armed=partial_t1_075r_armed,
                    partial_t1_075r_be_simulated_r=(
                        partial_t1_075r_be_simulated_r
                        if partial_t1_075r_be_simulated_r is not None
                        else res_r
                    ),
                    partial_t1_075r_trail_armed=trail_armed,
                    partial_t1_075r_trail_best_low=trail_best_low,
                    partial_t1_075r_trail_stop_price=trail_stop_px,
                    partial_t1_075r_trail_simulated_r=trail_sim if trail_sim is not None else res_r,
                    partial_t1_075r_t2_25r_armed=r25_armed,
                    partial_t1_075r_t2_25r_be_simulated_r=r25_sim if r25_sim is not None else res_r,
                    partial_t1_075r_t2_25r_state=(
                        r25_state if r25_sim is not None else "stop_breached"
                    ),
                    partial_t1_075r_t2_25r_resolved_at=(
                        r25_resolved_at if r25_sim is not None else ref_now
                    ),
                    evaluation_count=episode.evaluation_count + 1,
                )
            if latest_price <= episode.target_price:
                res_r = _realized_r(
                    entry=episode.entry_price,
                    exit_price=latest_price,
                    risk_fraction=episode.risk_fraction,
                    friction_fraction=policy.friction_fraction,
                )
                if partial_t1_be_simulated_r is None:
                    partial_t1_armed = True
                    partial_t1_be_simulated_r = _blended_partial_r(latest_price)
                if partial_t1_075r_be_simulated_r is None:
                    partial_t1_075r_armed = True
                    partial_t1_075r_be_simulated_r = _blended_partial_075_r(latest_price)
                if trail_sim is None:
                    trail_armed = True
                    trail_best_low = (
                        min(trail_best_low, latest_price)
                        if trail_best_low is not None
                        else latest_price
                    )
                    trail_stop_px = min(be_stop_px, trail_best_low + trail_offset)
                    trail_sim = _blended_partial_075_r(latest_price)
                if r25_sim is None:
                    r25_armed = True
                    if latest_price <= t2_25r_price:
                        r25_sim = _blended_partial_075_r(latest_price)
                        r25_state = "target_25r"
                        r25_resolved_at = ref_now
                    else:
                        r25_state = "pending"
                        r25_resolved_at = None
                return replace(
                    episode,
                    state=PbuWatchState.TARGET_REACHED,
                    updated_at=ref_now,
                    latest_price=latest_price,
                    current_return_pct=q_ret,
                    peak_mfe_pct=mfe,
                    worst_mae_pct=mae,
                    resolved_at=ref_now,
                    resolved_price=latest_price,
                    resolved_return_pct=q_ret,
                    realized_r=res_r,
                    resolution_reason="short_target_reached_quote",
                    coverage_complete=coverage_complete,
                    coverage_gap_reason=coverage_gap_reason,
                    be_stop_armed=be_stop_armed,
                    be_simulated_r=be_simulated_r if be_simulated_r is not None else res_r,
                    partial_t1_armed=partial_t1_armed,
                    partial_t1_be_simulated_r=partial_t1_be_simulated_r,
                    partial_t1_075r_armed=partial_t1_075r_armed,
                    partial_t1_075r_be_simulated_r=partial_t1_075r_be_simulated_r,
                    partial_t1_075r_trail_armed=trail_armed,
                    partial_t1_075r_trail_best_low=trail_best_low,
                    partial_t1_075r_trail_stop_price=trail_stop_px,
                    partial_t1_075r_trail_simulated_r=trail_sim,
                    partial_t1_075r_t2_25r_armed=r25_armed,
                    partial_t1_075r_t2_25r_be_simulated_r=r25_sim,
                    partial_t1_075r_t2_25r_state=r25_state,
                    partial_t1_075r_t2_25r_resolved_at=r25_resolved_at,
                    evaluation_count=episode.evaluation_count + 1,
                )

    if ref_now >= episode.expires_at:
        has_fresh_bar_endpoint = (
            last_bar_close is not None
            and abs((episode.expires_at - last_bar_close).total_seconds()) <= 2
        )
        # Expiry quote evidence must be observed inside `[enrolled_at, expires_at]` and fresh
        # relative to `episode.expires_at` with zero post-expiry future tolerance (`max_future_seconds=0`).
        expiry_quote_ok = (
            quote is not None
            and quote_obs_utc is not None
            and enrolled_utc <= quote_obs_utc <= expires_utc
            and quote.is_valid_book
            and quote.last.is_finite()
            and quote.last > ZERO
            and quote.is_fresh_at(
                expires_utc,
                max_age_seconds=policy.quote_max_age_seconds,
                max_future_seconds=0,
            )
        )
        if outcome_minutes is not None and expires_utc > expiry_hour:
            has_endpoint_evidence = expiry_sample is not None
        else:
            has_endpoint_evidence = has_fresh_bar_endpoint or (expiry_quote_ok and bars_current_to_now)
        if not coverage_complete or not has_endpoint_evidence or not bars_current_to_now:
            fail_reason = (
                coverage_gap_reason or expiry_minute_failure
                or (
                    "missing_expiry_market_evidence"
                    if not has_endpoint_evidence
                    else "incomplete_bar_coverage"
                )
            )
            return replace(
                episode,
                state=PbuWatchState.INVALIDATED,
                updated_at=ref_now,
                latest_price=latest_price,
                current_return_pct=_short_return_pct(episode.entry_price, latest_price),
                peak_mfe_pct=mfe,
                worst_mae_pct=mae,
                resolved_at=episode.expires_at,
                resolved_price=None,
                resolved_return_pct=None,
                realized_r=None,
                resolution_reason=fail_reason,
                coverage_complete=False,
                coverage_gap_reason=fail_reason,
                be_stop_armed=be_stop_armed,
                be_simulated_r=None,
                partial_t1_armed=partial_t1_armed,
                partial_t1_be_simulated_r=None,
                partial_t1_075r_armed=partial_t1_075r_armed,
                partial_t1_075r_be_simulated_r=None,
                partial_t1_075r_trail_armed=trail_armed,
                partial_t1_075r_trail_best_low=trail_best_low,
                partial_t1_075r_trail_stop_price=trail_stop_px,
                partial_t1_075r_trail_simulated_r=None,
                partial_t1_075r_t2_25r_armed=r25_armed,
                partial_t1_075r_t2_25r_be_simulated_r=None,
                partial_t1_075r_t2_25r_state="incomplete",
                partial_t1_075r_t2_25r_resolved_at=None,
                evaluation_count=episode.evaluation_count + 1,
            )
        if expiry_sample is not None:
            exit_px = expiry_sample.close
        elif has_fresh_bar_endpoint:
            exit_px = post_bars[-1].close
        else:
            exit_px = quote.last if expiry_quote_ok and quote else latest_price
        ret = _short_return_pct(episode.entry_price, exit_px)
        res_r = _realized_r(
            entry=episode.entry_price,
            exit_price=exit_px,
            risk_fraction=episode.risk_fraction,
            friction_fraction=policy.friction_fraction,
        )
        if be_simulated_r is None and be_stop_armed and exit_px >= be_stop_px:
            be_simulated_r = _realized_r(
                entry=episode.entry_price,
                exit_price=be_stop_px,
                risk_fraction=episode.risk_fraction,
                friction_fraction=policy.friction_fraction,
            )
        if partial_t1_be_simulated_r is None:
            if partial_t1_armed:
                rest_px = be_stop_px if exit_px >= be_stop_px else exit_px
                partial_t1_be_simulated_r = _blended_partial_r(rest_px)
            else:
                partial_t1_be_simulated_r = res_r
        if partial_t1_075r_be_simulated_r is None:
            if partial_t1_075r_armed:
                rest_px = be_stop_px if exit_px >= be_stop_px else exit_px
                partial_t1_075r_be_simulated_r = _blended_partial_075_r(rest_px)
            else:
                partial_t1_075r_be_simulated_r = res_r
        if trail_sim is None:
            if trail_armed:
                active_trail_stop = trail_stop_px if trail_stop_px is not None else be_stop_px
                rest_px = active_trail_stop if exit_px >= active_trail_stop else exit_px
                trail_sim = _blended_partial_075_r(rest_px)
            else:
                trail_sim = res_r
        if r25_sim is None:
            if r25_armed:
                rest_px = be_stop_px if exit_px >= be_stop_px else exit_px
                r25_sim = _blended_partial_075_r(rest_px)
            else:
                r25_sim = res_r
            r25_state = "expired_24h"
            r25_resolved_at = episode.expires_at
        return replace(
            episode,
            state=PbuWatchState.EXPIRED_24H,
            updated_at=ref_now,
            latest_price=exit_px,
            current_return_pct=ret,
            peak_mfe_pct=max(mfe, ret),
            worst_mae_pct=min(mae, ret),
            resolved_at=episode.expires_at,
            resolved_price_as_of=expiry_sample.closed_at if expiry_sample is not None else None,
            resolved_price=exit_px,
            resolved_return_pct=ret,
            realized_r=res_r,
            resolution_reason=(
                "horizon_24h_sampled_minute_close" if expiry_sample is not None else "horizon_24h_time_exit"
            ),
            coverage_complete=True,
            coverage_gap_reason=None,
            be_stop_armed=be_stop_armed,
            be_simulated_r=be_simulated_r if be_simulated_r is not None else res_r,
            partial_t1_armed=partial_t1_armed,
            partial_t1_be_simulated_r=partial_t1_be_simulated_r,
            partial_t1_075r_armed=partial_t1_075r_armed,
            partial_t1_075r_be_simulated_r=partial_t1_075r_be_simulated_r,
            partial_t1_075r_trail_armed=trail_armed,
            partial_t1_075r_trail_best_low=trail_best_low,
            partial_t1_075r_trail_stop_price=trail_stop_px,
            partial_t1_075r_trail_simulated_r=trail_sim,
            partial_t1_075r_t2_25r_armed=r25_armed,
            partial_t1_075r_t2_25r_be_simulated_r=r25_sim,
            partial_t1_075r_t2_25r_state=r25_state,
            partial_t1_075r_t2_25r_resolved_at=r25_resolved_at,
            evaluation_count=episode.evaluation_count + 1,
        )

    cur_ret = _short_return_pct(episode.entry_price, latest_price)
    return replace(
        episode,
        updated_at=ref_now,
        latest_price=latest_price,
        current_return_pct=cur_ret,
        peak_mfe_pct=mfe,
        worst_mae_pct=mae,
        coverage_complete=coverage_complete,
        coverage_gap_reason=coverage_gap_reason,
        be_stop_armed=be_stop_armed,
        be_simulated_r=be_simulated_r,
        partial_t1_armed=partial_t1_armed,
        partial_t1_be_simulated_r=partial_t1_be_simulated_r,
        partial_t1_075r_armed=partial_t1_075r_armed,
        partial_t1_075r_be_simulated_r=partial_t1_075r_be_simulated_r,
        partial_t1_075r_trail_armed=trail_armed,
        partial_t1_075r_trail_best_low=trail_best_low,
        partial_t1_075r_trail_stop_price=trail_stop_px,
        partial_t1_075r_trail_simulated_r=trail_sim,
        partial_t1_075r_t2_25r_armed=r25_armed,
        partial_t1_075r_t2_25r_be_simulated_r=r25_sim,
        partial_t1_075r_t2_25r_state=r25_state,
        partial_t1_075r_t2_25r_resolved_at=r25_resolved_at,
        evaluation_count=episode.evaluation_count + 1,
    )


def _step_partial_075r_trail_bar(
    *,
    bar: Candle,
    armed: bool,
    best_low: Decimal | None,
    trail_stop_px: Decimal | None,
    entry: Decimal,
    stop_price: Decimal,
    be_stop_px: Decimal,
    t1_075_price: Decimal,
    target_price: Decimal,
    trail_offset: Decimal,
    risk_fraction: Decimal,
    friction_fraction: Decimal,
    blended_partial_075_r: Callable[[Decimal], Decimal],
) -> tuple[bool, Decimal | None, Decimal | None, Decimal | None]:
    """Strictly causal single-bar step for 33% @ +0.75R + next-bar 0.75R trail -> 2.0R."""
    if not armed:
        if bar.high >= stop_price:
            return (
                False,
                best_low,
                trail_stop_px,
                _realized_r(
                    entry=entry,
                    exit_price=stop_price,
                    risk_fraction=risk_fraction,
                    friction_fraction=friction_fraction,
                ),
            )
        if bar.low <= target_price:
            next_low = target_price
            next_stop = min(be_stop_px, next_low + trail_offset)
            return (True, next_low, next_stop, blended_partial_075_r(target_price))
        if bar.low <= t1_075_price:
            next_low = bar.low
            next_stop = min(be_stop_px, next_low + trail_offset)
            return (True, next_low, next_stop, None)
        return (False, best_low, trail_stop_px, None)
    active_stop = trail_stop_px if trail_stop_px is not None else be_stop_px
    if bar.high >= active_stop:
        return (True, best_low, active_stop, blended_partial_075_r(active_stop))
    if bar.low <= target_price:
        next_low = min(best_low, target_price) if best_low is not None else target_price
        return (True, next_low, active_stop, blended_partial_075_r(target_price))
    next_low = min(best_low, bar.low) if best_low is not None else bar.low
    next_stop = min(be_stop_px, next_low + trail_offset)
    return (True, next_low, next_stop, None)


def _step_partial_075r_25r_bar(
    *,
    bar: Candle,
    bar_ts: datetime,
    armed: bool,
    entry: Decimal,
    stop_price: Decimal,
    be_stop_px: Decimal,
    t1_075_price: Decimal,
    t2_25r_price: Decimal,
    risk_fraction: Decimal,
    friction_fraction: Decimal,
    blended_partial_075_r: Callable[[Decimal], Decimal],
) -> tuple[bool, Decimal | None, str | None, datetime | None]:
    """Strictly causal single-bar transition for 33% @ +0.75R + BE -> 2.5R (stop checked first)."""
    if not armed:
        if bar.high >= stop_price:
            return (
                False,
                _realized_r(
                    entry=entry,
                    exit_price=stop_price,
                    risk_fraction=risk_fraction,
                    friction_fraction=friction_fraction,
                ),
                "stop_breached",
                bar_ts,
            )
        if bar.low <= t2_25r_price:
            return (True, blended_partial_075_r(t2_25r_price), "target_25r", bar_ts)
        if bar.low <= t1_075_price:
            return (True, None, "pending", None)
        return (False, None, "pending", None)
    if bar.high >= be_stop_px:
        return (True, blended_partial_075_r(be_stop_px), "be_stop", bar_ts)
    if bar.low <= t2_25r_price:
        return (True, blended_partial_075_r(t2_25r_price), "target_25r", bar_ts)
    return (True, None, "pending", None)


def advance_pbu_25r_runner(
    episode: PbuWatchEpisode,
    *,
    now: datetime,
    quote: Quote | None,
    closed_1h_bars: Sequence[Candle] = (),
    policy: PbuWatchPolicy = DEFAULT_PBU_POLICY,
    outcome_minutes: PbuOutcomeMinutes | None = None,
) -> PbuWatchEpisode:
    """Continue the independent 24h / 33%@0.75R + BE -> 2.5R runner after a baseline 2.0R hit.

    Never mutates the baseline episode state, resolved_at, realized_r, or existing M3a arms.
    Counts the 2.5R outcome only when its own full causal path completes cleanly.
    """
    if (
        episode.state is not PbuWatchState.TARGET_REACHED
        or episode.partial_t1_075r_t2_25r_state != "pending"
        or episode.partial_t1_075r_t2_25r_be_simulated_r is not None
        or episode.entry_price <= ZERO
        or episode.risk_fraction <= ZERO
    ):
        return episode

    ref_now = now.astimezone(UTC)
    enrolled_utc = episode.enrolled_at.astimezone(UTC)
    expires_utc = episode.expires_at.astimezone(UTC)
    cutoff = min(ref_now, expires_utc)

    if enrolled_utc.minute == 0 and enrolled_utc.second == 0 and enrolled_utc.microsecond == 0:
        expected_first_open = enrolled_utc
    else:
        expected_first_open = enrolled_utc.replace(minute=0, second=0, microsecond=0) + timedelta(
            hours=1
        )

    valid_closed = sorted(
        (
            c
            for c in closed_1h_bars
            if c.closed
            and c.opened_at.tzinfo is not None
            and c.closed_at.tzinfo is not None
            and c.high.is_finite()
            and c.low.is_finite()
            and c.close.is_finite()
            and c.low > ZERO
            and abs((c.closed_at - c.opened_at).total_seconds() - 3600) <= 2
        ),
        key=lambda c: c.closed_at,
    )

    be_stop_px = episode.entry_price * (Decimal("1") - policy.friction_fraction)
    t1_075_price = episode.entry_price * (
        Decimal("1") - episode.risk_fraction * policy.partial_t1_075r_trigger_r
    )
    t2_25r_price = episode.entry_price * (
        Decimal("1") - episode.risk_fraction * policy.partial_t1_075r_t2_25r_target_r
    )
    t1_075_leg_r = _realized_r(
        entry=episode.entry_price,
        exit_price=t1_075_price,
        risk_fraction=episode.risk_fraction,
        friction_fraction=policy.friction_fraction,
    )
    t1_075_frac = policy.partial_t1_075r_fraction
    t1_075_rest_frac = Decimal("1") - t1_075_frac

    def _blended_partial_075_r(rest_exit_px: Decimal) -> Decimal:
        rest_r = _realized_r(
            entry=episode.entry_price,
            exit_price=rest_exit_px,
            risk_fraction=episode.risk_fraction,
            friction_fraction=policy.friction_fraction,
        )
        return (t1_075_frac * t1_075_leg_r + t1_075_rest_frac * rest_r).quantize(Decimal("0.001"))

    def _touched_25r(bar: Candle) -> bool:
        return bar.high >= episode.stop_price or bar.low <= episode.target_price

    coverage_complete = True
    entry_minutes: tuple[Candle, ...] = ()
    expiry_minutes: tuple[Candle, ...] = ()
    expiry_sample: Candle | None = None
    repaired_entry_minutes: tuple[Candle, ...] = episode.entry_minute_bars

    if enrolled_utc < expected_first_open and cutoff >= expected_first_open:
        span_open = expected_first_open - timedelta(hours=1)
        spanning_bar = next(
            (
                bar
                for bar in valid_closed
                if abs((bar.opened_at.astimezone(UTC) - span_open).total_seconds()) <= 2
            ),
            None,
        )
        if outcome_minutes is not None and (
            episode.entry_minute_bars or spanning_bar is None or _touched_25r(spanning_bar)
        ):
            minute_bars = closed_minute_window(
                episode.entry_minute_bars or outcome_minutes.entry,
                minute_floor(enrolled_utc),
                expected_first_open,
                ref_now,
            )
            if minute_bars and minute_bars[0].opened_at < enrolled_utc and _touched_25r(minute_bars[0]):
                coverage_complete = False
            elif minute_bars:
                entry_minutes = tuple(bar for bar in minute_bars if bar.opened_at >= enrolled_utc)
                repaired_entry_minutes = minute_bars
            else:
                coverage_complete = False
        elif spanning_bar is None or _touched_25r(spanning_bar):
            coverage_complete = False

    entry_coverage_complete = coverage_complete
    raw_post_bars = [
        c
        for c in valid_closed
        if c.opened_at.astimezone(UTC) >= expected_first_open
        and c.closed_at.astimezone(UTC) <= cutoff
    ]
    post_bars: list[Candle] = []
    if cutoff >= expected_first_open + timedelta(hours=1) - timedelta(seconds=2):
        if (
            not raw_post_bars
            or abs((raw_post_bars[0].opened_at.astimezone(UTC) - expected_first_open).total_seconds()) > 2
        ):
            coverage_complete = False
        else:
            post_bars.append(raw_post_bars[0])
            for prev_bar, cur_bar in zip(raw_post_bars, raw_post_bars[1:], strict=False):
                gap_s = (
                    cur_bar.opened_at.astimezone(UTC) - prev_bar.opened_at.astimezone(UTC)
                ).total_seconds()
                if abs(gap_s - 3600) > 2:
                    coverage_complete = False
                    break
                post_bars.append(cur_bar)

    expiry_hour = hour_floor(expires_utc)
    if outcome_minutes is not None and ref_now >= expires_utc > expiry_hour:
        minute_end = minute_floor(expires_utc)
        if minute_end < expires_utc:
            minute_end += MINUTE
        tail = closed_minute_window(outcome_minutes.expiry, expiry_hour, minute_end, ref_now)
        if tail:
            expiry_minutes = tuple(bar for bar in tail if bar.closed_at <= expires_utc)
            if len(expiry_minutes) < len(tail) and (
                tail[-1].high >= be_stop_px or tail[-1].low <= t2_25r_price
            ):
                coverage_complete = False
            elif expiry_minutes:
                expiry_sample = expiry_minutes[-1]
            elif post_bars and post_bars[-1].opened_at == expiry_hour - HOUR:
                expiry_sample = post_bars[-1]

    r25_armed = False
    r25_sim: Decimal | None = None
    r25_state: str | None = "pending"
    r25_resolved_at: datetime | None = None
    latest_price = episode.latest_price

    outcome_path = [
        *((bar, "entry_minute") for bar in entry_minutes),
        *((bar, "hourly") for bar in post_bars),
        *((bar, "expiry_minute") for bar in expiry_minutes),
    ]
    for bar, source in outcome_path:
        latest_price = bar.close
        bar_coverage_ok = entry_coverage_complete if source == "entry_minute" else coverage_complete
        if source == "expiry_minute" and (
            not post_bars or post_bars[-1].opened_at != expiry_hour - HOUR
        ):
            continue
        if not bar_coverage_ok:
            continue
        bar_ts = bar.closed_at.astimezone(UTC)
        r25_armed, r25_sim, r25_state, r25_resolved_at = _step_partial_075r_25r_bar(
            bar=bar,
            bar_ts=bar_ts,
            armed=r25_armed,
            entry=episode.entry_price,
            stop_price=episode.stop_price,
            be_stop_px=be_stop_px,
            t1_075_price=t1_075_price,
            t2_25r_price=t2_25r_price,
            risk_fraction=episode.risk_fraction,
            friction_fraction=policy.friction_fraction,
            blended_partial_075_r=_blended_partial_075_r,
        )
        if r25_sim is not None:
            return replace(
                episode,
                entry_minute_bars=repaired_entry_minutes,
                partial_t1_075r_t2_25r_armed=r25_armed,
                partial_t1_075r_t2_25r_be_simulated_r=r25_sim,
                partial_t1_075r_t2_25r_state=r25_state,
                partial_t1_075r_t2_25r_resolved_at=r25_resolved_at,
            )

    last_bar_close = post_bars[-1].closed_at.astimezone(UTC) if post_bars else None
    latest_closed_boundary = cutoff.replace(minute=0, second=0, microsecond=0)
    bars_current_to_now = (
        latest_closed_boundary <= expected_first_open
        or (
            last_bar_close is not None
            and abs((latest_closed_boundary - last_bar_close).total_seconds()) <= 2
        )
    )
    quote_obs_utc = (
        quote.observed_at.astimezone(UTC)
        if quote is not None and quote.observed_at.tzinfo is not None
        else None
    )
    fresh_quote_ok = (
        quote is not None
        and quote_obs_utc is not None
        and enrolled_utc <= quote_obs_utc <= expires_utc
        and quote.is_valid_book
        and quote.last.is_finite()
        and quote.last > ZERO
        and quote.is_fresh_at(
            ref_now,
            max_age_seconds=policy.quote_max_age_seconds,
            max_future_seconds=policy.quote_max_future_seconds,
        )
    )

    if (
        fresh_quote_ok
        and quote is not None
        and outcome_minutes is None
        and ref_now < expires_utc
        and coverage_complete
        and bars_current_to_now
    ):
        q_px = quote.last
        effective_armed = r25_armed or episode.partial_t1_075r_t2_25r_armed
        if effective_armed and q_px >= be_stop_px:
            return replace(
                episode,
                entry_minute_bars=repaired_entry_minutes,
                partial_t1_075r_t2_25r_armed=True,
                partial_t1_075r_t2_25r_be_simulated_r=_blended_partial_075_r(be_stop_px),
                partial_t1_075r_t2_25r_state="be_stop",
                partial_t1_075r_t2_25r_resolved_at=ref_now,
            )
        if q_px <= t2_25r_price:
            return replace(
                episode,
                entry_minute_bars=repaired_entry_minutes,
                partial_t1_075r_t2_25r_armed=True,
                partial_t1_075r_t2_25r_be_simulated_r=_blended_partial_075_r(q_px),
                partial_t1_075r_t2_25r_state="target_25r",
                partial_t1_075r_t2_25r_resolved_at=ref_now,
            )

    if ref_now >= expires_utc:
        has_fresh_bar_endpoint = (
            last_bar_close is not None
            and abs((expires_utc - last_bar_close).total_seconds()) <= 2
        )
        expiry_quote_ok = (
            quote is not None
            and quote_obs_utc is not None
            and enrolled_utc <= quote_obs_utc <= expires_utc
            and quote.is_valid_book
            and quote.last.is_finite()
            and quote.last > ZERO
            and quote.is_fresh_at(
                expires_utc,
                max_age_seconds=policy.quote_max_age_seconds,
                max_future_seconds=0,
            )
        )
        if outcome_minutes is not None and expires_utc > expiry_hour:
            has_endpoint = expiry_sample is not None
        else:
            has_endpoint = has_fresh_bar_endpoint or (expiry_quote_ok and bars_current_to_now)
        if not coverage_complete or not has_endpoint or not bars_current_to_now:
            return replace(
                episode,
                entry_minute_bars=repaired_entry_minutes,
                partial_t1_075r_t2_25r_armed=r25_armed or episode.partial_t1_075r_t2_25r_armed,
                partial_t1_075r_t2_25r_be_simulated_r=None,
                partial_t1_075r_t2_25r_state="incomplete",
                partial_t1_075r_t2_25r_resolved_at=None,
            )
        if expiry_sample is not None:
            exit_px = expiry_sample.close
        elif has_fresh_bar_endpoint:
            exit_px = post_bars[-1].close
        else:
            exit_px = quote.last if expiry_quote_ok and quote else latest_price
        effective_armed = r25_armed or episode.partial_t1_075r_t2_25r_armed
        if effective_armed:
            rest_px = be_stop_px if exit_px >= be_stop_px else exit_px
            final_r = _blended_partial_075_r(rest_px)
        else:
            final_r = _realized_r(
                entry=episode.entry_price,
                exit_price=exit_px,
                risk_fraction=episode.risk_fraction,
                friction_fraction=policy.friction_fraction,
            )
        return replace(
            episode,
            entry_minute_bars=repaired_entry_minutes,
            partial_t1_075r_t2_25r_armed=effective_armed,
            partial_t1_075r_t2_25r_be_simulated_r=final_r,
            partial_t1_075r_t2_25r_state="expired_24h",
            partial_t1_075r_t2_25r_resolved_at=expires_utc,
        )

    return replace(
        episode,
        entry_minute_bars=repaired_entry_minutes,
        partial_t1_075r_t2_25r_armed=r25_armed or episode.partial_t1_075r_t2_25r_armed,
        partial_t1_075r_t2_25r_state="pending",
    )


PBU_RADAR_ARM_MIN_MEASURED = 30
PBU_RADAR_ARM_MIN_POSITIVE_RATE_PCT = 60.0
PBU_RADAR_ARM_MIN_PROFIT_FACTOR = 1.75
PBU_CONVICTION_SCORE_RAW_MAX = 115
PBU_CONVICTION_SCORE_RAW_CHALLENGER_THRESHOLD = 75


def compute_pbu_conviction_score_raw_fields(
    *,
    conviction_tier: str,
    pre_peak_pump_pct: Decimal | None,
    rel_ret_6h_vs_btc: Decimal | None,
    hours_since_peak: int,
    rsi_1h: Decimal | None,
    risk_fraction: Decimal,
) -> int:
    """Log-only deterministic conviction score on explicit 0..115 raw scale (never alters admissions)."""
    score = 0
    if conviction_tier == "tier_a":
        score += 30
    pump = pre_peak_pump_pct if (pre_peak_pump_pct is not None and pre_peak_pump_pct.is_finite()) else ZERO
    if pump >= PBU_GRADUATION_MIN_PRIOR_PUMP_PCT:
        score += 20
    if pump >= Decimal("40.0"):
        score += 10
    if rel_ret_6h_vs_btc is not None and rel_ret_6h_vs_btc.is_finite():
        if rel_ret_6h_vs_btc < PBU_GRADUATION_MAX_REL_6H_PP:
            score += 15
        if rel_ret_6h_vs_btc < ZERO:
            score += 10
    if 0 <= hours_since_peak <= 36:
        score += 15
    if rsi_1h is not None and rsi_1h.is_finite() and rsi_1h < Decimal("45.0"):
        score += 10
    if risk_fraction.is_finite() and (risk_fraction * HUNDRED) > Decimal("10.0"):
        score += 5
    return score


def compute_pbu_conviction_score_raw(episode: PbuWatchEpisode) -> int:
    """Compute raw 0..115 shadow conviction score for a PBU episode."""
    return compute_pbu_conviction_score_raw_fields(
        conviction_tier=episode.conviction_tier,
        pre_peak_pump_pct=episode.pre_peak_pump_pct,
        rel_ret_6h_vs_btc=episode.rel_ret_6h_vs_btc,
        hours_since_peak=episode.hours_since_peak,
        rsi_1h=episode.rsi_1h,
        risk_fraction=episode.risk_fraction,
    )


def is_pbu_unified_blowoff(episode: PbuWatchEpisode) -> bool:
    """Unified PBU v4.2 blow-off cohort (TIER A + TIER B with >=20% 72h pump and RS6 < +3pp)."""
    return (
        has_verified_pbu_prior_pump(episode.pre_peak_pump_pct)
        and episode.rel_ret_6h_vs_btc is not None
        and episode.rel_ret_6h_vs_btc.is_finite()
        and episode.rel_ret_6h_vs_btc < PBU_GRADUATION_MAX_REL_6H_PP
    )


def is_pbu_tier_a_blowoff(episode: PbuWatchEpisode) -> bool:
    """Empirically tracked TIER A blow-off sub-cohort (TIER A + >=20% 72h pump + verified RS6 < +3pp)."""
    return episode.conviction_tier == "tier_a" and is_pbu_unified_blowoff(episode)


def is_pbu_tier_b_blowoff(episode: PbuWatchEpisode) -> bool:
    """Empirically tracked TIER B blow-off sub-cohort (TIER B + >=20% 72h pump + verified RS6 < +3pp)."""
    return episode.conviction_tier == "tier_b" and is_pbu_unified_blowoff(episode)


def is_pbu_priority_evaluation(evaluation: PbuEvaluation) -> bool:
    """Priority cohort check for new admissions (unified TIER A + TIER B blow-offs)."""
    return (
        has_verified_pbu_prior_pump(evaluation.pre_peak_pump_pct)
        and evaluation.rel_ret_6h_vs_btc is not None
        and evaluation.rel_ret_6h_vs_btc.is_finite()
        and evaluation.rel_ret_6h_vs_btc < PBU_GRADUATION_MAX_REL_6H_PP
    )


def _summarize_r_overlay(measured: Sequence[PbuWatchEpisode], attr: str) -> dict[str, Any]:
    values = [val for e in measured if (val := getattr(e, attr)) is not None]
    positive = sum(1 for v in values if v > ZERO)
    breakeven = sum(1 for v in values if v == ZERO)
    pos_r = sum((v for v in values if v > ZERO), ZERO)
    neg_r = abs(sum((v for v in values if v < ZERO), ZERO))
    profit_factor = round(float(pos_r / neg_r), 3) if neg_r > ZERO else None
    mean_r = round(float(sum(values, ZERO) / len(values)), 3) if values else None
    sum_r = round(float(sum(values, ZERO)), 3) if values else 0.0
    return {
        "measured_count": len(values),
        "positive_resolved": positive,
        "breakeven_resolved": breakeven,
        "positive_rate_pct": round(positive / len(values) * 100.0, 1) if values else None,
        "mean_r": mean_r,
        "cumulative_r": sum_r,
        "profit_factor": profit_factor,
    }


def _summarize_paired_exits(measured: Sequence[PbuWatchEpisode]) -> dict[str, Any]:
    """Compare all four exit arms strictly over identical episode IDs."""
    paired = [
        e
        for e in measured
        if e.coverage_complete
        and e.realized_r is not None
        and e.be_simulated_r is not None
        and e.partial_t1_be_simulated_r is not None
        and e.partial_t1_075r_be_simulated_r is not None
    ]
    paired_trail = [e for e in paired if e.partial_t1_075r_trail_simulated_r is not None]
    return {
        "paired_measured_count": len(paired),
        "episode_ids": [e.episode_id for e in paired],
        "baseline": _summarize_r_overlay(paired, "realized_r"),
        "be_075r": _summarize_r_overlay(paired, "be_simulated_r"),
        "partial50_t1_be": _summarize_r_overlay(paired, "partial_t1_be_simulated_r"),
        "partial33_t1_075r_be": _summarize_r_overlay(paired, "partial_t1_075r_be_simulated_r"),
        "partial33_t1_075r_trail_paired": {
            "spec": PBU_PARTIAL_075R_TRAIL_SPEC,
            "paired_measured_count": len(paired_trail),
            "episode_ids": [e.episode_id for e in paired_trail],
            "baseline": _summarize_r_overlay(paired_trail, "realized_r"),
            "partial33_t1_075r_be": _summarize_r_overlay(
                paired_trail, "partial_t1_075r_be_simulated_r"
            ),
            "partial33_t1_075r_trail": _summarize_r_overlay(
                paired_trail, "partial_t1_075r_trail_simulated_r"
            ),
        },
    }


def _summarize_subset(episodes: Sequence[PbuWatchEpisode]) -> dict[str, Any]:
    active = [e for e in episodes if e.state is PbuWatchState.WATCHING]
    resolved = [e for e in episodes if e.state in TERMINAL_PBU_STATES]
    targets = sum(1 for e in resolved if e.state is PbuWatchState.TARGET_REACHED)
    stops = sum(1 for e in resolved if e.state is PbuWatchState.STOP_BREACHED)
    expired = sum(1 for e in resolved if e.state is PbuWatchState.EXPIRED_24H)
    invalidated = sum(1 for e in resolved if e.state is PbuWatchState.INVALIDATED)
    measured = [e for e in resolved if e.resolved_return_pct is not None and e.realized_r is not None]
    # Net win rate: strictly positive realized R after policy friction (never gross-only).
    positive = sum(1 for e in measured if (e.realized_r or ZERO) > ZERO)
    pos_r = sum((e.realized_r or ZERO for e in measured if (e.realized_r or ZERO) > ZERO), ZERO)
    neg_r = abs(sum((e.realized_r or ZERO for e in measured if (e.realized_r or ZERO) < ZERO), ZERO))
    profit_factor = round(float(pos_r / neg_r), 3) if neg_r > ZERO else None
    mean_ret = (
        round(float(sum((e.resolved_return_pct or ZERO for e in measured), ZERO) / len(measured)), 2)
        if measured
        else None
    )
    mean_r = (
        round(float(sum((e.realized_r or ZERO for e in measured), ZERO) / len(measured)), 3)
        if measured
        else None
    )
    sum_r = (
        round(float(sum((e.realized_r or ZERO for e in measured), ZERO)), 3)
        if measured
        else 0.0
    )
    return {
        "total_episodes": len(episodes),
        "active_count": len(active),
        "resolved_count": len(resolved),
        "measured_count": len(measured),
        "target_reached": targets,
        "stop_breached": stops,
        "expired_24h": expired,
        "invalidated": invalidated,
        "positive_resolved": positive,
        "positive_rate_pct": round(positive / len(measured) * 100.0, 1) if measured else None,
        "mean_resolved_return_pct": mean_ret,
        "mean_realized_r": mean_r,
        "cumulative_realized_r": sum_r,
        "profit_factor": profit_factor,
        "be_075r": _summarize_r_overlay(measured, "be_simulated_r"),
        "partial50_t1_be": _summarize_r_overlay(measured, "partial_t1_be_simulated_r"),
        "partial33_t1_075r_be": _summarize_r_overlay(measured, "partial_t1_075r_be_simulated_r"),
        "partial33_t1_075r_trail": _summarize_r_overlay(
            measured, "partial_t1_075r_trail_simulated_r"
        ),
        "partial33_t1_075r_be_t2_25r": {
            **_summarize_r_overlay(
                [e for e in resolved if has_complete_pbu_25r_outcome(e)],
                "partial_t1_075r_t2_25r_be_simulated_r",
            ),
            "pending_count": sum(
                1 for e in resolved if e.partial_t1_075r_t2_25r_state == "pending"
            ),
            "incomplete_count": sum(
                1 for e in resolved if e.partial_t1_075r_t2_25r_state == "incomplete"
            ),
        },
        "paired_exits": _summarize_paired_exits(measured),
    }


def summarize_pbu_episodes(episodes: Sequence[PbuWatchEpisode]) -> dict[str, Any]:
    """Compute overall, per-track, per-conviction-tier, quality-cohort, and graduation summaries."""
    by_track = {
        track.value: _summarize_subset([e for e in episodes if e.track is track])
        for track in PbuTrack
    }
    by_tier = {
        tier: _summarize_subset([e for e in episodes if e.conviction_tier == tier])
        for tier in ("tier_a", "tier_b")
    }
    tier_a_blowoff = _summarize_subset([e for e in episodes if is_pbu_tier_a_blowoff(e)])
    unified_blowoff = _summarize_subset([e for e in episodes if is_pbu_unified_blowoff(e)])

    def _raw_score(ep: PbuWatchEpisode) -> int:
        return ep.conviction_score_raw if ep.conviction_score_raw is not None else compute_pbu_conviction_score_raw(ep)

    by_quality = {
        "unified_blowoff": unified_blowoff,
        "unified_blowoff_pre_loser_track": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e) and e.track is PbuTrack.PRE_LOSER_TREND_BREAK
            ]
        ),
        "unified_blowoff_htf_retest_track": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e)
                and e.track
                in (PbuTrack.HTF_DOWNTREND_FAILED_RETEST, PbuTrack.FAST_BLOWOFF_FAILURE)
            ]
        ),
        "unified_blowoff_mtf_rsi_passed": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e) and e.mtf_rsi_gate_passed is True
            ]
        ),
        "tier_a_blowoff": tier_a_blowoff,
        "tier_b_blowoff": _summarize_subset([e for e in episodes if is_pbu_tier_b_blowoff(e)]),
        "unified_blowoff_breadth_ge_25": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e)
                and passes_pbu_breadth_floor(e.enrollment_market_breadth_24h_pct) is True
            ]
        ),
        "unified_blowoff_breadth_lt_25": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e)
                and passes_pbu_breadth_floor(e.enrollment_market_breadth_24h_pct) is False
            ]
        ),
        "unified_blowoff_pump_ge_40": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e)
                and e.pre_peak_pump_pct.is_finite()
                and e.pre_peak_pump_pct >= Decimal("40.0")
            ]
        ),
        "unified_blowoff_above_closed_4h_ema50": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e) and e.below_closed_4h_ema50 is False
            ]
        ),
        "unified_blowoff_btc_below_1h_ema20": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e) and e.btc_below_1h_ema20 is True
            ]
        ),
        "unified_blowoff_btc_at_or_above_1h_ema20": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e) and e.btc_below_1h_ema20 is False
            ]
        ),
        "unified_blowoff_staged_le_2": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e) and e.prior_staging_cycles <= 2
            ]
        ),
        "unified_blowoff_staged_ge_3": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e) and e.prior_staging_cycles >= 3
            ]
        ),
        "unified_blowoff_pk98_ge_090": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e)
                and has_verified_pbu_peak_98h_freshness(e.peak_vs_98h_high_ratio) is True
            ]
        ),
        "unified_blowoff_pk98_lt_090": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e)
                and has_verified_pbu_peak_98h_freshness(e.peak_vs_98h_high_ratio) is False
            ]
        ),
        "unified_blowoff_net_pump_ge_15": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e)
                and has_verified_pbu_net_pump(e.net_pump_vs_72h_open_pct) is True
            ]
        ),
        "unified_blowoff_funding_le_0": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e)
                and e.enrollment_derivatives is not None
                and e.enrollment_derivatives.funding_rate is not None
                and e.enrollment_derivatives.funding_rate.is_finite()
                and e.enrollment_derivatives.funding_rate <= ZERO
            ]
        ),
        "unified_blowoff_funding_lt_neg_5bps": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e)
                and e.enrollment_derivatives is not None
                and e.enrollment_derivatives.funding_rate is not None
                and e.enrollment_derivatives.funding_rate.is_finite()
                and e.enrollment_derivatives.funding_rate < Decimal("-0.0005")
            ]
        ),
        "unified_blowoff_seller_taker_1h": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_unified_blowoff(e)
                and e.enrollment_derivatives is not None
                and e.enrollment_derivatives.taker_buy_sell_ratio_1h is not None
                and e.enrollment_derivatives.taker_buy_sell_ratio_1h.is_finite()
                and e.enrollment_derivatives.taker_buy_sell_ratio_1h < Decimal("1.0")
            ]
        ),
        "score_ge_75_raw": _summarize_subset(
            [e for e in episodes if _raw_score(e) >= PBU_CONVICTION_SCORE_RAW_CHALLENGER_THRESHOLD]
        ),
        "prior_pump_ge_20": _summarize_subset(
            [e for e in episodes if has_verified_pbu_prior_pump(e.pre_peak_pump_pct)]
        ),
        "prior_pump_lt_20": _summarize_subset(
            [e for e in episodes if not has_verified_pbu_prior_pump(e.pre_peak_pump_pct)]
        ),
        "tier_a_ema20_dist_le_6": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_tier_a_blowoff(e)
                and passes_pbu_ema20_distance_cap(e.dist_below_1h_ema20_pct) is True
            ]
        ),
        "tier_a_ema20_dist_gt_6": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_tier_a_blowoff(e)
                and passes_pbu_ema20_distance_cap(e.dist_below_1h_ema20_pct) is False
            ]
        ),
        "tier_a_breadth_le_50": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_tier_a_blowoff(e)
                and passes_pbu_breadth_cap(e.enrollment_market_breadth_24h_pct, max_pct=Decimal("50.0"))
                is True
            ]
        ),
        "tier_a_breadth_le_55": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_tier_a_blowoff(e)
                and passes_pbu_breadth_cap(e.enrollment_market_breadth_24h_pct, max_pct=Decimal("55.0"))
                is True
            ]
        ),
        "tier_a_below_closed_4h_ema50": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_tier_a_blowoff(e) and e.below_closed_4h_ema50 is True
            ]
        ),
        "tier_a_ema20_dist_le_6_and_below_4h_ema50": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_tier_a_blowoff(e)
                and passes_pbu_ema20_distance_cap(e.dist_below_1h_ema20_pct) is True
                and e.below_closed_4h_ema50 is True
            ]
        ),
        "tier_a_net_pump_ge_15": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_tier_a_blowoff(e)
                and has_verified_pbu_net_pump(e.net_pump_vs_72h_open_pct) is True
            ]
        ),
        "tier_a_net_pump_ge_15_and_ema20_le_6": _summarize_subset(
            [
                e
                for e in episodes
                if is_pbu_tier_a_blowoff(e)
                and has_verified_pbu_net_pump(e.net_pump_vs_72h_open_pct) is True
                and passes_pbu_ema20_distance_cap(e.dist_below_1h_ema20_pct) is True
            ]
        ),
        "other": _summarize_subset([e for e in episodes if not is_pbu_unified_blowoff(e)]),
    }
    measured = int(unified_blowoff["measured_count"])
    paired = unified_blowoff["paired_exits"]
    paired_count = int(paired["paired_measured_count"])
    wr = unified_blowoff["positive_rate_pct"]
    pf = unified_blowoff["profit_factor"]
    p33_paired = paired["partial33_t1_075r_be"]
    p33_trail_paired = paired["partial33_t1_075r_trail_paired"]["partial33_t1_075r_trail"]
    p50_paired = paired["partial50_t1_be"]
    # Require defined PF (downside observed & bounded), verified WR, and full sample size.
    baseline_eligible = (
        measured >= PBU_RADAR_ARM_MIN_MEASURED
        and wr is not None
        and wr >= PBU_RADAR_ARM_MIN_POSITIVE_RATE_PCT
        and pf is not None
        and pf >= PBU_RADAR_ARM_MIN_PROFIT_FACTOR
        and int(unified_blowoff["positive_resolved"]) > 0
    )
    partial33_eligible = (
        int(p33_paired["measured_count"]) >= PBU_RADAR_ARM_MIN_MEASURED
        and p33_paired["positive_rate_pct"] is not None
        and p33_paired["positive_rate_pct"] >= PBU_RADAR_ARM_MIN_POSITIVE_RATE_PCT
        and p33_paired["profit_factor"] is not None
        and p33_paired["profit_factor"] >= PBU_RADAR_ARM_MIN_PROFIT_FACTOR
        and int(p33_paired["positive_resolved"]) > 0
    )
    partial33_trail_eligible = (
        int(p33_trail_paired["measured_count"]) >= PBU_RADAR_ARM_MIN_MEASURED
        and p33_trail_paired["positive_rate_pct"] is not None
        and p33_trail_paired["positive_rate_pct"] >= PBU_RADAR_ARM_MIN_POSITIVE_RATE_PCT
        and p33_trail_paired["profit_factor"] is not None
        and p33_trail_paired["profit_factor"] >= PBU_RADAR_ARM_MIN_PROFIT_FACTOR
        and int(p33_trail_paired["positive_resolved"]) > 0
    )
    partial50_eligible = (
        int(p50_paired["measured_count"]) >= PBU_RADAR_ARM_MIN_MEASURED
        and p50_paired["positive_rate_pct"] is not None
        and p50_paired["positive_rate_pct"] >= PBU_RADAR_ARM_MIN_POSITIVE_RATE_PCT
        and p50_paired["profit_factor"] is not None
        and p50_paired["profit_factor"] >= PBU_RADAR_ARM_MIN_PROFIT_FACTOR
        and int(p50_paired["positive_resolved"]) > 0
    )
    # Exit-policy selection requires 30 complete 4-arm paired rows across identical episode IDs.
    exit_comparison_ready = paired_count >= PBU_RADAR_ARM_MIN_MEASURED
    any_arm_eligible = (
        baseline_eligible or partial33_eligible or partial33_trail_eligible or partial50_eligible
    )
    ready = any_arm_eligible and exit_comparison_ready
    if ready:
        status = "ready_for_flag_review"
    elif measured < PBU_RADAR_ARM_MIN_MEASURED:
        status = "collecting_sample"
    elif any_arm_eligible and not exit_comparison_ready:
        status = "collecting_paired_exit_sample"
    else:
        status = "below_edge_threshold"
    graduation_readiness = {
        "cohort": "unified_blowoff",
        "criteria": "unified blow-off (tier_a + tier_b) + pre_peak_pump_pct >= 20% + verified rel_ret_6h_vs_btc < +3pp",
        "min_required_measured": PBU_RADAR_ARM_MIN_MEASURED,
        "min_positive_rate_pct": PBU_RADAR_ARM_MIN_POSITIVE_RATE_PCT,
        "min_profit_factor": PBU_RADAR_ARM_MIN_PROFIT_FACTOR,
        "measured_count": measured,
        "remaining_for_sample": max(0, PBU_RADAR_ARM_MIN_MEASURED - measured),
        "paired_measured_count": paired_count,
        "remaining_for_paired_sample": max(0, PBU_RADAR_ARM_MIN_MEASURED - paired_count),
        "baseline_eligible": baseline_eligible,
        "partial33_eligible": partial33_eligible,
        "partial33_trail_eligible": partial33_trail_eligible,
        "partial50_eligible": partial50_eligible,
        "exit_comparison_ready": exit_comparison_ready,
        "baseline_positive_rate_pct": wr,
        "baseline_profit_factor": pf,
        "be_075r_profit_factor": unified_blowoff["be_075r"]["profit_factor"],
        "partial50_t1_be_positive_rate_pct": unified_blowoff["partial50_t1_be"]["positive_rate_pct"],
        "partial50_t1_be_profit_factor": unified_blowoff["partial50_t1_be"]["profit_factor"],
        "partial33_t1_075r_be_positive_rate_pct": unified_blowoff["partial33_t1_075r_be"]["positive_rate_pct"],
        "partial33_t1_075r_be_profit_factor": unified_blowoff["partial33_t1_075r_be"]["profit_factor"],
        "partial33_t1_075r_trail_positive_rate_pct": unified_blowoff["partial33_t1_075r_trail"]["positive_rate_pct"],
        "partial33_t1_075r_trail_profit_factor": unified_blowoff["partial33_t1_075r_trail"]["profit_factor"],
        "paired_exits": {
            "baseline": paired["baseline"],
            "be_075r": paired["be_075r"],
            "partial50_t1_be": paired["partial50_t1_be"],
            "partial33_t1_075r_be": paired["partial33_t1_075r_be"],
        },
        "ready_for_dedicated_radar_arm": ready,
        "status": status,
    }
    return {
        "validation_status": "shadow_research_only",
        "live_radar_unaffected": True,
        **_summarize_subset(episodes),
        "by_track": by_track,
        "by_tier": by_tier,
        "by_quality": by_quality,
        "graduation_readiness": graduation_readiness,
    }
