"""Record one expired Watchlist bracket replay from saved Binance USD-M candles.

Use --state-db with a local SQLite ledger or an SQLite backup. The JSON input
must contain symbol, interval ("15m"), and klines (raw Binance USD-M kline rows).
This command acquires no market data and changes only the episode's replay metadata.
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from algotrader.application.auto_watchlist_service import AutoWatchlistService
from algotrader.domain.models import Candle

MAX_INPUT_BYTES = 256 * 1024
MAX_BARS = 208
KLINE_DURATION_MS = 15 * 60 * 1000
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def load_candles(path: Path) -> tuple[str, list[Candle]]:
    with path.open("rb") as source:
        payload = source.read(MAX_INPUT_BYTES + 1)
    if len(payload) > MAX_INPUT_BYTES:
        raise ValueError("candle input exceeds 256 KiB")
    data = json.loads(payload)
    if not isinstance(data, dict) or data.get("interval") != "15m":
        raise ValueError("expected an archive with interval 15m")
    symbol, rows = data.get("symbol"), data.get("klines")
    if not isinstance(symbol, str) or not symbol or not isinstance(rows, list) or not 1 <= len(rows) <= MAX_BARS:
        raise ValueError("expected one symbol and 1–208 kline rows")
    candles = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 12 or type(row[0]) is not int or type(row[6]) is not int:
            raise ValueError("expected standard Binance USD-M kline rows")
        opened, closed = row[0], row[6]
        if opened % KLINE_DURATION_MS or closed != opened + KLINE_DURATION_MS - 1:
            raise ValueError("invalid Binance 15m kline timestamps")
        values = [Decimal(str(value)) for value in row[1:6]]
        if any(not value.is_finite() or not -100 <= value.adjusted() <= 100 for value in values):
            raise ValueError("invalid kline numeric field")
        op, high, low, close, volume = values
        if not 0 < low <= min(op, close) <= max(op, close) <= high or volume < 0:
            raise ValueError("invalid kline OHLCV")
        candles.append(Candle(
            opened_at=EPOCH + timedelta(milliseconds=opened),
            closed_at=EPOCH + timedelta(milliseconds=closed),
            open=op, high=high, low=low, close=close, volume=volume,
        ))
    if len({candle.opened_at for candle in candles}) != len(candles):
        raise ValueError("duplicate candle timestamps")
    return symbol, candles


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-db", type=Path, required=True)
    parser.add_argument("--episode-id", required=True)
    parser.add_argument("--candles", type=Path, required=True)
    args = parser.parse_args()
    if not args.state_db.is_file():
        parser.error("--state-db must refer to an existing SQLite ledger")
    try:
        symbol, candles = load_candles(args.candles)
        recorded = AutoWatchlistService(args.state_db).record_invalidation_followthrough(
            args.episode_id, symbol, candles,
        )
    except (OSError, ValueError, ArithmeticError) as error:
        parser.error(str(error))
    print(json.dumps({"episode_id": args.episode_id, "symbol": symbol, "recorded": recorded}))


if __name__ == "__main__":
    main()
