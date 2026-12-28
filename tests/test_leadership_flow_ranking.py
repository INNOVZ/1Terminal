"""Tests for Market-Leadership + Smart-Money Flow ranking across domain, adapters, Watchlist, Telegram, and replay."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from algotrader.adapters.binance.client import PUBLIC_PATHS
from algotrader.adapters.binance.futures import BinanceUsdmAdapter
from algotrader.application.auto_watchlist_service import AutoWatchlistService
from algotrader.application.scan_recording import CallTape, RecordingMarketData
from algotrader.application.scan_replay import ReplayMarket, ReplayTape
from algotrader.application.telegram_alerts import build_status_digest_message
from algotrader.domain.leadership_flow import (
    SmartMoneyPositioning,
    compute_leadership_flow,
    extract_leadership_flow_score,
)
from algotrader.domain.models import (
    AssetClass,
    Candle,
    Direction,
    Instrument,
    InstrumentId,
    MarketKind,
    Venue,
)


def _inst(symbol: str = "SOLUSDT", base: str = "SOL") -> Instrument:
    return Instrument(
        id=InstrumentId(venue=Venue.BINANCE_USDM, symbol=symbol),
        asset_class=AssetClass.CRYPTO,
        market_kind=MarketKind.FUTURES,
        base_asset=base,
        quote_asset="USDT",
        price_tick=Decimal("0.01"),
        quantity_step=Decimal("0.1"),
        min_quantity=Decimal("0.1"),
        min_notional=Decimal("5"),
        trading=True,
    )


def _make_1h_series(
    *,
    inst: Instrument,
    ref_at: datetime,
    bars: int = 24,
    start_price: float = 100.0,
    last6_pct: float = 0.0,
    base_qv: float = 1_000_000.0,
    last6_qv_mult: float = 1.0,
    last1_qv_mult: float = 1.0,
    buy_share: float = 0.50,
    include_unclosed_future_bar: bool = False,
) -> list[Candle]:
    """Generate strictly closed 1H bars ending at `ref_at`, with configurable 6h return & turnover."""
    candles: list[Candle] = []
    # Bars 0..bars-7 stay flat at start_price; bars bars-6..bars-1 step smoothly to start_price*(1+last6_pct/100)
    end_price = start_price * (1.0 + last6_pct / 100.0)
    for idx in range(bars):
        closed_at = ref_at - timedelta(hours=(bars - 1 - idx))
        opened_at = closed_at - timedelta(hours=1)
        if idx <= bars - 7:
            close_p = start_price
        else:
            step = (idx - (bars - 7)) / 6.0
            close_p = start_price + (end_price - start_price) * step
        qv = base_qv
        if idx >= bars - 6:
            qv = base_qv * last6_qv_mult
        if idx == bars - 1:
            qv = base_qv * last1_qv_mult
        vol = qv / max(close_p, 1e-6)
        tb_qv = qv * buy_share
        candles.append(
            Candle(
                opened_at=opened_at,
                closed_at=closed_at,
                open=Decimal(f"{close_p:.4f}"),
                high=Decimal(f"{close_p * 1.005:.4f}"),
                low=Decimal(f"{close_p * 0.995:.4f}"),
                close=Decimal(f"{close_p:.4f}"),
                volume=Decimal(f"{vol:.4f}"),
                quote_volume=Decimal(f"{qv:.2f}"),
                taker_buy_volume=Decimal(f"{(tb_qv / max(close_p, 1e-6)):.4f}"),
                taker_buy_quote_volume=Decimal(f"{tb_qv:.2f}"),
                closed=True,
            )
        )
    if include_unclosed_future_bar:
        # Must be ignored by strict closed-bar zero-lookahead guard
        candles.append(
            Candle(
                opened_at=ref_at,
                closed_at=ref_at + timedelta(hours=1),
                open=Decimal(f"{end_price:.4f}"),
                high=Decimal(f"{end_price * 1.50:.4f}"),
                low=Decimal(f"{end_price:.4f}"),
                close=Decimal(f"{end_price * 1.50:.4f}"),
                volume=Decimal("999999"),
                quote_volume=Decimal("99999999"),
                taker_buy_volume=Decimal("999999"),
                taker_buy_quote_volume=Decimal("99999999"),
                closed=False,
            )
        )
    return candles


def _five_of_five_checklist() -> list[dict[str, Any]]:
    return [
        {"title": "Trend Baseline", "passed": True, "status": "passed", "detail": "ok"},
        {"title": "Anti-Chasing Validated", "passed": True, "status": "passed", "detail": "ok"},
        {"title": "Value Acceptance", "passed": True, "status": "passed", "detail": "ok"},
        {"title": "Volatility Compression", "passed": True, "status": "passed", "detail": "ok"},
        {"title": "Smart Money Absorption", "passed": True, "status": "passed", "detail": "ok"},
    ]


def _watchlist_candidate(
    symbol: str,
    *,
    score: float,
    published_at: datetime,
    leadership_flow: dict[str, Any] | None = None,
    price: float = 100.0,
    trigger: float = 102.0,
) -> dict[str, Any]:
    cand: dict[str, Any] = {
        "symbol": symbol,
        "direction": "long",
        "setup_label": "VCP_COMPRESSION_LONG",
        "execution_mode": "CEILING_BREAKOUT",
        "score": str(score),
        "tick_size": "0.01",
        "current_price": str(price),
        "suggested_entry": str(price),
        "breakout_trigger": str(trigger),
        "suggested_stop": str(price * 0.94),
        "suggested_targets": [str(trigger * 1.12), str(trigger * 1.22)],
        "checklist": _five_of_five_checklist(),
        "evaluated_at": published_at.isoformat(),
        "kinetic_reason": "retest_wait_routed_to_watchlist(va6=1.80)",
    }
    if leadership_flow is not None:
        cand["leadership_flow"] = leadership_flow
    return cand


def test_leadership_flow_long_leader_vs_laggard_and_zero_lookahead() -> None:
    ref_at = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    btc = _inst("BTCUSDT", "BTC")
    leader = _inst("LEADUSDT", "LEAD")
    laggard = _inst("LAGUSDT", "LAG")

    btc_bars = _make_1h_series(inst=btc, ref_at=ref_at, last6_pct=0.5)
    leader_perp = _make_1h_series(
        inst=leader,
        ref_at=ref_at,
        last6_pct=8.5,
        last6_qv_mult=2.8,
        last1_qv_mult=3.6,
        buy_share=0.62,
    )
    leader_spot = _make_1h_series(
        inst=leader,
        ref_at=ref_at,
        last6_pct=8.5,
        base_qv=500_000.0,
        last6_qv_mult=3.0,
        last1_qv_mult=4.0,
        buy_share=0.68,
    )
    leader_pos = SmartMoneyPositioning(
        top_trader_ls_ratio=1.90,
        global_ls_ratio=1.15,
        top_trader_prev_6h_ratio=1.60,
        global_prev_6h_ratio=1.20,
        observed_at=ref_at,
        oldest_observed_at=ref_at,
        prev_6h_observed_at=ref_at - timedelta(hours=6),
    )
    laggard_perp = _make_1h_series(
        inst=laggard,
        ref_at=ref_at,
        last6_pct=-2.5,
        last6_qv_mult=0.75,
        last1_qv_mult=0.65,
        buy_share=0.44,
        include_unclosed_future_bar=True,
    )
    laggard_pos = SmartMoneyPositioning(
        top_trader_ls_ratio=0.95,
        global_ls_ratio=1.40,
        top_trader_prev_6h_ratio=1.05,
        global_prev_6h_ratio=1.35,
        observed_at=ref_at,
        oldest_observed_at=ref_at,
        prev_6h_observed_at=ref_at - timedelta(hours=6),
    )

    lf_leader = compute_leadership_flow(
        direction=Direction.LONG,
        perp_candles_1h=leader_perp,
        btc_candles_1h=btc_bars,
        reference_at=ref_at,
        spot_candles_1h=leader_spot,
        positioning=leader_pos,
    )
    lf_laggard = compute_leadership_flow(
        direction=Direction.LONG,
        perp_candles_1h=laggard_perp,
        btc_candles_1h=btc_bars,
        reference_at=ref_at,
        positioning=laggard_pos,
    )

    assert lf_leader is not None and lf_laggard is not None
    assert lf_leader["tier"] == "LEADER"
    assert lf_leader["score"] >= 80.0
    assert lf_leader["rs6_pp"] == pytest.approx(8.0, abs=0.1)
    assert lf_leader["spot_lead_pp"] is not None and lf_leader["spot_lead_pp"] > 0
    assert lf_leader["whale_divergence_ratio"] is not None and lf_leader["whale_divergence_ratio"] > 1.5
    assert set(lf_leader["sources"]) == {"ohlcv_1h", "spot_1h", "binance_ls_ratios"}

    # Unclosed future bar (+50% spike) must NOT pollute laggard RS6 or score
    assert lf_laggard["rs6_pp"] == pytest.approx(-3.0, abs=0.1)
    assert lf_laggard["score"] < 40.0
    assert lf_leader["score"] > lf_laggard["score"] + 40.0


def test_leadership_flow_short_direction_and_climax_taper_and_renormalization() -> None:
    ref_at = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    btc = _inst("BTCUSDT", "BTC")
    short_inst = _inst("DUMPUSDT", "DUMP")

    btc_bars = _make_1h_series(inst=btc, ref_at=ref_at, last6_pct=1.0)
    dump_perp = _make_1h_series(
        inst=short_inst,
        ref_at=ref_at,
        last6_pct=-6.0,
        last6_qv_mult=2.5,
        last1_qv_mult=3.0,
        buy_share=0.47,  # healthy +6% directional net selling (within 0..+8% sweet spot)
    )
    whale_short_pos = SmartMoneyPositioning(
        top_trader_ls_ratio=0.75,
        global_ls_ratio=1.45,
        top_trader_prev_6h_ratio=0.95,
        global_prev_6h_ratio=1.30,
        observed_at=ref_at,
        oldest_observed_at=ref_at,
        prev_6h_observed_at=ref_at - timedelta(hours=6),
    )

    lf_short = compute_leadership_flow(
        direction=Direction.SHORT,
        perp_candles_1h=dump_perp,
        btc_candles_1h=btc_bars,
        reference_at=ref_at,
        positioning=whale_short_pos,
    )
    lf_short_ohlcv_only = compute_leadership_flow(
        direction=Direction.SHORT,
        perp_candles_1h=dump_perp,
        btc_candles_1h=btc_bars,
        reference_at=ref_at,
        spot_candles_1h=None,
        positioning=None,
    )
    assert lf_short is not None and lf_short_ohlcv_only is not None
    assert lf_short["tier"] == "LEADER"
    assert lf_short["score"] >= 80.0
    # Weight renormalization keeps OHLCV-only score on the same 0..100 scale
    assert lf_short_ohlcv_only["score"] >= 75.0
    assert lf_short_ohlcv_only["sources"] == ["ohlcv_1h"]

    # Extreme VA6 climax (>4.0x) penalizes turnover sharply relative to sweet spot (3.0x)
    sweet = _make_1h_series(inst=short_inst, ref_at=ref_at, last6_pct=4.0, last6_qv_mult=3.0, last1_qv_mult=3.0, buy_share=0.53)
    climax_5x = _make_1h_series(inst=short_inst, ref_at=ref_at, last6_pct=4.0, last6_qv_mult=5.2, last1_qv_mult=3.0, buy_share=0.53)
    climax_9x = _make_1h_series(inst=short_inst, ref_at=ref_at, last6_pct=4.0, last6_qv_mult=9.5, last1_qv_mult=3.0, buy_share=0.53)
    lf_sweet = compute_leadership_flow(direction=Direction.LONG, perp_candles_1h=sweet, btc_candles_1h=btc_bars, reference_at=ref_at)
    lf_climax_5x = compute_leadership_flow(direction=Direction.LONG, perp_candles_1h=climax_5x, btc_candles_1h=btc_bars, reference_at=ref_at)
    lf_climax_9x = compute_leadership_flow(direction=Direction.LONG, perp_candles_1h=climax_9x, btc_candles_1h=btc_bars, reference_at=ref_at)
    assert lf_sweet is not None and lf_climax_5x is not None and lf_climax_9x is not None
    assert lf_sweet["components"]["turnover"] > lf_climax_5x["components"]["turnover"] + 10.0
    assert lf_climax_5x["components"]["turnover"] > lf_climax_9x["components"]["turnover"] + 10.0


def test_leadership_flow_penalizes_perp_only_fomo_unless_spot_leads() -> None:
    ref_at = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    btc = _inst("BTCUSDT", "BTC")
    tok = _inst("FOMOUSDT", "FOMO")
    btc_bars = _make_1h_series(inst=btc, ref_at=ref_at, last6_pct=0.0)

    # Healthy Perp CVD (+6%, buy_share=0.53) vs Perp-only FOMO (+24%, buy_share=0.62)
    healthy_perp = _make_1h_series(inst=tok, ref_at=ref_at, last6_pct=4.0, last6_qv_mult=2.5, last1_qv_mult=2.5, buy_share=0.53)
    fomo_perp = _make_1h_series(inst=tok, ref_at=ref_at, last6_pct=4.0, last6_qv_mult=2.5, last1_qv_mult=2.5, buy_share=0.62)
    spot_leading = _make_1h_series(inst=tok, ref_at=ref_at, last6_pct=4.0, base_qv=500_000.0, last6_qv_mult=2.5, last1_qv_mult=2.5, buy_share=0.66)
    spot_lagging = _make_1h_series(inst=tok, ref_at=ref_at, last6_pct=4.0, base_qv=500_000.0, last6_qv_mult=2.5, last1_qv_mult=2.5, buy_share=0.51)

    lf_healthy = compute_leadership_flow(direction=Direction.LONG, perp_candles_1h=healthy_perp, btc_candles_1h=btc_bars, reference_at=ref_at)
    lf_fomo_no_spot = compute_leadership_flow(direction=Direction.LONG, perp_candles_1h=fomo_perp, btc_candles_1h=btc_bars, reference_at=ref_at)
    lf_fomo_spot_lag = compute_leadership_flow(direction=Direction.LONG, perp_candles_1h=fomo_perp, btc_candles_1h=btc_bars, reference_at=ref_at, spot_candles_1h=spot_lagging)
    lf_fomo_spot_lead = compute_leadership_flow(direction=Direction.LONG, perp_candles_1h=fomo_perp, btc_candles_1h=btc_bars, reference_at=ref_at, spot_candles_1h=spot_leading)

    assert lf_healthy is not None and lf_fomo_no_spot is not None and lf_fomo_spot_lag is not None and lf_fomo_spot_lead is not None
    # Healthy +6% Perp CVD strictly beats +24% Perp-only FOMO
    assert lf_healthy["components"]["cvd"] > lf_fomo_no_spot["components"]["cvd"] + 30.0
    assert lf_healthy["score"] > lf_fomo_no_spot["score"] + 5.0
    # When Spot lags behind +24% Perp FOMO, CVD remains heavily penalized
    assert lf_fomo_spot_lag["components"]["cvd"] < 55.0
    # When Spot genuinely leads (+32% > +24%), FOMO penalty is lifted and Spot leadership scores highest
    assert lf_fomo_spot_lead["components"]["cvd"] >= 90.0
    assert lf_fomo_spot_lead["score"] > lf_healthy["score"]


@pytest.mark.asyncio
async def test_binance_adapter_smart_money_positioning_and_fail_open() -> None:
    assert "/futures/data/topLongShortPositionRatio" in PUBLIC_PATHS
    assert "/futures/data/globalLongShortAccountRatio" in PUBLIC_PATHS

    t0 = int(datetime(2026, 12, 28, 6, 0, tzinfo=UTC).timestamp() * 1000)
    t_5h = t0 + 5 * 3_600_000
    t_6h = t0 + 6 * 3_600_000

    class _FakeClient:
        def __init__(self, mode: str = "full") -> None:
            self.mode = mode

        async def request(self, method: str, path: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
            if self.mode == "fail":
                raise TimeoutError("simulated timeout")
            if self.mode == "two_bars_1h":
                if path == "/futures/data/topLongShortPositionRatio":
                    return [
                        {"symbol": "SOLUSDT", "longShortRatio": "1.5000", "timestamp": t_5h},
                        {"symbol": "SOLUSDT", "longShortRatio": "1.8000", "timestamp": t_6h},
                    ]
                return [
                    {"symbol": "SOLUSDT", "longShortRatio": "1.2000", "timestamp": t_5h},
                    {"symbol": "SOLUSDT", "longShortRatio": "1.1000", "timestamp": t_6h},
                ]
            if self.mode == "skewed":
                if path == "/futures/data/topLongShortPositionRatio":
                    return [{"symbol": "SOLUSDT", "longShortRatio": "1.8000", "timestamp": t_6h}]
                return [{"symbol": "SOLUSDT", "longShortRatio": "1.1000", "timestamp": t0}]
            if path == "/futures/data/topLongShortPositionRatio":
                return [
                    {"symbol": "SOLUSDT", "longShortRatio": "1.5000", "timestamp": t0},
                    {"symbol": "SOLUSDT", "longShortRatio": "1.8000", "timestamp": t_6h},
                ]
            if path == "/futures/data/globalLongShortAccountRatio":
                return [
                    {"symbol": "SOLUSDT", "longShortRatio": "1.2000", "timestamp": t0},
                    {"symbol": "SOLUSDT", "longShortRatio": "1.1000", "timestamp": t_6h},
                ]
            return []

    adapter = BinanceUsdmAdapter(_FakeClient("full"))  # type: ignore[arg-type]
    pos = await adapter.smart_money_positioning(_inst("SOLUSDT", "SOL"))
    assert pos is not None
    assert pos["top_trader_ls_ratio"] == pytest.approx(1.8)
    assert pos["global_ls_ratio"] == pytest.approx(1.1)
    assert pos["top_trader_prev_6h_ratio"] == pytest.approx(1.5)
    assert pos["global_prev_6h_ratio"] == pytest.approx(1.2)
    assert pos["observed_at"] == datetime(2026, 12, 28, 12, 0, tzinfo=UTC).isoformat()
    assert pos["oldest_observed_at"] == datetime(2026, 12, 28, 12, 0, tzinfo=UTC).isoformat()
    assert pos["prev_6h_observed_at"] == datetime(2026, 12, 28, 6, 0, tzinfo=UTC).isoformat()

    # When top is 1h newer than global (within 1h skew), observed_at publishes the NEWER
    # constituent so future-lookahead checks cannot be bypassed, and oldest_observed_at carries the older.
    class _OneHourSkewClient:
        async def request(self, method: str, path: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
            if path == "/futures/data/topLongShortPositionRatio":
                return [{"symbol": "SOLUSDT", "longShortRatio": "1.8000", "timestamp": t_6h}]
            return [{"symbol": "SOLUSDT", "longShortRatio": "1.1000", "timestamp": t_5h}]

    skew1h = await BinanceUsdmAdapter(_OneHourSkewClient()).smart_money_positioning(_inst("SOLUSDT", "SOL"))  # type: ignore[arg-type]
    assert skew1h is not None
    assert skew1h["observed_at"] == datetime(2026, 12, 28, 12, 0, tzinfo=UTC).isoformat()
    assert skew1h["oldest_observed_at"] == datetime(2026, 12, 28, 11, 0, tzinfo=UTC).isoformat()

    # Only 2 samples 1h apart MUST NOT fabricate a "6h ago" ratio
    two_bar_adapter = BinanceUsdmAdapter(_FakeClient("two_bars_1h"))  # type: ignore[arg-type]
    pos_2 = await two_bar_adapter.smart_money_positioning(_inst("SOLUSDT", "SOL"))
    assert pos_2 is not None
    assert pos_2["top_trader_prev_6h_ratio"] is None
    assert pos_2["global_prev_6h_ratio"] is None
    assert pos_2["prev_6h_observed_at"] is None

    # Skewed top vs global (>1h apart) fails closed to None
    skewed_adapter = BinanceUsdmAdapter(_FakeClient("skewed"))  # type: ignore[arg-type]
    assert await skewed_adapter.smart_money_positioning(_inst("SOLUSDT", "SOL")) is None

    failing = BinanceUsdmAdapter(_FakeClient("fail"))  # type: ignore[arg-type]
    assert await failing.smart_money_positioning(_inst("SOLUSDT", "SOL")) is None


def test_rs6_rejects_misaligned_or_missing_btc_and_gapped_perp() -> None:
    ref_at = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    btc = _inst("BTCUSDT", "BTC")
    tok = _inst("SYNCUSDT", "SYNC")

    tok_bars = _make_1h_series(inst=tok, ref_at=ref_at, last6_pct=5.0)
    btc_aligned = _make_1h_series(inst=btc, ref_at=ref_at, last6_pct=5.0)
    btc_3h_behind = _make_1h_series(inst=btc, ref_at=ref_at - timedelta(hours=3), last6_pct=-4.0)

    # Aligned BTC: exact 0.00pp RS6
    lf_aligned = compute_leadership_flow(
        direction=Direction.LONG, perp_candles_1h=tok_bars, btc_candles_1h=btc_aligned, reference_at=ref_at
    )
    assert lf_aligned is not None
    assert lf_aligned["rs6_pp"] == pytest.approx(0.0, abs=0.05)
    assert lf_aligned["components"]["rs6"] is not None

    # 20-second BTC shift MUST NOT match (no 1-minute rounding slack)
    btc_20s_shifted = _make_1h_series(inst=btc, ref_at=ref_at - timedelta(seconds=20), last6_pct=-4.0)
    lf_20s = compute_leadership_flow(
        direction=Direction.LONG, perp_candles_1h=tok_bars, btc_candles_1h=btc_20s_shifted, reference_at=ref_at
    )
    assert lf_20s is not None
    assert lf_20s["rs6_pp"] is None
    assert lf_20s["components"]["rs6"] is None

    # BTC ending 3 hours earlier: RS6 MUST be None (never +9.00pp)
    lf_shifted = compute_leadership_flow(
        direction=Direction.LONG, perp_candles_1h=tok_bars, btc_candles_1h=btc_3h_behind, reference_at=ref_at
    )
    assert lf_shifted is not None
    assert lf_shifted["rs6_pp"] is None
    assert lf_shifted["components"]["rs6"] is None

    # Missing BTC: RS6 MUST be None (never +5.00pp absolute return mislabeled as RS6)
    lf_no_btc = compute_leadership_flow(
        direction=Direction.LONG, perp_candles_1h=tok_bars, btc_candles_1h=(), reference_at=ref_at
    )
    assert lf_no_btc is not None
    assert lf_no_btc["rs6_pp"] is None
    assert lf_no_btc["components"]["rs6"] is None

    # Gapped perp series (missing 1h bar inside last 6h) or stale perp (>2h old) returns None
    gapped_perp = [b for i, b in enumerate(tok_bars) if i != len(tok_bars) - 3]
    assert compute_leadership_flow(
        direction=Direction.LONG, perp_candles_1h=gapped_perp, btc_candles_1h=btc_aligned, reference_at=ref_at
    ) is None
    stale_perp = _make_1h_series(inst=tok, ref_at=ref_at - timedelta(hours=4), last6_pct=5.0)
    assert compute_leadership_flow(
        direction=Direction.LONG, perp_candles_1h=stale_perp, btc_candles_1h=btc_aligned, reference_at=ref_at
    ) is None


def test_thin_or_stale_spot_and_stale_positioning_cannot_cancel_fomo_penalty() -> None:
    ref_at = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    btc = _inst("BTCUSDT", "BTC")
    tok = _inst("THINUSDT", "THIN")
    btc_bars = _make_1h_series(inst=btc, ref_at=ref_at, last6_pct=0.0)
    fomo_perp = _make_1h_series(
        inst=tok, ref_at=ref_at, last6_pct=4.0, base_qv=1_000_000.0, last6_qv_mult=2.0, last1_qv_mult=2.0, buy_share=0.61
    )
    # 0.001% Spot volume share (tiny dust) with huge buy_share=0.90
    tiny_spot = _make_1h_series(
        inst=tok, ref_at=ref_at, last6_pct=4.0, base_qv=10.0, last6_qv_mult=2.0, last1_qv_mult=2.0, buy_share=0.90
    )
    # Day-old Spot bars (24h stale) with high volume & buy_share=0.90
    stale_spot = _make_1h_series(
        inst=tok, ref_at=ref_at - timedelta(hours=24), last6_pct=4.0, base_qv=500_000.0, last6_qv_mult=2.0, last1_qv_mult=2.0, buy_share=0.90
    )
    # Stale positioning (>2.5h old), untimestamped positioning, and future-constituent positioning MUST all be rejected
    stale_pos = SmartMoneyPositioning(
        top_trader_ls_ratio=2.5,
        global_ls_ratio=1.0,
        observed_at=ref_at - timedelta(hours=5),
    )
    untimestamped_pos = SmartMoneyPositioning(
        top_trader_ls_ratio=2.5,
        global_ls_ratio=1.0,
        top_trader_prev_6h_ratio=1.2,
    )
    future_constituent_pos = SmartMoneyPositioning(
        top_trader_ls_ratio=2.5,
        global_ls_ratio=1.0,
        observed_at=ref_at + timedelta(minutes=10),
        oldest_observed_at=ref_at - timedelta(minutes=50),
    )

    lf_base = compute_leadership_flow(direction=Direction.LONG, perp_candles_1h=fomo_perp, btc_candles_1h=btc_bars, reference_at=ref_at)
    lf_tiny = compute_leadership_flow(direction=Direction.LONG, perp_candles_1h=fomo_perp, btc_candles_1h=btc_bars, reference_at=ref_at, spot_candles_1h=tiny_spot)
    lf_stale_spot = compute_leadership_flow(direction=Direction.LONG, perp_candles_1h=fomo_perp, btc_candles_1h=btc_bars, reference_at=ref_at, spot_candles_1h=stale_spot)
    lf_stale_pos = compute_leadership_flow(direction=Direction.LONG, perp_candles_1h=fomo_perp, btc_candles_1h=btc_bars, reference_at=ref_at, positioning=stale_pos)
    lf_untimestamped = compute_leadership_flow(direction=Direction.LONG, perp_candles_1h=fomo_perp, btc_candles_1h=btc_bars, reference_at=ref_at, positioning=untimestamped_pos)
    lf_future_pos = compute_leadership_flow(direction=Direction.LONG, perp_candles_1h=fomo_perp, btc_candles_1h=btc_bars, reference_at=ref_at, positioning=future_constituent_pos)

    assert lf_base is not None and lf_tiny is not None and lf_stale_spot is not None and lf_stale_pos is not None
    assert lf_untimestamped is not None and lf_future_pos is not None
    assert lf_tiny["score"] == lf_base["score"]
    assert lf_tiny["spot_cvd_6h_pct"] is None
    assert "spot_1h" not in lf_tiny["sources"]
    assert lf_stale_spot["score"] == lf_base["score"]
    assert lf_stale_spot["spot_cvd_6h_pct"] is None
    assert lf_stale_pos["score"] == lf_base["score"]
    assert "binance_ls_ratios" not in lf_stale_pos["sources"]
    assert lf_untimestamped["score"] == lf_base["score"]
    assert lf_untimestamped["components"]["positioning"] is None
    assert "binance_ls_ratios" not in lf_untimestamped["sources"]
    assert lf_future_pos["score"] == lf_base["score"]
    assert "binance_ls_ratios" not in lf_future_pos["sources"]


def test_auto_watchlist_persists_and_ranks_by_leadership_flow(tmp_path: Path) -> None:
    db_path = tmp_path / "watch.sqlite"
    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)

    high_static_laggard = _watchlist_candidate(
        "LAGUSDT",
        score=94.0,
        published_at=now,
        price=101.0,
        trigger=102.0,
        leadership_flow={"score": 46.5, "tier": "NEUTRAL", "computed_at": now.isoformat(), "rs6_pp": -1.2, "va1": 0.9, "va6": 1.0},
    )
    strong_leader = _watchlist_candidate(
        "LEADUSDT",
        score=68.0,
        published_at=now,
        price=100.0,
        trigger=103.0,
        leadership_flow={"score": 87.4, "tier": "LEADER", "computed_at": now.isoformat(), "rs6_pp": 7.8, "va1": 3.4, "va6": 2.6, "whale_divergence_ratio": 1.55},
    )

    # Default shadow mode (leadership_flow_ranking_enabled=False): persists leadership_flow
    # for display while keeping exact legacy trigger-proximity / static-score ordering!
    svc_shadow = AutoWatchlistService(db_path=str(db_path))
    ep_lag = svc_shadow.enroll_pre_ignition_coil(high_static_laggard, published_at=now)
    ep_lead = svc_shadow.enroll_pre_ignition_coil(strong_leader, published_at=now)
    assert ep_lag is not None and ep_lead is not None
    shadow_payload = svc_shadow.build_response(now=now)
    assert [row["symbol"] for row in shadow_payload["watchlist"]] == ["LAGUSDT", "LEADUSDT"]
    assert extract_leadership_flow_score(shadow_payload["watchlist"][1].get("leadership_flow")) == pytest.approx(87.4)

    # Active ranking mode (leadership_flow_ranking_enabled=True): ranks fresh leadership_flow first
    svc_active = AutoWatchlistService(db_path=str(db_path), leadership_flow_ranking_enabled=True)
    payload = svc_active.build_response(now=now)
    wl = payload["watchlist"]
    assert [row["symbol"] for row in wl] == ["LEADUSDT", "LAGUSDT"]
    assert extract_leadership_flow_score(wl[0].get("leadership_flow")) == pytest.approx(87.4)

    # Stale (>6h) leadership_flow is NOT allowed to outrank fresh cards in active mode
    payload_stale = svc_active.build_response(now=now + timedelta(hours=8))
    assert [row["symbol"] for row in payload_stale["watchlist"]] == ["LAGUSDT", "LEADUSDT"]

    # Re-seeing an existing coil updates its leadership_flow in-place
    updated_lag = dict(high_static_laggard)
    t_upd = now + timedelta(minutes=15)
    updated_lag["leadership_flow"] = {"score": 92.0, "tier": "LEADER", "computed_at": t_upd.isoformat(), "rs6_pp": 9.1, "va1": 4.2, "va6": 3.1}
    svc_active.enroll_pre_ignition_coil(updated_lag, published_at=t_upd)
    payload_after = svc_active.build_response(now=t_upd)
    assert [row["symbol"] for row in payload_after["watchlist"]] == ["LAGUSDT", "LEADUSDT"]


def test_telegram_status_digest_respects_shadow_flag_and_freshness() -> None:
    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    fresh_iso = (now - timedelta(minutes=30)).isoformat()
    stale_iso = (now - timedelta(hours=10)).isoformat()
    radar = [
        {
            "symbol": "STATICUSDT",
            "direction": "long",
            "score": "92.0",
            "suggested_entry": "1.00",
            "suggested_targets": ["1.12"],
            "leadership_flow": {"score": 52.0, "tier": "NEUTRAL", "computed_at": fresh_iso},
        },
        {
            "symbol": "FLOWUSDT",
            "direction": "long",
            "score": "71.0",
            "suggested_entry": "2.00",
            "suggested_targets": ["2.24"],
            "leadership_flow": {"score": 88.0, "tier": "LEADER", "computed_at": fresh_iso},
        },
    ]
    watchlist = [
        {
            "episode_id": "w1",
            "symbol": "SLOWUSDT",
            "direction": "long",
            "score": 91.0,
            "target_1": 1.15,
            "current_return_pct": 0.5,
            "leadership_flow": {"score": 49.0, "tier": "NEUTRAL", "computed_at": fresh_iso},
        },
        {
            "episode_id": "w2",
            "symbol": "FASTUSDT",
            "direction": "long",
            "score": 66.0,
            "target_1": 2.30,
            "current_return_pct": 1.8,
            "leadership_flow": {"score": 86.0, "tier": "LEADER", "computed_at": fresh_iso},
        },
        {
            "episode_id": "w3",
            "symbol": "STALEUSDT",
            "direction": "long",
            "score": 60.0,
            "target_1": 3.00,
            "current_return_pct": 0.2,
            "leadership_flow": {"score": 99.0, "tier": "LEADER", "computed_at": stale_iso},
        },
    ]
    # Default shadow mode (use_leadership_flow_ranking=False): preserves legacy ordering
    msg_shadow = build_status_digest_message(
        radar_opportunities=radar,
        watchlist_rows=watchlist,
        interval_hours=4,
        app_base_url="https://alfaterminal.online",
        now=now,
    )
    assert msg_shadow.html_text.index("STATIC") < msg_shadow.html_text.index("FLOW")
    assert msg_shadow.html_text.index("SLOW") < msg_shadow.html_text.index("FAST")
    assert "F88" not in msg_shadow.html_text

    # Active mode (use_leadership_flow_ranking=True): fresh FLOW leads, stale FLOW (99) does not jump ahead
    msg_active = build_status_digest_message(
        radar_opportunities=radar,
        watchlist_rows=watchlist,
        interval_hours=4,
        app_base_url="https://alfaterminal.online",
        now=now,
        use_leadership_flow_ranking=True,
    )
    assert msg_active.html_text.index("FLOW") < msg_active.html_text.index("STATIC")
    assert "F88" in msg_active.html_text
    assert msg_active.html_text.index("FAST") < msg_active.html_text.index("SLOW")
    assert msg_active.html_text.index("SLOW") < msg_active.html_text.index("STALE")


@pytest.mark.asyncio
async def test_recording_and_replay_tape_optional_leadership_calls() -> None:
    inst = _inst("SOLUSDT", "SOL")
    ref_at = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    spot_bars = _make_1h_series(inst=inst, ref_at=ref_at, bars=8, last6_pct=4.0)

    class _StubMarket:
        venue = Venue.BINANCE_USDM

        async def instruments(self) -> Sequence[Instrument]:
            return (inst,)

        async def quotes(self, instruments: Sequence[Instrument]) -> Sequence[Any]:
            return ()

        async def candles(self, instrument: Instrument, interval: str, limit: int) -> Sequence[Candle]:
            return spot_bars

    class _StubDeriv:
        async def smart_money_positioning(self, instrument: Instrument) -> dict[str, float | None]:
            return {
                "top_trader_ls_ratio": 1.75,
                "global_ls_ratio": 1.10,
                "top_trader_prev_6h_ratio": 1.50,
                "global_prev_6h_ratio": 1.15,
            }

    class _FailingSpot:
        async def candles(self, instrument: Instrument, interval: str, limit: int) -> Sequence[Candle]:
            raise RuntimeError("perp-only symbol without spot pair")

    tape = CallTape()
    rec = RecordingMarketData(
        _StubMarket(),  # type: ignore[arg-type]
        _StubDeriv(),  # type: ignore[arg-type]
        tape,
        spot_market=_FailingSpot(),  # type: ignore[arg-type]
    )
    pos = await rec.smart_money_positioning(inst)
    spot = await rec.spot_candles(inst, "1h", 8)
    assert tape.recording_error is None
    assert pos is not None and pos["top_trader_ls_ratio"] == 1.75
    assert spot == ()

    # Replay consumes both recorded optional calls cleanly
    replay_tape = ReplayTape(tuple(tape.calls))
    rm = ReplayMarket(replay_tape)
    assert await rm.smart_money_positioning(inst) == pos
    assert await rm.spot_candles(inst, "1h", 8) == ()
    replay_tape.assert_consumed()

    # Legacy tape without those calls still returns safe defaults without failing
    legacy_tape = ReplayTape(())
    legacy_rm = ReplayMarket(legacy_tape)
    assert await legacy_rm.smart_money_positioning(inst) is None
    assert await legacy_rm.spot_candles(inst, "1h", 8) == ()
    legacy_tape.assert_consumed()


@pytest.mark.asyncio
async def test_screener_ranks_finalists_by_leadership_flow_over_static_score(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from algotrader.application.crypto_screener import CryptoOpportunityScreener
    from algotrader.config import Settings
    from algotrader.domain.crypto_screener_models import (
        ChecklistVerification,
        CryptoMarketRegime,
        CryptoOpportunity,
        CryptoScreenerScoreBreakdown,
        ScreenerMode,
        SetupLabel,
    )
    from algotrader.domain.models import Quote
    from tests.test_top_gainer_short_watch import _macro

    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    btc = _inst("BTCUSDT", "BTC")
    leader_radar = _inst("LEADUSDT", "LEAD")
    laggard_radar = _inst("LAGUSDT", "LAG")
    leader_coil = _inst("COILLEADUSDT", "COILLEAD")
    laggard_coil = _inst("COILLAGUSDT", "COILLAG")

    btc_1h = _make_1h_series(inst=btc, ref_at=now, last6_pct=0.0)
    lead_1h = _make_1h_series(inst=leader_radar, ref_at=now, last6_pct=9.0, last6_qv_mult=3.0, last1_qv_mult=4.0, buy_share=0.65)
    lag_1h = _make_1h_series(inst=laggard_radar, ref_at=now, last6_pct=-2.0, last6_qv_mult=0.7, last1_qv_mult=0.7, buy_share=0.45)

    def _quote(inst: Instrument) -> Quote:
        return Quote(
            instrument_id=inst.id,
            bid=Decimal("99.95"),
            ask=Decimal("100.05"),
            last=Decimal("100.00"),
            quote_volume_24h=Decimal("50000000"),
            observed_at=now,
        )

    def _opp(inst: Instrument, *, score: Decimal, lane: str) -> CryptoOpportunity:
        return CryptoOpportunity(
            instrument=inst,
            direction=Direction.LONG,
            regime=CryptoMarketRegime.STRONG_TREND_UP,
            setup_label=SetupLabel.VCP_COMPRESSION_LONG,
            score=score,
            score_breakdown=CryptoScreenerScoreBreakdown(
                trend_score=Decimal("80"),
                momentum_score=Decimal("80"),
                derivatives_score=Decimal("80"),
                alpha_score=Decimal("80"),
                volume_score=Decimal("80"),
                structure_score=Decimal("80"),
                macro_multiplier=Decimal("1.0"),
                final_composite_score=score,
            ),
            current_price=Decimal("100.00"),
            atr14=Decimal("2.00"),
            suggested_entry=Decimal("100.00"),
            breakout_trigger=Decimal("102.00"),
            suggested_stop=Decimal("94.00"),
            suggested_targets=(Decimal("114.00"), Decimal("124.00")),
            risk_reward_ratio=Decimal("2.3"),
            btc_beta=Decimal("1.0"),
            residual_return_24h=Decimal("0.02"),
            funding_rate=Decimal("0.0001"),
            oi_change_1h=Decimal("0.01"),
            taker_ratio=Decimal("1.10"),
            rationale=("test",),
            macro_narrative="test",
            checklist=(
                ("Trend Baseline", True, "ok"),
                ("Anti-Chasing Validated", True, "ok"),
                ("Value Acceptance", True, "ok"),
                ("Volatility Compression", True, "ok"),
                ("Smart Money Absorption", True, "ok"),
            ),
            checklist_verification=ChecklistVerification(
                value_acceptance=True,
                volatility_structure=True,
                momentum_alignment=True,
                volume_microstructure=True,
                derivatives_positioning=True,
            ),
            evaluated_at=now,
            conviction=score,
            publication_lane=lane,
        )

    instruments = [btc, leader_radar, laggard_radar, leader_coil, laggard_coil]
    market, macro = AsyncMock(), AsyncMock()
    market.instruments.return_value = instruments
    market.quotes.return_value = [_quote(i) for i in instruments]
    market.candles.return_value = btc_1h
    market.spot_candles = AsyncMock(return_value=())
    macro.get_context.return_value = _macro(now)

    # 1. Default shadow mode (leadership_flow_ranking_enabled=False):
    # Preserves legacy slot selection while computing leadership_flow + persisted shadow journal + metering.
    from algotrader.domain.scan_observations import ScanDecisionJournal

    shadow_journal = ScanDecisionJournal()
    screener_shadow = CryptoOpportunityScreener(
        Settings(_env_file=None, kinetic_ignition_v33_enabled=True),
        macro_provider=macro,
        evaluated_at=now,
        journal=shadow_journal,
    )

    candles_map = {
        "LEADUSDT": lead_1h,
        "LAGUSDT": lag_1h,
        "COILLEADUSDT": lead_1h,
        "COILLAGUSDT": lag_1h,
    }
    opps_map = {
        "LEADUSDT": _opp(leader_radar, score=Decimal("70.0"), lane="ON_RADAR"),
        "LAGUSDT": _opp(laggard_radar, score=Decimal("94.0"), lane="ON_RADAR"),
        "COILLEADUSDT": _opp(leader_coil, score=Decimal("68.0"), lane="WATCHLIST_COIL"),
        "COILLAGUSDT": _opp(laggard_coil, score=Decimal("95.0"), lane="WATCHLIST_COIL"),
    }

    async def _fake_eval(**kwargs: Any) -> list[CryptoOpportunity]:
        inst = kwargs["inst"]
        sym = inst.id.symbol
        if sym in candles_map and kwargs.get("candle_cache") is not None:
            kwargs["candle_cache"][sym] = (candles_map[sym], (), ())
        opp = opps_map.get(sym)
        return [replace(opp)] if opp is not None else []

    monkeypatch.setattr(screener_shadow, "_evaluate_single", _fake_eval)

    shadow_result = await screener_shadow.screen(
        market,
        max_symbols=10,
        min_score=Decimal("0"),
        mode=ScreenerMode.ALL,
        enforce_quality=False,
    )
    assert [o.instrument.id.symbol for o in shadow_result] == [
        "LAGUSDT",
        "LEADUSDT",
        "COILLAGUSDT",
        "COILLEADUSDT",
    ]
    assert screener_shadow.scan_counts["lf_finalists_considered"] == 4
    assert screener_shadow.scan_counts["lf_spot_requests"] == 4
    assert screener_shadow.scan_counts["lf_enrichment_timed_out"] == 0
    assert screener_shadow.last_leadership_flow_shadow is not None
    assert screener_shadow.last_leadership_flow_shadow["ranking_mode"] == "shadow"
    assert screener_shadow.last_leadership_flow_shadow["order_changed"] is True
    assert screener_shadow.last_leadership_flow_shadow["flow_radar"] == ["LEADUSDT", "LAGUSDT"]
    assert screener_shadow.last_leadership_flow_shadow["flow_watchlist"] == [
        "COILLEADUSDT",
        "COILLAGUSDT",
    ]
    assert screener_shadow.last_leadership_flow_shadow["evaluated_at"] == now.isoformat()
    assert len(screener_shadow.last_leadership_flow_shadow["candidates"]) == 4
    shadow_events = [
        ev for ev in shadow_journal.snapshot() if ev.get("stage") == "leadership_flow_shadow"
    ]
    assert len(shadow_events) == 1
    assert shadow_events[0]["evaluated_at"] == now.isoformat()
    assert shadow_events[0]["flow_radar"] == ["LEADUSDT", "LAGUSDT"]

    # 2. Explicit opt-in active mode (leadership_flow_ranking_enabled=True):
    screener_active = CryptoOpportunityScreener(
        Settings(
            _env_file=None,
            kinetic_ignition_v33_enabled=True,
            leadership_flow_ranking_enabled=True,
        ),
        macro_provider=macro,
        evaluated_at=now,
    )
    monkeypatch.setattr(screener_active, "_evaluate_single", _fake_eval)
    result = await screener_active.screen(
        market,
        max_symbols=10,
        min_score=Decimal("0"),
        mode=ScreenerMode.ALL,
        enforce_quality=False,
    )
    ordered_syms = [o.instrument.id.symbol for o in result]
    # ON_RADAR stays ahead of WATCHLIST_COIL, and within BOTH lanes the higher leadership_flow leader
    # (lower static score 70 / 68) beats the higher static-score laggard (94 / 95).
    assert ordered_syms == ["LEADUSDT", "LAGUSDT", "COILLEADUSDT", "COILLAGUSDT"]
    assert result[0].leadership_flow is not None
    assert result[1].leadership_flow is not None
    assert result[0].leadership_flow["score"] > result[1].leadership_flow["score"] + 30.0


@pytest.mark.asyncio
async def test_scout_wrappers_wire_production_spot_market_and_positioning() -> None:
    from unittest.mock import AsyncMock

    from algotrader.application.kinetic_scout_service import _ScoutDerivatives, _SubsetScoutMarket

    inst = _inst("SOLUSDT", "SOL")
    ref_at = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    spot_bars = _make_1h_series(inst=inst, ref_at=ref_at, bars=8, last6_pct=3.0)
    pos_payload = {
        "top_trader_ls_ratio": 1.6,
        "global_ls_ratio": 1.1,
        "top_trader_prev_6h_ratio": 1.4,
        "global_prev_6h_ratio": 1.1,
        "observed_at": ref_at.isoformat(),
        "oldest_observed_at": ref_at.isoformat(),
        "prev_6h_observed_at": (ref_at - timedelta(hours=6)).isoformat(),
    }

    # Production Futures adapter has NO `spot_candles` method; Spot adapter is passed separately!
    class _FuturesOnlyMarket:
        venue = Venue.BINANCE_USDM

        async def instruments(self) -> Sequence[Instrument]:
            return (inst,)

        async def quotes(self, instruments: Sequence[Instrument]) -> Sequence[Any]:
            return ()

        async def candles(self, instrument: Instrument, interval: str, limit: int) -> Sequence[Candle]:
            return ()

    class _SpotMarket:
        venue = Venue.BINANCE_SPOT

        async def instruments(self) -> Sequence[Instrument]:
            return (inst,)

        async def quotes(self, instruments: Sequence[Instrument]) -> Sequence[Any]:
            return ()

        async def candles(self, instrument: Instrument, interval: str, limit: int) -> Sequence[Candle]:
            return spot_bars

    subset = _SubsetScoutMarket(
        _FuturesOnlyMarket(),  # type: ignore[arg-type]
        [inst],
        {},
        spot_market=_SpotMarket(),  # type: ignore[arg-type]
    )
    assert await subset.spot_candles(inst, "1h", 8) == tuple(spot_bars)

    inner_deriv = AsyncMock()
    inner_deriv.smart_money_positioning.return_value = pos_payload
    scout_deriv = _ScoutDerivatives(inner_deriv)
    assert await scout_deriv.smart_money_positioning(inst) == pos_payload


@pytest.mark.asyncio
async def test_shared_deadline_timeout_replays_deterministically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from dataclasses import replace

    from algotrader.application import crypto_screener as cs_mod
    from algotrader.application.crypto_screener import CryptoOpportunityScreener
    from algotrader.application.scan_recording import CallTape, RecordingMarketData
    from algotrader.application.scan_replay import ReplayMarket, ReplayTape
    from algotrader.config import Settings
    from algotrader.domain.crypto_screener_models import (
        ChecklistVerification,
        CryptoMarketRegime,
        CryptoOpportunity,
        CryptoScreenerScoreBreakdown,
        ScreenerMode,
        SetupLabel,
    )
    from algotrader.domain.models import Quote
    from tests.test_top_gainer_short_watch import _macro

    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    btc = _inst("BTCUSDT", "BTC")
    tok = _inst("SLOWSPOTUSDT", "SLOWSPOT")
    btc_1h = _make_1h_series(inst=btc, ref_at=now, last6_pct=0.0)
    tok_1h = _make_1h_series(inst=tok, ref_at=now, last6_pct=5.0, last6_qv_mult=2.0, last1_qv_mult=2.0, buy_share=0.53)
    quote_map = {
        i.id.symbol: Quote(
            instrument_id=i.id,
            bid=Decimal("99.95"),
            ask=Decimal("100.05"),
            last=Decimal("100.00"),
            quote_volume_24h=Decimal("50000000"),
            observed_at=now,
        )
        for i in (btc, tok)
    }

    class _BaseMarket:
        venue = Venue.BINANCE_USDM

        async def instruments(self) -> Sequence[Instrument]:
            return (btc, tok)

        async def quotes(self, instruments: Sequence[Instrument]) -> Sequence[Quote]:
            return tuple(quote_map[i.id.symbol] for i in instruments)

        async def candles(self, instrument: Instrument, interval: str, limit: int) -> Sequence[Candle]:
            return btc_1h if instrument.id.symbol == "BTCUSDT" else tok_1h

    class _HangingSpot:
        async def candles(self, instrument: Instrument, interval: str, limit: int) -> Sequence[Candle]:
            await asyncio.sleep(5.0)
            return ()

    class _MacroStub:
        async def get_context(self) -> Any:
            return _macro(now)

    # Shorten shared enrichment deadline to 0.05s for fast deterministic cancellation test
    real_wait = asyncio.wait

    async def _fast_wait(fs: Any, *, timeout: float | None = None, **kwargs: Any) -> Any:
        return await real_wait(fs, timeout=0.05 if timeout == 8.0 else timeout, **kwargs)

    monkeypatch.setattr(cs_mod.asyncio, "wait", _fast_wait)

    proto = CryptoOpportunity(
        instrument=tok,
        direction=Direction.LONG,
        regime=CryptoMarketRegime.STRONG_TREND_UP,
        setup_label=SetupLabel.VCP_COMPRESSION_LONG,
        score=Decimal("82.0"),
        score_breakdown=CryptoScreenerScoreBreakdown(
            trend_score=Decimal("80"),
            momentum_score=Decimal("80"),
            derivatives_score=Decimal("80"),
            alpha_score=Decimal("80"),
            volume_score=Decimal("80"),
            structure_score=Decimal("80"),
            macro_multiplier=Decimal("1.0"),
            final_composite_score=Decimal("82.0"),
        ),
        current_price=Decimal("100.00"),
        atr14=Decimal("2.00"),
        suggested_entry=Decimal("100.00"),
        breakout_trigger=Decimal("102.00"),
        suggested_stop=Decimal("94.00"),
        suggested_targets=(Decimal("114.00"), Decimal("124.00")),
        risk_reward_ratio=Decimal("2.3"),
        btc_beta=Decimal("1.0"),
        residual_return_24h=Decimal("0.02"),
        funding_rate=Decimal("0.0001"),
        oi_change_1h=Decimal("0.01"),
        taker_ratio=Decimal("1.10"),
        rationale=("test",),
        macro_narrative="test",
        checklist=(
            ("Trend Baseline", True, "ok"),
            ("Anti-Chasing Validated", True, "ok"),
            ("Value Acceptance", True, "ok"),
            ("Volatility Compression", True, "ok"),
            ("Smart Money Absorption", True, "ok"),
        ),
        checklist_verification=ChecklistVerification(
            value_acceptance=True,
            volatility_structure=True,
            momentum_alignment=True,
            volume_microstructure=True,
            derivatives_positioning=True,
        ),
        evaluated_at=now,
        conviction=Decimal("82.0"),
        publication_lane="ON_RADAR",
    )

    async def _fake_eval(**kwargs: Any) -> list[CryptoOpportunity]:
        inst = kwargs["inst"]
        if inst.id.symbol == "SLOWSPOTUSDT":
            if kwargs.get("candle_cache") is not None:
                kwargs["candle_cache"]["SLOWSPOTUSDT"] = (tok_1h, (), ())
            return [replace(proto)]
        return []

    tape = CallTape()
    rec_market = RecordingMarketData(
        _BaseMarket(),  # type: ignore[arg-type]
        None,
        tape,
        spot_market=_HangingSpot(),  # type: ignore[arg-type]
    )
    live_screener = CryptoOpportunityScreener(
        Settings(_env_file=None),
        macro_provider=_MacroStub(),
        evaluated_at=now,
    )
    monkeypatch.setattr(live_screener, "_evaluate_single", _fake_eval)
    live_out = await live_screener.screen(
        rec_market,
        max_symbols=5,
        min_score=Decimal("0"),
        mode=ScreenerMode.ALL,
        enforce_quality=False,
    )
    assert tape.recording_error is None
    assert live_screener.scan_counts["lf_enrichment_timed_out"] == 1
    assert live_screener.scan_counts["lf_spot_requests"] == 1
    assert len(live_out) == 1 and live_out[0].leadership_flow is not None
    assert live_out[0].leadership_flow["sources"] == ["ohlcv_1h"]

    # Offline replay MUST produce identical timeout count, request count, and leadership_flow output!
    replay_tape = ReplayTape(tuple(tape.calls))
    replay_market = ReplayMarket(replay_tape)
    replay_screener = CryptoOpportunityScreener(
        Settings(_env_file=None),
        macro_provider=_MacroStub(),
        evaluated_at=now,
    )
    monkeypatch.setattr(replay_screener, "_evaluate_single", _fake_eval)
    replay_out = await replay_screener.screen(
        replay_market,
        max_symbols=5,
        min_score=Decimal("0"),
        mode=ScreenerMode.ALL,
        enforce_quality=False,
    )
    replay_tape.assert_consumed()
    assert replay_screener.scan_counts == live_screener.scan_counts
    assert [o.as_dict() for o in replay_out] == [o.as_dict() for o in live_out]

