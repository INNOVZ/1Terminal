"""One bounded public quote refresh for the already-selected deep pool."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime

from algotrader.domain.models import Instrument, Quote
from algotrader.domain.ports import MarketDataPort


async def refresh_deep_quotes(
    market: MarketDataPort,
    instruments: Sequence[Instrument],
    quotes: dict[str, Quote],
    reference: datetime,
) -> tuple[dict[str, Quote], bool]:
    wanted = {i.id.symbol: i for i in instruments}
    if not wanted or all(
        s in quotes
        and quotes[s].is_valid_book
        and quotes[s].is_fresh_at(reference, max_age_seconds=60, max_future_seconds=5)
        for s in wanted
    ):
        return quotes, False
    updated = dict(quotes)
    try:
        fresh = await asyncio.wait_for(market.quotes(tuple(wanted.values())), timeout=6)
        for quote in fresh:
            if (
                quote.instrument_id.symbol in wanted
                and quote.is_valid_book
                and quote.is_fresh_at(reference, max_age_seconds=60, max_future_seconds=5)
            ):
                updated[quote.instrument_id.symbol] = quote
    except Exception:
        # Retain original timestamps: the publication boundary must still withhold stale data.
        pass
    return updated, True
