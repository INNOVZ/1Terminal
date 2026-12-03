"""Ephemeral analysis of a single contract using the Atlas instrument evaluator."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic
from typing import Any, Protocol

import structlog

from algotrader.adapters.external.models import MacroSentimentContext
from algotrader.application.crypto_screener import CryptoOpportunityScreener
from algotrader.application.scan_recording import MacroContextSource
from algotrader.config import Settings
from algotrader.domain.crypto_screener_models import CryptoOpportunity
from algotrader.domain.discovery_features import DiscoveryFeatureUnavailable
from algotrader.domain.early_recovery import DEFAULT_EARLY_RECOVERY_POLICY
from algotrader.domain.execution_brackets import valid_execution_prices
from algotrader.domain.indicators import ema, hybrid_volume_profile, rsi, volume_profile
from algotrader.domain.models import AssetClass, Candle, Instrument, MarketKind, Quote
from algotrader.domain.ports import DerivativesDataPort, MarketDataPort
from algotrader.domain.scan_observations import ScanDecisionJournal
from algotrader.domain.screener_policy import screening_policy_version_for

log = structlog.get_logger(__name__)
FEATURE_CONTRACT = "discovery_v2"
_MARKET_SOURCE_TIMEOUT_SECONDS = 8.0
_MACRO_SOURCE_TIMEOUT_SECONDS = 3.0


class InsightMarket(MarketDataPort, DerivativesDataPort, Protocol):
    async def symbol_quote(self, instrument: Instrument) -> Quote | None: ...


class InsightsBusy(Exception):
    """Analysis has yielded to Radar or reached its request budget."""


class UnknownInsightSymbol(Exception):
    """The symbol is outside the supported futures market."""


class SymbolInsights:
    """Process-local budget and short-lived response cache, independent of Radar state."""

    def __init__(self) -> None:
        self._running = False
        self._next_request_at = 0.0
        self._cache: OrderedDict[tuple[str, str], tuple[float, dict[str, Any]]] = OrderedDict()

    async def get(
        self,
        *,
        symbol: str,
        policy: str,
        radar_busy: Callable[[], bool],
        analyze: Callable[[], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        key = (symbol, policy)
        now = monotonic()
        cached = self._cache.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]
        if self._running or now < self._next_request_at or radar_busy():
            raise InsightsBusy
        # The admission check and reservation are synchronous on the event loop.
        self._running = True
        self._next_request_at = now + 30
        task = asyncio.ensure_future(analyze())
        try:
            async with asyncio.timeout(12):
                while not task.done():
                    if radar_busy():
                        raise InsightsBusy
                    await asyncio.wait((task,), timeout=0.25)
                if radar_busy():
                    raise InsightsBusy
                result = task.result()
                self._cache[key] = (monotonic() + 60, result)
                self._cache.move_to_end(key)
                if len(self._cache) > 32:
                    self._cache.popitem(last=False)
                return result
        finally:
            self._running = False
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            elif not task.cancelled():
                # Retrieve an exception if the scan took priority as the task completed.
                task.exception()


async def _optional[T](
    call: Awaitable[T], source: str, *, timeout_seconds: float | None = None,
) -> T | None:
    try:
        async with asyncio.timeout(
            _MARKET_SOURCE_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
        ):
            return await call
    except Exception as exc:
        log.info("symbol_insight_source_unavailable", source=source, error_type=type(exc).__name__)
        return None


def _closed_history(
    candles: Sequence[Candle] | None, now: datetime, hours: int,
) -> list[Candle]:
    closed = sorted(
        (bar for bar in candles or () if bar.closed and bar.closed_at <= now),
        key=lambda bar: bar.closed_at,
    )
    if not closed or now - closed[-1].closed_at > timedelta(hours=hours, minutes=5):
        return []
    for index, bar in enumerate(closed):
        if not all(value.is_finite() and value > 0 for value in (bar.open, bar.high, bar.low, bar.close)):
            return []
        if not (bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high):
            return []
        if not all(value.is_finite() and value >= 0 for value in (bar.volume, bar.quote_volume)):
            return []
        if index and bar.closed_at - closed[index - 1].closed_at != timedelta(hours=hours):
            return []
    return closed


def _gate_report(
    events: Sequence[dict[str, Any]], *, enriched: bool,
) -> dict[str, Any]:
    """Project actual journal evidence. Missing or bypassed checks stay unevaluated."""
    result: dict[str, Any] = {}
    for direction, prefix, codes in (
        ("long", "accumulation", ("L1", "L2", "L3", "L4", "L5", "L6")),
        ("short", "distribution", ("S1", "S2", "S3", "S4", "S5")),
    ):
        relevant = [
            event for event in events
            if event["stage"] in {f"{prefix}_gates", f"{prefix}_rejection"}
        ]
        evidence = next((
            event for event in reversed(relevant)
            if event["stage"] == f"{prefix}_gates" or "S1" in event
        ), {})
        verdicts = evidence.get("gates", evidence)
        result[direction] = {
            "archetype": evidence.get("archetype") or next((
                event["archetype"] for event in reversed(relevant) if event.get("archetype")
            ), None),
            "reasons": list(dict.fromkeys(
                event["reason"] for event in relevant if event["stage"] == f"{prefix}_rejection"
            )),
            "gates": {
                code: ("passed" if verdicts[code] else "failed")
                if isinstance(verdicts.get(code), bool) and (enriched or code not in {"L6", "S5"})
                else "unknown"
                for code in codes
            },
        }
    return result


def _setup_view(opportunity: CryptoOpportunity) -> dict[str, Any]:
    levels = None
    if valid_execution_prices(
        opportunity.direction, opportunity.suggested_entry,
        opportunity.suggested_stop, opportunity.suggested_targets,
    ):
        levels = {
            "entry": str(opportunity.suggested_entry),
            "trigger": str(opportunity.breakout_trigger) if opportunity.breakout_trigger else None,
            "invalidation": str(opportunity.suggested_stop),
            "targets": [str(target) for target in opportunity.suggested_targets],
        }
    return {
        "direction": opportunity.direction.value,
        "archetype": opportunity.setup_label.value,
        "regime": opportunity.regime.value,
        "score": str(opportunity.score),
        "checklist": [
            {"title": title, "passed": passed, "detail": detail}
            for title, passed, detail in opportunity.checklist
        ],
        "levels": levels,
    }


async def analyze_symbol(
    *,
    symbol: str,
    market: InsightMarket,
    macro_provider: MacroContextSource,
    settings: Settings,
    instruments: Sequence[Instrument],
) -> dict[str, Any]:
    by_symbol = {item.id.symbol: item for item in instruments}
    if symbol not in by_symbol or "BTCUSDT" not in by_symbol:
        listed = await market.instruments()
        by_symbol = {item.id.symbol: item for item in listed}
    instrument = by_symbol.get(symbol)
    if (
        instrument is None or not instrument.trading or instrument.id.venue is not market.venue
        or instrument.market_kind is not MarketKind.FUTURES or instrument.asset_class is not AssetClass.CRYPTO
        or instrument.quote_asset not in {"USDT", "USDC"} or instrument.base_asset in settings.excluded_base_assets
    ):
        raise UnknownInsightSymbol
    benchmark = by_symbol.get("BTCUSDT")

    async def benchmark_history() -> Sequence[Candle] | None:
        if benchmark is None or benchmark.id == instrument.id:
            return None
        return await _optional(market.candles(benchmark, "1h", 240), "btc_1h")

    async with asyncio.TaskGroup() as inputs:
        quote_task = inputs.create_task(_optional(market.symbol_quote(instrument), "quote"))
        hourly = inputs.create_task(_optional(market.candles(instrument, "1h", 360), "1h"))
        four_hour = inputs.create_task(_optional(market.candles(instrument, "4h", 480), "4h"))
        weekly = inputs.create_task(_optional(market.candles(instrument, "1w", 40), "1w"))
        btc = inputs.create_task(benchmark_history())
        derivatives_task = inputs.create_task(_optional(market.derivatives_snapshot(instrument), "derivatives"))
        macro_task = inputs.create_task(_optional(
            macro_provider.get_context(), "macro", timeout_seconds=_MACRO_SOURCE_TIMEOUT_SECONDS,
        ))

    now = datetime.now(UTC)
    quote = quote_task.result()
    derivatives = derivatives_task.result()
    macro = macro_task.result()
    bars_1h = _closed_history(hourly.result(), now, 1)
    bars_4h = _closed_history(four_hour.result(), now, 4)
    bars_1w = _closed_history(weekly.result(), now, 168)
    btc_bars = bars_1h[-240:] if symbol == "BTCUSDT" else _closed_history(btc.result(), now, 1)
    quote_current = (
        quote is not None and quote.is_valid_book
        and quote.is_fresh_at(now, max_age_seconds=60)
    )
    derivatives_current = derivatives is not None and derivatives.is_fresh_at(now)
    macro_available = macro is not None and any(
        item is not None for item in (macro.fear_greed, macro.stablecoin_supply, macro.market_breadth)
    )
    core_history = len(bars_4h) >= 40 and len(bars_1h) >= 210
    recovery_history = (
        settings.early_recovery_enabled
        and len(bars_1h) >= DEFAULT_EARLY_RECOVERY_POLICY.min_closed_1h_bars
        and len(bars_4h) >= DEFAULT_EARLY_RECOVERY_POLICY.min_closed_4h_bars
    )
    continuation_history = (
        settings.bearish_continuation_enabled and len(bars_1h) >= 120 and len(bars_4h) >= 40
    )
    enough_history = core_history or recovery_history or continuation_history
    issues = [
        label for available, label in (
            (quote_current, "current_quote"),
            (core_history, "closed_history"),
            (len(btc_bars) >= 200, "btc_benchmark"),
            (derivatives_current, "derivatives"),
            (len(bars_1w) >= 15, "weekly_history"),
            (macro_available, "macro_context"),
        ) if not available
    ]
    liquidity = {
        "24h_volume": "unknown", "spread": "unknown",
    }
    if quote is not None and quote_current:
        liquidity = {
            "24h_volume": "passed" if quote.quote_volume_24h >= Decimal("500000") else "failed",
            "spread": "passed" if quote.spread_bps <= Decimal("50") else "failed",
        }

    journal = ScanDecisionJournal()
    setups: list[CryptoOpportunity] = []
    if quote is not None and quote_current and enough_history and len(btc_bars) >= 200:
        evaluator = CryptoOpportunityScreener(
            settings, macro_provider, journal=journal,
            feature_contract=FEATURE_CONTRACT, evaluated_at=now,
        )
        try:
            setups = await evaluator.evaluate_symbol_inspection(
                instrument=instrument, quote=quote, market=market,
                candles=(bars_1h, bars_4h, bars_1w), btc_candles=btc_bars,
                macro_context=macro or MacroSentimentContext(),
                derivatives=derivatives if derivatives_current else None, decision_at=now,
            )
        except DiscoveryFeatureUnavailable:
            issues.append("discovery_inputs")
    if any(event["reason"] == "derivatives_stale_or_degraded" for event in journal.events):
        issues.append("derivatives")
    if any(event["reason"] == "feature_contract_unavailable" for event in journal.events):
        issues.append("discovery_inputs")
    family_checks = [
        {
            "family": event["stage"].removesuffix("_gates"),
            "reason": event["reason"],
            "gates": (
                event["gates"] if isinstance(event["gates"], dict)
                else {f"C{index}": value for index, value in enumerate(event["gates"], 1)}
            ) if event.get("enriched") is True else {},
        }
        for event in journal.events if event["stage"] in {"early_recovery_gates", "continuation_gates"}
    ]

    profile = None
    if bars_4h:
        vp = (
            hybrid_volume_profile(bars_1h, bars_4h, tick_size=instrument.price_tick)
            if settings.kinetic_ignition_v33_enabled
            else volume_profile(bars_4h[-180:], tick_size=instrument.price_tick)
        )
        if vp.total_volume > 0:
            profile = {"poc": str(vp.poc_price), "vah": str(vp.vah_price), "val": str(vp.val_price)}
    setup = _setup_view(max(setups, key=lambda item: item.score)) if setups and derivatives_current else None
    return {
        "record_kind": "symbol_insight",
        "symbol": symbol,
        "venue": market.venue.value,
        "market_kind": instrument.market_kind.value,
        "qualified": False,
        "status": "partial" if issues else "setup_detected" if setup else "no_setup",
        "observed_at": now.isoformat(),
        "screening_policy_version": screening_policy_version_for(settings),
        "feature_contract": FEATURE_CONTRACT,
        "input_issues": list(dict.fromkeys(issues)),
        "liquidity": liquidity,
        "market": {
            "quote_time": quote.observed_at.isoformat() if quote is not None and quote_current else None,
            "last_1h_close_at": bars_1h[-1].closed_at.isoformat() if bars_1h else None,
            "last_4h_close_at": bars_4h[-1].closed_at.isoformat() if bars_4h else None,
            "ema50_4h": str(ema([bar.close for bar in bars_4h], 50)[-1]) if len(bars_4h) >= 50 else None,
            "rsi14_4h": str(rsi([bar.close for bar in bars_4h], 14)[-1]) if len(bars_4h) >= 15 else None,
            "funding_bps": str(derivatives.funding_rate * 10000)
            if derivatives_current and derivatives is not None and derivatives.funding_rate is not None else None,
            "oi_change_7d_pct": str(derivatives.open_interest_change_7d * 100)
            if derivatives_current and derivatives is not None and derivatives.open_interest_change_7d is not None else None,
            "taker_ratio_4h": str(derivatives.taker_buy_sell_ratio_4h)
            if derivatives_current and derivatives is not None and derivatives.taker_buy_sell_ratio_4h is not None else None,
            "volume_profile": profile,
        },
        "notes": [event["reason"] for event in journal.events if event["stage"] == "stage2"],
        "directions": _gate_report(journal.events, enriched=derivatives_current),
        "family_checks": family_checks,
        "setup": setup,
    }
