"""Pure OHLCV pre-qualification rules shared by ST2 observer and Stage-2 probe allocation."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from algotrader.domain.indicators import bollinger_bands, ema, keltner_channels
from algotrader.domain.models import Candle, Quote

D = Decimal
HOUR = timedelta(hours=1)
ST2_PROBE_CAP = 10
BASE_RETURN_24H_CAP = D("0.085")
BASE_RS6_FLOOR = D("2")
BASE_COMPRESSION_CAP = D("0.22")
BW055_UPTREND_MAX_BANDWIDTH = D("0.55")
BW055_UPTREND_MIN_VOLUME = D("5000000")

NON_CRYPTO_PEGGED_BASES = frozenset({
    "PAXG", "XAU", "XAG", "XAUT", "COPPER", "SPY", "QQQ",
    "USDT", "USDC", "FDUSD", "TUSD", "USDP", "DAI", "EUR",
})
EXCLUDED_INDEX_SYMBOLS = frozenset({"BTCUSDT", "BTCDOMUSDT", "DEFIUSDT", "ALLUSDT"})
EXCLUDED_INDEX_BASES = frozenset({"BTCDOM", "DEFI"})


def is_non_crypto_pegged(symbol: str) -> bool:
    base = symbol[:-4] if symbol.endswith("USDT") else symbol
    return (
        symbol in EXCLUDED_INDEX_SYMBOLS
        or base in EXCLUDED_INDEX_BASES
        or base in NON_CRYPTO_PEGGED_BASES
        or symbol in NON_CRYPTO_PEGGED_BASES
    )


def closed_window(
    bars: Sequence[Candle],
    at: datetime,
    interval: timedelta,
    *,
    required: int,
    limit: int,
) -> list[Candle]:
    closed = sorted(
        (c for c in bars if c.closed and c.closed_at.tzinfo is not None and c.closed_at <= at),
        key=lambda c: c.closed_at,
    )[-limit:]
    if len(closed) < required or not timedelta(0) <= at - closed[-1].closed_at < interval:
        return []
    for c in closed:
        if (
            c.opened_at.tzinfo is None
            or not interval - timedelta(seconds=1) <= c.closed_at - c.opened_at <= interval
            or not all(p.is_finite() and p > 0 for p in (c.open, c.high, c.low, c.close))
            or not c.low <= min(c.open, c.close) <= max(c.open, c.close) <= c.high
        ):
            return []
    if any(b.opened_at - a.opened_at != interval for a, b in zip(closed, closed[1:], strict=False)):
        return []
    return closed


def btc_closed_history(bars: Sequence[Candle], at: datetime) -> list[Candle]:
    for required, limit in ((200, 240), (25, 25), (10, 10)):
        window = closed_window(bars, at, HOUR, required=required, limit=limit)
        if window:
            return window
    return []


def observed_top10_symbols(
    quotes: Sequence[Quote],
    excluded_symbols: set[str] | frozenset[str] = frozenset(),
) -> set[str]:
    ranked_board = sorted(
        (
            q
            for q in quotes
            if q.is_valid_book
            and q.instrument_id.symbol.endswith("USDT")
            and q.instrument_id.symbol not in EXCLUDED_INDEX_SYMBOLS
            and q.instrument_id.symbol not in excluded_symbols
            and not is_non_crypto_pegged(q.instrument_id.symbol)
            and q.quote_volume_24h >= 500_000
            and q.price_change_pct_24h is not None
            and q.price_change_pct_24h.is_finite()
        ),
        key=lambda q: (q.price_change_pct_24h or D("0"), q.instrument_id.symbol),
        reverse=True,
    )
    return {
        q.instrument_id.symbol
        for q in ranked_board[:10]
        if (q.price_change_pct_24h or D("0")) >= 10
    }


def evaluate_st2_ohlcv_prequal(
    hourly: list[Candle],
    four_hour: list[Candle],
    btc: list[Candle],
    *,
    check_turnover: bool = True,
    return_24h_cap: Decimal = BASE_RETURN_24H_CAP,
    rs6_floor: Decimal = BASE_RS6_FLOOR,
    compression_cap: Decimal = BASE_COMPRESSION_CAP,
    allow_macro_uptrend_bw_cap: Decimal | None = None,
    quote_volume_24h: Decimal | None = None,
) -> tuple[tuple[Decimal, Decimal, Decimal] | None, str]:
    """Evaluate ST2 v2 OHLCV eligibility without derivatives.

    Returns ``((rs6, delta_rs6, return_6h), "ohlcv_eligible")`` on baseline compression pass,
    ``((rs6, delta_rs6, return_6h), "ohlcv_eligible_bw055_uptrend")`` when ``allow_macro_uptrend_bw_cap``
    is provided and the symbol qualifies as a liquid 4H stair-step macro uptrend,
    otherwise ``(None, reason)`` using the canonical ST2 observer reason codes.
    """
    if not hourly or not four_hour or [c.opened_at for c in hourly[-10:]] != [c.opened_at for c in btc[-10:]]:
        return None, "closed_history_missing_or_unaligned"
    ret24 = hourly[-1].close / hourly[-25].close - 1
    if not D("-0.02") <= ret24 <= return_24h_cap or hourly[-1].close / hourly[-169].close - 1 <= D("-0.15"):
        return None, "outside_return_band"

    def relative(back: int) -> Decimal:
        return (
            hourly[-1 - back].close / hourly[-7 - back].close
            - btc[-1 - back].close / btc[-7 - back].close
        ) * 100

    rs = [relative(back) for back in range(4)]
    if any(
        value < rs6_floor or hourly[-1 - back].close < ema([c.close for c in hourly[-60 - back :][:60]], 20)[-1]
        for back, value in enumerate(rs)
    ):
        return None, "rs6_or_ema20_not_persistent"
    return_6h = (hourly[-1].close / hourly[-7].close - 1) * 100
    if not return_6h.is_finite() or return_6h <= D("0"):
        return None, "non_positive_6h_momentum"
    c4_closes_full = [c.close for c in four_hour[-240:]]
    ema20_4h = ema(c4_closes_full[-60:], 20)[-1]
    if hourly[-1].close < ema20_4h:
        return None, "below_4h_ema20"
    upper, _, lower, bandwidth = bollinger_bands(c4_closes_full[-60:], 20)
    keltner_upper, _, keltner_lower = keltner_channels(four_hour[-60:], 20)
    base_compressed = bool(
        (bandwidth and bandwidth[-1] <= compression_cap)
        or (upper and keltner_upper and upper[-1] <= keltner_upper[-1] and lower[-1] >= keltner_lower[-1])
    )
    reason = "ohlcv_eligible"
    if not base_compressed:
        macro_uptrend_ok = False
        if (
            allow_macro_uptrend_bw_cap is not None
            and bandwidth
            and bandwidth[-1] <= allow_macro_uptrend_bw_cap
            and quote_volume_24h is not None
            and quote_volume_24h >= BW055_UPTREND_MIN_VOLUME
            and len(c4_closes_full) >= 200
        ):
            ema50_4h = ema(c4_closes_full[-120:], 50)[-1]
            ema200_4h = ema(c4_closes_full, 200)[-1]
            macro_uptrend_ok = bool(hourly[-1].close > ema20_4h > ema50_4h >= ema200_4h)
        if not macro_uptrend_ok:
            return None, "compression_missing"
        reason = "ohlcv_eligible_bw055_uptrend"
    if check_turnover:
        turnover = [c.quote_volume for c in hourly[-24:]]
        if not all(v.is_finite() and v >= 0 for v in turnover) or sum(turnover[:18]) <= 0:
            return None, "turnover_baseline_unavailable"
    return (rs[0], rs[0] - rs[3], return_6h), reason
