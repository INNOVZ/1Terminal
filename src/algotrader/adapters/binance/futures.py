from __future__ import annotations

import asyncio
import random
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from algotrader.adapters.binance.base import BinanceMarketDataBase, _decimal
from algotrader.domain.continuation_inputs import aligned_inputs
from algotrader.domain.errors import VenueError
from algotrader.domain.models import (
    Candle,
    DerivativesSnapshot,
    Instrument,
    InstrumentId,
    MarketKind,
    Quote,
    Venue,
)
from algotrader.domain.st2_entry import EntryBook

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _parse_ms_utc(raw: Any) -> datetime | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        ms = int(raw)
        if ms <= 0:
            return None
        return datetime.fromtimestamp(ms / 1000, UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


class BinanceUsdmAdapter(BinanceMarketDataBase):
    venue = Venue.BINANCE_USDM
    market_kind = MarketKind.FUTURES
    exchange_info_path = "/fapi/v1/exchangeInfo"
    ticker_24h_path = "/fapi/v1/ticker/24hr"
    book_ticker_path = "/fapi/v1/ticker/bookTicker"
    klines_path = "/fapi/v1/klines"

    async def candles(self, instrument: Instrument, interval: str, limit: int) -> Sequence[Candle]:
        candles = await super().candles(instrument, interval, limit)
        interval_ms = {"1h": 3_600_000, "4h": 14_400_000, "1w": 604_800_000}.get(interval)
        if interval_ms is not None:
            closed = [candle for candle in candles if candle.closed]
            if not closed:
                raise VenueError(f"Binance returned no closed {interval} candles for {instrument.id.symbol}")
            now_ms = int(datetime.now(UTC).timestamp() * 1000)
            latest_closed_ms = int(max(candle.closed_at for candle in closed).timestamp() * 1000)
            if now_ms - latest_closed_ms > interval_ms + 300_000:
                raise VenueError(f"Binance returned stale {interval} candles for {instrument.id.symbol}")
        return candles

    async def st2_entry_candles(self, symbol: str) -> Sequence[Candle]:
        payload = await self._client.request(
            "GET", self.klines_path, params={"symbol": symbol, "interval": "15m", "limit": 8},
            retry=False,
        )
        return self._parse_candle_rows(payload)

    async def st2_entry_book(self, symbol: str) -> EntryBook | None:
        payload = await self._client.request(
            "GET", self.book_ticker_path, params={"symbol": symbol}, retry=False,
        )
        if not isinstance(payload, dict) or payload.get("symbol") != symbol:
            return None
        observed_at = _parse_ms_utc(payload.get("time"))
        if observed_at is None:
            return None
        return EntryBook(_decimal(payload["bidPrice"]), _decimal(payload["askPrice"]), observed_at)

    async def _request_with_retry(
        self,
        method: str,
        path: str,
        params: dict[str, object] | None = None,
        retries: int = 2,
        base_delay: float = 0.200,
    ) -> Any:
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                return await self._client.request(method, path, params=params)
            except Exception as exc:
                last_exc = exc
                if attempt < retries:
                    delay = base_delay * (2 ** attempt) + random.uniform(0.01, 0.05)
                    await asyncio.sleep(delay)
        raise last_exc or VenueError(f"Request failed after {retries} retries: {path}")

    async def derivatives_snapshot(self, instrument: Instrument) -> DerivativesSnapshot:
        """Fetch public point-in-time derivatives features without API credentials.

        Uses async retries with exponential backoff + jitter for Stage 2 endpoints.
        Never defaults failed endpoints to synthetic zero fallbacks; marks degraded_telemetry instead.
        """
        symbol = instrument.id.symbol
        has_degraded_telemetry = False

        async def fetch_endpoint(path: str, params: dict[str, object]) -> Any:
            nonlocal has_degraded_telemetry
            try:
                return await self._request_with_retry("GET", path, params=params, retries=2)
            except Exception:
                has_degraded_telemetry = True
                return None

        # One hourly OI series supplies timestamp-checked 1h, 4h, 24h and 7d changes.
        results = await asyncio.gather(
            fetch_endpoint("/fapi/v1/premiumIndex", {"symbol": symbol}),
            fetch_endpoint("/fapi/v1/openInterest", {"symbol": symbol}),
            fetch_endpoint(
                "/futures/data/openInterestHist",
                {"symbol": symbol, "period": "1h", "limit": 200},
            ),
            fetch_endpoint(
                "/futures/data/takerlongshortRatio",
                {"symbol": symbol, "period": "1h", "limit": 26},
            ),
            fetch_endpoint("/fapi/v1/depth", {"symbol": symbol, "limit": 20}),
            return_exceptions=True,
        )
        premium = results[0] if isinstance(results[0], dict) else {}
        open_interest = results[1] if isinstance(results[1], dict) else {}
        oi_history = results[2] if isinstance(results[2], list) else []
        taker = results[3] if isinstance(results[3], list) else []
        depth = results[4] if isinstance(results[4], dict) else {}

        if not premium and not open_interest:
            raise VenueError("Binance returned invalid derivatives snapshot objects")

        funding_rate: Decimal | None = None
        try:
            candidate_funding = Decimal(str(premium["lastFundingRate"]))
            if candidate_funding.is_finite():
                funding_rate = candidate_funding
        except (InvalidOperation, KeyError, TypeError, ValueError):
            pass
        if funding_rate is None:
            has_degraded_telemetry = True

        received_at = datetime.now(UTC)
        now_ms = int(received_at.timestamp() * 1000)
        def component_time(payload: dict[str, Any], key: str) -> datetime | None:
            try:
                stamp = int(payload[key])
                if not -5_000 <= now_ms - stamp <= 300_000:
                    return None
                return _EPOCH + timedelta(milliseconds=stamp)
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                return None

        component_times = {
            "premium": component_time(premium, "time"),
            "open_interest": component_time(open_interest, "time"),
            "depth": component_time(depth, "T"),
        }
        depth_event_time = component_time(depth, "E")
        component_times["depth_event"] = depth_event_time
        oi_at = component_times["open_interest"]
        provider_clock_fresh = oi_at is not None
        if any(at is None for at in component_times.values()):
            has_degraded_telemetry = True
        reference_at = int(oi_at.timestamp() * 1000) if oi_at is not None else now_ms
        if not provider_clock_fresh:
            has_degraded_telemetry = True

        def positive_number(value: Any) -> Decimal:
            nonlocal has_degraded_telemetry
            try:
                number = Decimal(str(value))
                if number.is_finite() and number > 0:
                    return number
            except (InvalidOperation, ValueError, TypeError):
                pass
            has_degraded_telemetry = True
            return Decimal("0")

        mark = positive_number(premium.get("markPrice"))
        index = positive_number(premium.get("indexPrice"))
        oi_quantity = positive_number(open_interest.get("openInterest"))
        basis = (mark - index) / index if index > 0 else Decimal("0")

        oi_samples: dict[int, Decimal] = {}
        for row in oi_history:
            if not isinstance(row, dict):
                continue
            try:
                timestamp = int(row["timestamp"])
                quantity = Decimal(str(row["sumOpenInterest"]))
            except (InvalidOperation, KeyError, TypeError, ValueError):
                continue
            if timestamp > 0 and quantity.is_finite() and quantity > 0:
                oi_samples[timestamp] = quantity

        oi_change_1h: Decimal | None = None
        oi_change_4h: Decimal | None = None
        oi_change_24h: Decimal | None = None
        oi_change_7d: Decimal | None = None
        if oi_samples:
            latest_at = max(oi_samples)
            if provider_clock_fresh and -300_000 <= reference_at - latest_at <= 3_900_000:
                latest_quantity = oi_samples[latest_at]

                def change_over(hours: int) -> Decimal | None:
                    target_at = latest_at - hours * 3_600_000
                    baseline_at = min(oi_samples, key=lambda at: abs(at - target_at))
                    if abs(baseline_at - target_at) > 300_000:
                        return None
                    baseline = oi_samples[baseline_at]
                    return (latest_quantity - baseline) / baseline

                oi_change_1h = change_over(1)
                oi_change_4h = change_over(4)
                oi_change_24h = change_over(24)
                oi_change_7d = change_over(168)
            else:
                has_degraded_telemetry = True
        else:
            has_degraded_telemetry = True

        hour_ms = 3_600_000
        latest_closed_start = (reference_at // hour_ms) * hour_ms - hour_ms
        taker_samples: dict[int, tuple[Decimal, Decimal]] = {}
        for row in taker:
            if not isinstance(row, dict):
                continue
            try:
                timestamp = int(row["timestamp"])
                buy_volume = Decimal(str(row["buyVol"]))
                sell_volume = Decimal(str(row["sellVol"]))
            except (InvalidOperation, KeyError, TypeError, ValueError):
                continue
            if buy_volume.is_finite() and sell_volume.is_finite() and buy_volume >= 0 and sell_volume >= 0:
                taker_samples[timestamp] = (buy_volume, sell_volume)

        # Within the 5-minute top-of-hour batch aggregation window (matching the 300_000ms
        # OI rollover grace on line 146), Binance publishes hourly takerlongshortRatio rows
        # asynchronously across symbols. Anchor to the prior closed hour if the new hour's
        # batch row has not landed yet.
        effective_closed_start = latest_closed_start
        if (
            (reference_at % hour_ms) <= 1_200_000
            and latest_closed_start not in taker_samples
            and (latest_closed_start - hour_ms) in taker_samples
        ):
            effective_closed_start = latest_closed_start - hour_ms

        def taker_ratio_over(hours: int) -> Decimal | None:
            if not provider_clock_fresh:
                return None
            samples = [
                taker_samples.get(effective_closed_start - offset * hour_ms)
                for offset in range(hours)
            ]
            if any(sample is None for sample in samples):
                return None
            total_buy = sum((sample[0] for sample in samples if sample is not None), Decimal("0"))
            total_sell = sum((sample[1] for sample in samples if sample is not None), Decimal("0"))
            return total_buy / total_sell if total_sell > 0 else None

        taker_ratio_1h = taker_ratio_over(1)
        taker_ratio_4h = taker_ratio_over(4)
        taker_ratio_24h = taker_ratio_over(24)
        if taker_ratio_1h is None:
            has_degraded_telemetry = True

        def depth_notional(side: object) -> Decimal:
            nonlocal has_degraded_telemetry
            if not isinstance(side, list) or not side:
                has_degraded_telemetry = True
                return Decimal("0")
            total = Decimal("0")
            for level in side:
                if not isinstance(level, list) or len(level) < 2:
                    has_degraded_telemetry = True
                    return Decimal("0")
                total += positive_number(level[0]) * positive_number(level[1])
            return total

        bid_depth = depth_notional(depth.get("bids"))
        ask_depth = depth_notional(depth.get("asks"))
        if not has_degraded_telemetry:
            bids, asks = depth["bids"], depth["asks"]
            bid_prices = [Decimal(str(level[0])) for level in bids]
            ask_prices = [Decimal(str(level[0])) for level in asks]
            if (bid_prices != sorted(bid_prices, reverse=True)
                    or ask_prices != sorted(ask_prices)
                    or len(set(bid_prices)) != len(bid_prices)
                    or len(set(ask_prices)) != len(ask_prices)
                    or bid_prices[0] >= ask_prices[0]):
                has_degraded_telemetry = True

        observed = datetime.now(UTC)
        continuation = aligned_inputs(oi_samples, taker_samples, premium, reference_at, observed)

        return DerivativesSnapshot(
            funding_rate=funding_rate,
            basis_rate=basis,
            open_interest=oi_quantity,
            open_interest_change_1h=oi_change_1h,
            taker_buy_sell_ratio=taker_ratio_1h,
            bid_depth_notional=bid_depth,
            ask_depth_notional=ask_depth,
            open_interest_change_4h=oi_change_4h,
            open_interest_change_24h=oi_change_24h,
            open_interest_change_7d=oi_change_7d,
            taker_buy_sell_ratio_4h=taker_ratio_4h,
            taker_buy_sell_ratio_24h=taker_ratio_24h,
            degraded_telemetry=has_degraded_telemetry,
            continuation_inputs=continuation,
            observed_at=observed,
            component_observed_at=component_times,
        )

    async def smart_money_positioning(
        self, instrument: Instrument
    ) -> dict[str, float | str | None] | None:
        """Fetch optional public Top-Trader vs Global Retail L/S ratios (100% fail-open).

        Preserves sample timestamps, requires top/global latest timestamps to agree within 1h,
        and only populates `*_prev_6h_ratio` from a genuine 5h-7h prior sample.
        """
        symbol = instrument.id.symbol

        async def _fetch(path: str) -> Any:
            try:
                return await asyncio.wait_for(
                    self._request_with_retry(
                        "GET",
                        path,
                        params={"symbol": symbol, "period": "1h", "limit": 7},
                        retries=1,
                    ),
                    timeout=3.5,
                )
            except Exception:
                return None

        top_raw, glob_raw = await asyncio.gather(
            _fetch("/futures/data/topLongShortPositionRatio"),
            _fetch("/futures/data/globalLongShortAccountRatio"),
        )
        if not isinstance(top_raw, list) or not isinstance(glob_raw, list) or not top_raw or not glob_raw:
            return None

        def _extract_series(rows: list[Any]) -> list[tuple[int, float]]:
            by_ts: dict[int, float] = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                raw_ratio = row.get("longShortRatio")
                raw_ts = row.get("timestamp")
                if raw_ratio is None or raw_ts is None:
                    continue
                try:
                    ratio = _decimal(raw_ratio)
                    ts_ms = int(raw_ts)
                except (InvalidOperation, ValueError, TypeError):
                    continue
                if not ratio.is_finite() or ratio <= Decimal("0") or ts_ms <= 0:
                    continue
                by_ts[ts_ms] = float(ratio)
            return sorted(by_ts.items(), key=lambda item: item[0])

        def _pick_6h_prior(series: list[tuple[int, float]], latest_ts_ms: int) -> tuple[int, float] | None:
            min_ms = 5 * 3_600_000
            max_ms = 7 * 3_600_000
            target_ms = 6 * 3_600_000
            candidates = [
                (ts_ms, val)
                for ts_ms, val in series
                if min_ms <= (latest_ts_ms - ts_ms) <= max_ms
            ]
            if not candidates:
                return None
            return min(candidates, key=lambda item: abs((latest_ts_ms - item[0]) - target_ms))

        top_series = _extract_series(top_raw)
        glob_series = _extract_series(glob_raw)
        if not top_series or not glob_series:
            return None
        top_latest_ts, top_latest_val = top_series[-1]
        glob_latest_ts, glob_latest_val = glob_series[-1]
        if abs(top_latest_ts - glob_latest_ts) > 3_600_000:
            return None

        newest_ts_ms = max(top_latest_ts, glob_latest_ts)
        oldest_ts_ms = min(top_latest_ts, glob_latest_ts)
        top_prev = _pick_6h_prior(top_series, top_latest_ts)
        glob_prev = _pick_6h_prior(glob_series, glob_latest_ts)
        return {
            "top_trader_ls_ratio": top_latest_val,
            "global_ls_ratio": glob_latest_val,
            "top_trader_prev_6h_ratio": top_prev[1] if top_prev is not None else None,
            "global_prev_6h_ratio": glob_prev[1] if glob_prev is not None else None,
            "observed_at": datetime.fromtimestamp(newest_ts_ms / 1000.0, tz=UTC).isoformat(),
            "oldest_observed_at": datetime.fromtimestamp(oldest_ts_ms / 1000.0, tz=UTC).isoformat(),
            "prev_6h_observed_at": (
                datetime.fromtimestamp(top_prev[0] / 1000.0, tz=UTC).isoformat()
                if top_prev is not None
                else None
            ),
        }

    async def quotes(self, instruments: Sequence[Instrument]) -> Sequence[Quote]:
        """Stage 0 Bulk Quote & Premium/Funding Ingestion (Weight: 40 + 5 + 10 = 55)."""
        wanted = {instrument.id.symbol for instrument in instruments}
        results = await asyncio.gather(
            self._client.request("GET", self.ticker_24h_path),
            self._client.request("GET", self.book_ticker_path),
            self._client.request("GET", "/fapi/v1/premiumIndex"),
            return_exceptions=True,
        )
        return self._parse_quotes(
            wanted,
            results[0] if isinstance(results[0], list) else [],
            results[1] if isinstance(results[1], list) else [],
            results[2] if isinstance(results[2], list) else [],
        )

    async def symbol_quote(self, instrument: Instrument) -> Quote | None:
        """Fetch the same quote components without the full-universe request weights."""
        symbol = instrument.id.symbol
        params = {"symbol": symbol}
        results = await asyncio.gather(
            self._client.request("GET", self.ticker_24h_path, params=params),
            self._client.request("GET", self.book_ticker_path, params=params),
            self._client.request("GET", "/fapi/v1/premiumIndex", params=params),
            return_exceptions=True,
        )
        ticker, book, premium = results
        quotes = self._parse_quotes(
            {symbol},
            [ticker] if isinstance(ticker, dict) else [],
            [book] if isinstance(book, dict) else [],
            [premium] if isinstance(premium, dict) else [],
        )
        return next(iter(quotes), None)

    def _parse_quotes(
        self,
        wanted: set[str],
        tickers_list: Sequence[dict[str, Any]],
        books_list: Sequence[dict[str, Any]],
        premiums_list: Sequence[dict[str, Any]],
    ) -> list[Quote]:
        tickers_by_symbol = {
            str(item["symbol"]): item
            for item in tickers_list
            if item.get("symbol") in wanted
        }
        premiums_by_symbol = {
            str(item["symbol"]): item
            for item in premiums_list
            if item.get("symbol") in wanted
        }

        received_at = datetime.now(UTC)
        quotes: list[Quote] = []
        for item in books_list:
            symbol = str(item.get("symbol", ""))
            if symbol not in wanted:
                continue
            bid = _decimal(item.get("bidPrice"))
            ask = _decimal(item.get("askPrice"))
            if not (bid.is_finite() and ask.is_finite() and bid > 0 and ask > 0 and bid <= ask):
                continue
            t = tickers_by_symbol.get(symbol)
            p = premiums_by_symbol.get(symbol)
            high_24h = _decimal(t.get("highPrice")) if t else None
            low_24h = _decimal(t.get("lowPrice")) if t else None
            price_change_pct_24h = _decimal(t.get("priceChangePercent")) if t else None
            quote_volume_24h = _decimal(t.get("quoteVolume")) if t else Decimal("0")
            if not quote_volume_24h.is_finite() or quote_volume_24h < 0:
                continue

            book_time = _parse_ms_utc(item.get("time"))
            ticker_time = _parse_ms_utc(t.get("closeTime")) if t else None
            # Require BOTH live exchange component timestamps (bookTicker.time and 24hr.closeTime).
            # Missing either component leaves exchange_observed_at=None so live freshness fails closed.
            exchange_observed_at = (
                min(book_time, ticker_time)
                if book_time is not None and ticker_time is not None
                else None
            )

            funding_rate: Decimal | None = None
            basis_pct: Decimal | None = None
            if p:
                if "lastFundingRate" in p and p["lastFundingRate"] is not None:
                    funding_rate = _decimal(p.get("lastFundingRate"))
                mark_p = _decimal(p.get("markPrice"))
                index_p = _decimal(p.get("indexPrice"))
                if index_p > 0 and mark_p > 0:
                    basis_pct = (mark_p - index_p) / index_p

            quotes.append(
                Quote(
                    instrument_id=InstrumentId(self.venue, symbol),
                    bid=bid,
                    ask=ask,
                    last=(bid + ask) / Decimal("2"),
                    quote_volume_24h=quote_volume_24h,
                    observed_at=exchange_observed_at if exchange_observed_at is not None else received_at,
                    high_24h=high_24h,
                    low_24h=low_24h,
                    price_change_pct_24h=price_change_pct_24h,
                    funding_rate=funding_rate,
                    basis_pct=basis_pct,
                    exchange_observed_at=exchange_observed_at,
                    received_at=received_at,
                    book_observed_at=book_time,
                    ticker_observed_at=ticker_time,
                )
            )
        return quotes
