from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from algotrader.adapters.binance.client import BinanceHttpClient
from algotrader.domain.models import (
    AssetClass,
    Candle,
    Instrument,
    InstrumentId,
    MarketKind,
    Quote,
    Venue,
)


def _decimal(value: object, default: str = "0") -> Decimal:
    return Decimal(str(value if value is not None else default))


def _filter(filters: Sequence[Mapping[str, Any]], name: str) -> Mapping[str, Any]:
    return next((item for item in filters if item.get("filterType") == name), {})


def classify_binance_instrument(
    market_kind: MarketKind, item: Mapping[str, Any]
) -> tuple[AssetClass, bool]:
    """Classify Binance spot/USD-M instruments and gate futures strictly to COIN perpetuals.

    Binance USD-M `exchangeInfo` lists TradFi equity/commodity/FX perpetuals (`TRADIFI_PERPETUAL`)
    as well as crypto-index perpetuals (`underlyingType == "INDEX"`, e.g. `BTCDOMUSDT`, `ALLUSDT`).
    Non-COIN underlyings and non-PERPETUAL contracts are marked non-trading so they cannot consume
    Stage-0 liquidity slots, pollute Top-10 boards, or enter ST2 cross-sectional rankings.
    When `underlyingType` / `underlyingSubType` are omitted (e.g. minimal fixtures or Spot),
    classification stays backward-compatible (`AssetClass.CRYPTO`).
    """
    is_status_trading = item.get("status") == "TRADING"
    if market_kind is MarketKind.SPOT:
        return AssetClass.CRYPTO, is_status_trading

    contract_type = str(item.get("contractType") or "").upper()
    underlying_type = str(item.get("underlyingType") or "").upper()
    raw_subtypes = item.get("underlyingSubType")
    underlying_subtypes = {
        str(tag).upper()
        for tag in (raw_subtypes if isinstance(raw_subtypes, (list, tuple, set)) else ())
        if isinstance(tag, str)
    }
    is_index = underlying_type == "INDEX" or "INDEX" in underlying_subtypes
    is_equity = "EQUITY" in underlying_type
    is_non_coin_underlying = (
        (bool(underlying_type) and underlying_type != "COIN")
        or "TRADFI" in underlying_subtypes
        or is_index
    )
    if is_index:
        asset_class = AssetClass.INDEX
    elif is_equity:
        asset_class = AssetClass.EQUITY
    elif is_non_coin_underlying:
        asset_class = AssetClass.FUTURE
    else:
        asset_class = AssetClass.CRYPTO

    trading = is_status_trading and contract_type == "PERPETUAL" and not is_non_coin_underlying
    return asset_class, trading


class BinanceMarketDataBase:
    venue: Venue
    market_kind: MarketKind
    exchange_info_path: str
    ticker_24h_path: str
    book_ticker_path: str
    klines_path: str

    def __init__(self, client: BinanceHttpClient) -> None:
        self._client = client

    async def instruments(self) -> Sequence[Instrument]:
        payload = await self._client.request("GET", self.exchange_info_path)
        return [self._parse_instrument(item) for item in payload["symbols"]]

    def _parse_instrument(self, item: Mapping[str, Any]) -> Instrument:
        filters = item.get("filters", [])
        price_filter = _filter(filters, "PRICE_FILTER")
        lot_filter = _filter(filters, "LOT_SIZE")
        notional_filter = _filter(filters, "NOTIONAL") or _filter(filters, "MIN_NOTIONAL")
        asset_class, trading = classify_binance_instrument(self.market_kind, item)
        return Instrument(
            id=InstrumentId(self.venue, str(item["symbol"])),
            base_asset=str(item["baseAsset"]),
            quote_asset=str(item["quoteAsset"]),
            asset_class=asset_class,
            market_kind=self.market_kind,
            trading=trading,
            price_tick=_decimal(price_filter.get("tickSize", "0.00000001")),
            quantity_step=_decimal(lot_filter.get("stepSize", "0.00000001")),
            min_quantity=_decimal(lot_filter.get("minQty", "0")),
            min_notional=_decimal(
                notional_filter.get("minNotional", notional_filter.get("notional", "0"))
            ),
            max_leverage=1 if self.market_kind is MarketKind.SPOT else 125,
        )

    async def quotes(self, instruments: Sequence[Instrument]) -> Sequence[Quote]:
        wanted = {instrument.id.symbol for instrument in instruments}
        tickers, books = await self._fetch_quote_payloads()
        tickers_by_symbol = {
            str(item["symbol"]): item
            for item in tickers
            if item.get("symbol") in wanted
        }
        quotes: list[Quote] = []
        for item in books:
            symbol = str(item.get("symbol", ""))
            if symbol not in wanted:
                continue
            bid = _decimal(item.get("bidPrice"))
            ask = _decimal(item.get("askPrice"))
            if bid <= 0 or ask <= 0:
                continue
            t = tickers_by_symbol.get(symbol)
            high_24h = _decimal(t.get("highPrice")) if t else None
            low_24h = _decimal(t.get("lowPrice")) if t else None
            price_change_pct_24h = _decimal(t.get("priceChangePercent")) if t else None
            quote_volume_24h = _decimal(t.get("quoteVolume")) if t else Decimal("0")
            quotes.append(
                Quote(
                    instrument_id=InstrumentId(self.venue, symbol),
                    bid=bid,
                    ask=ask,
                    last=(bid + ask) / Decimal("2"),
                    quote_volume_24h=quote_volume_24h,
                    high_24h=high_24h,
                    low_24h=low_24h,
                    price_change_pct_24h=price_change_pct_24h,
                )
            )
        return quotes

    async def _fetch_quote_payloads(
        self,
    ) -> tuple[Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]]]:
        import asyncio

        tickers, books = await asyncio.gather(
            self._client.request("GET", self.ticker_24h_path),
            self._client.request("GET", self.book_ticker_path),
        )
        return tickers, books

    async def candles(self, instrument: Instrument, interval: str, limit: int) -> Sequence[Candle]:
        payload = await self._client.request(
            "GET",
            self.klines_path,
            params={"symbol": instrument.id.symbol, "interval": interval, "limit": limit},
        )
        return self._parse_candle_rows(payload)

    async def historical_candles(
        self, instrument: Instrument, interval: str, limit: int
    ) -> Sequence[Candle]:
        """Page backward through public klines for research without account credentials."""
        if limit <= 0:
            return []
        rows: list[Sequence[Any]] = []
        remaining = limit
        end_time: int | None = None
        while remaining > 0:
            page_size = min(1000, remaining)
            params: dict[str, object] = {
                "symbol": instrument.id.symbol,
                "interval": interval,
                "limit": page_size,
            }
            if end_time is not None:
                params["endTime"] = end_time
            payload = await self._client.request("GET", self.klines_path, params=params)
            if not payload:
                break
            page = list(payload)
            rows = page + rows
            remaining -= len(page)
            if len(page) < page_size:
                break
            end_time = int(page[0][0]) - 1
            await asyncio.sleep(0.15)
        return self._parse_candle_rows(rows[-limit:])

    async def minute_candles_between(self, instrument: Instrument, start: datetime, end: datetime) -> Sequence[Candle]:
        """Bounded historical public minutes, including archived/delisted symbol identities."""
        if start.utcoffset() is None or end.utcoffset() is None or not timedelta(0) < end - start <= timedelta(hours=48):
            raise ValueError("minute history requires aware timestamps and a window up to 48h")
        first, finish = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
        if first % 60000 or finish % 60000:
            raise ValueError("minute history bounds must be minute-aligned")
        cursor = first
        rows: list[Sequence[Any]] = []
        while cursor < finish:
            limit = min(1000, (finish - cursor) // 60000)
            page = await self._client.request("GET", self.klines_path, params={"symbol": instrument.id.symbol,
                "interval": "1m", "startTime": cursor, "endTime": finish - 1, "limit": limit})
            if not page:
                break
            if len(page) > limit or any(not cursor <= int(row[0]) < finish for row in page):
                raise ValueError("provider returned minutes outside the requested page")
            last_open = int(page[-1][0])
            rows.extend(page)
            cursor = last_open + 60000
            if len(page) < limit:
                break
            await asyncio.sleep(0.2)
        return self._parse_candle_rows(rows)

    @staticmethod
    def _parse_candle_rows(payload: Sequence[Sequence[Any]]) -> list[Candle]:
        now_ms = datetime.now(UTC).timestamp() * 1000
        return [
            Candle(
                opened_at=datetime.fromtimestamp(int(row[0]) / 1000, UTC),
                closed_at=datetime.fromtimestamp(int(row[6]) / 1000, UTC),
                open=_decimal(row[1]),
                high=_decimal(row[2]),
                low=_decimal(row[3]),
                close=_decimal(row[4]),
                volume=_decimal(row[5]),
                quote_volume=_decimal(row[7]),
                closed=int(row[6]) < now_ms,
                taker_buy_volume=_decimal(row[9]) if len(row) > 9 else Decimal("0"),
                taker_buy_quote_volume=_decimal(row[10]) if len(row) > 10 else Decimal("0"),
            )
            for row in payload
        ]
