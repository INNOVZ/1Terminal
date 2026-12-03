"""Exercise the API through the real quote adapter and instrument evaluator."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from algotrader.adapters.binance.client import BinanceHttpClient
from algotrader.adapters.binance.futures import BinanceUsdmAdapter
from algotrader.adapters.external.models import FearGreedReading, MacroSentimentContext
from algotrader.api import portal
from algotrader.api.portal_app import create_app
from algotrader.application import symbol_insights
from algotrader.application.symbol_insights import InsightsBusy, SymbolInsights, analyze_symbol
from algotrader.config import Settings
from algotrader.domain.models import Venue
from algotrader.domain.screener_policy import screening_policy_version_for
from algotrader.domain.watchlist_models import WatchlistItem, WatchlistPriority, WyckoffStage
from tests.test_early_recovery import (
    _build_recovery_history,
    _make_derivs,
    _make_inst,
    _make_quote,
)

D = Decimal
HOUR_MS = 3_600_000


def exchange_fixture(*, stale_derivatives=False, funding="0.0001"):
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        now = int(datetime.now(UTC).timestamp() * 1000)
        hour = now // HOUR_MS * HOUR_MS
        path, params = request.url.path, request.url.params
        symbol = params["symbol"]
        calls.append((path, symbol, params.get("interval")))
        p = {
            "symbol": symbol, "time": now, "lastFundingRate": funding,
            "markPrice": "100", "indexPrice": "100",
        }
        if path == "/fapi/v1/klines":
            interval = {"1h": 1, "4h": 4, "1w": 168}[params["interval"]] * HOUR_MS
            boundary = now // interval * interval
            rows = []
            for i in range(int(params["limit"]), 0, -1):
                opened = boundary - i * interval
                rows.append([
                    opened, "100", "100.05", "99.95", "100", "100",
                    opened + interval - 1, "10000", 200, "50", "5000",
                ])
            rows.append([boundary, "100", "999", "99", "900", "1000", boundary + interval - 1, "100000"])
            return httpx.Response(200, json=rows)
        payload = {
            "/fapi/v1/ticker/24hr": {
                "symbol": symbol, "closeTime": now, "highPrice": "100.05", "lowPrice": "99.95",
                "priceChangePercent": "0", "quoteVolume": "1000000",
            },
            "/fapi/v1/ticker/bookTicker": {"symbol": symbol, "time": now, "bidPrice": "99.99", "askPrice": "100.01"},
            "/fapi/v1/premiumIndex": p,
            "/fapi/v1/openInterest": {"time": now, "openInterest": "2000"},
            "/futures/data/openInterestHist": [
                {"timestamp": hour - i * HOUR_MS, "sumOpenInterest": str(2000 - i)}
                for i in range(169)
            ],
            "/futures/data/takerlongshortRatio": [
                {"timestamp": hour - i * HOUR_MS, "buyVol": "120", "sellVol": "100"}
                for i in range(1, 27)
            ],
            "/fapi/v1/depth": {
                "T": now - 900_000 if stale_derivatives else now, "E": now,
                "bids": [["99", "100"]], "asks": [["101", "100"]],
            },
        }[path]
        return httpx.Response(200, json=payload)

    return calls, BinanceHttpClient("https://binance-fixture.invalid", transport=httpx.MockTransport(respond))


def macro_fixture():
    return MacroSentimentContext(fear_greed=FearGreedReading(50, "Neutral", datetime.now(UTC)))


def saved_watchlist_item():
    return WatchlistItem(
        symbol="SAVEDUSDT", name="SAVED", sector="DeFi", stage=WyckoffStage.COIL_IMMINENT,
        timeframe="1–3d", current_price=D("100"), trigger_price=D("105"),
        support_price=D("97"), invalidation_price=D("95"), target_1=D("110"), target_2=D("120"),
        distance_to_trigger_pct=D("5"), score=D("70"), thesis="Saved setup reference",
        checklist_passed=0, checklist_total=5, priority=WatchlistPriority.MEDIUM,
    )


@pytest.mark.parametrize("expected_status", ["setup_detected", "partial", "no_setup"])
async def test_real_insight_api_preserves_radar_and_watchlist(
    monkeypatch, tmp_path, expected_status,
):
    settings = Settings(
        _env_file=None, screener_cron_enabled=False, research_archive_dir=tmp_path / "scans",
    )
    now = datetime.now(UTC)
    stale_derivatives = expected_status == "partial"
    calls, exchange = exchange_fixture(
        stale_derivatives=stale_derivatives, funding="0.005" if expected_status == "no_setup" else "0.0001",
    )
    runtime = SimpleNamespace(
        settings=settings, futures_market=BinanceUsdmAdapter(exchange),
        macro_provider=SimpleNamespace(get_context=AsyncMock(return_value=macro_fixture())),
        run_crypto_scan=AsyncMock(side_effect=AssertionError("inspection called the scan runner")),
        last_scan_counts={"returned": 1},
    )
    published = {"symbol": "RADARUSDT", "score": "90", "breakout_trigger": "101"}
    publication = {
        "timestamp": now.isoformat(),
        "screening_policy_version": screening_policy_version_for(settings),
        "radar_lifecycle_version": portal.RADAR_PUBLICATION_VERSION,
        "data_status": "current",
        "opportunities": [published],
    }
    roster = [deepcopy(published)]
    monkeypatch.setattr(portal, "_shared_runtime", runtime)
    monkeypatch.setattr(portal, "_cached_instruments", [_make_inst(s) for s in ("BTCUSDT", "RADARUSDT", "SAVEDUSDT")])
    monkeypatch.setattr(portal, "_screener_cache", publication)
    monkeypatch.setattr(portal, "_episode_roster", roster)
    monkeypatch.setattr(portal, "_cache_timestamp", now)
    monkeypatch.setattr(portal, "_screener_task", None)
    monkeypatch.setattr(portal, "_is_refreshing", False)
    monkeypatch.setattr(portal, "_scan_execution_lock", asyncio.Lock())
    saved = saved_watchlist_item()
    monkeypatch.setattr(portal._watchlist_service, "get_item", lambda symbol: saved if symbol == saved.symbol else None)
    reconcile = Mock(side_effect=AssertionError("inspection reconciled Radar"))
    monkeypatch.setattr(portal, "reconcile_radar_cohort", reconcile)
    persist = Mock(side_effect=AssertionError("inspection wrote the publication"))
    monkeypatch.setattr(portal, "atomic_write_json", persist)
    paths = ("/api/screener/live", "/api/chart/RADARUSDT", "/api/chart/SAVEDUSDT")

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(settings)), base_url="http://atlas.test",
        ) as client:
            before = [(await client.get(path)).json() for path in paths]
            assert before[0]["opportunities"] == [published]
            assert before[1]["record_kind"] == "published_radar_candidate"
            assert before[2]["record_kind"] == "watchlist_view"
            assert before[2]["watchlist_view"]["trigger_price"] == "105.0"
            assert before[2]["watchlist_view"]["audit_verified"] is False
            calls.clear()

            response = await client.get("/api/insights/btcusdt")
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            payload = response.json()
            assert payload["record_kind"] == "symbol_insight"
            assert payload["qualified"] is False
            assert payload["liquidity"] == {"24h_volume": "passed", "spread": "passed"}
            assert payload["market"]["volume_profile"] is not None
            assert D(payload["market"]["ema50_4h"]) == 100
            assert D(payload["market"]["rsi14_4h"]) == 50
            assert payload["status"] == expected_status
            if expected_status == "setup_detected":
                assert payload["setup"]["archetype"] == "OI_ACCUMULATION_LONG"
                assert payload["directions"]["long"]["gates"]["L6"] == "passed"
                assert payload["setup"]["levels"] is not None
            else:
                assert payload["setup"] is None
            if stale_derivatives:
                assert payload["market"]["funding_bps"] is None
                assert payload["directions"]["long"]["gates"]["L6"] == "unknown"
                assert payload["directions"]["short"]["gates"]["S5"] == "unknown"
            else:
                assert D(payload["market"]["funding_bps"]) == (50 if expected_status == "no_setup" else 1)
                assert not payload["input_issues"]

            assert {symbol for _, symbol, _ in calls} == {"BTCUSDT"}
            assert len(calls) == 11
            assert len([call for call in calls if call[2] == "1h"]) == 1
            assert (await client.get("/api/insights/BTCUSDT")).json() == payload
            assert (await client.get("/api/insights/SAVEDUSDT")).status_code == 429
            assert (await client.get("/api/insights/invalid.symbol")).status_code == 422
            assert len(calls) == 11

            after = [(await client.get(path)).json() for path in paths]
            assert after == before
    finally:
        await exchange.close()

    assert portal._screener_cache == publication and portal._episode_roster == roster
    assert runtime.last_scan_counts == {"returned": 1}
    runtime.run_crypto_scan.assert_not_awaited()
    reconcile.assert_not_called()
    persist.assert_not_called()
    assert not settings.research_archive_dir.exists()


async def test_enabled_recovery_setup_uses_real_evaluator_and_prices():
    now = datetime.now(UTC)
    inst, benchmark = _make_inst("RECVUSDT"), _make_inst("BTCUSDT")
    hourly, four_hour, btc = _build_recovery_history(now)
    weekly = [
        replace(four_hour[-1], opened_at=now - timedelta(weeks=i + 1), closed_at=now - timedelta(weeks=i))
        for i in reversed(range(16))
    ]

    async def candles(instrument, interval, limit):
        if instrument == benchmark:
            return btc[-limit:]
        return {"1h": hourly, "4h": four_hour, "1w": weekly}[interval][-limit:]

    market = SimpleNamespace(
        venue=Venue.BINANCE_USDM,
        instruments=AsyncMock(return_value=[inst, benchmark]),
        symbol_quote=AsyncMock(return_value=_make_quote(inst.id.symbol, datetime.now(UTC))),
        candles=candles,
        derivatives_snapshot=AsyncMock(return_value=_make_derivs(datetime.now(UTC))),
    )
    result = await analyze_symbol(
        symbol=inst.id.symbol, market=market,
        settings=Settings(_env_file=None, early_recovery_enabled=True),
        macro_provider=SimpleNamespace(get_context=AsyncMock(return_value=macro_fixture())),
        instruments=[inst, benchmark],
    )
    setup = result["setup"]
    assert setup is not None, result
    assert setup["archetype"] == "RECOVERY_RECLAIM_LONG"
    assert setup["levels"] is not None
    assert D(setup["levels"]["invalidation"]) < D(setup["levels"]["entry"])
    assert D(setup["levels"]["targets"][0]) > D(setup["levels"]["entry"])
    assert len(setup["checklist"]) == 5 and all(check["passed"] for check in setup["checklist"])
    assert result["qualified"] is False



async def test_insight_budget_yields_to_a_scan_already_running_or_starting():
    service = SymbolInsights()
    started = asyncio.Event()
    cancelled = asyncio.Event()
    radar = asyncio.Lock()

    async def analyze():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    kwargs = {"symbol": "BTCUSDT", "policy": "test", "radar_busy": radar.locked, "analyze": analyze}
    async with radar:
        with pytest.raises(InsightsBusy):
            await service.get(**kwargs)
        assert not started.is_set()

    run = asyncio.create_task(service.get(**kwargs))
    await started.wait()
    with pytest.raises(InsightsBusy):
        await service.get(**kwargs)
    async with radar:
        with pytest.raises(InsightsBusy):
            await asyncio.wait_for(run, timeout=1)
        assert cancelled.is_set()


async def test_cached_insight_can_be_read_during_radar_scan_and_expires(monkeypatch):
    now = 100.0
    monkeypatch.setattr(symbol_insights, "monotonic", lambda: now)
    service = SymbolInsights()
    analyze = AsyncMock(side_effect=[{"status": "first"}, {"status": "second"}])
    radar = asyncio.Lock()
    args = {"symbol": "BTCUSDT", "policy": "test", "radar_busy": radar.locked, "analyze": analyze}

    assert await service.get(**args) == {"status": "first"}
    now += 45
    async with radar:
        assert await service.get(**args) == {"status": "first"}
        analyze.assert_awaited_once()
        with pytest.raises(InsightsBusy):
            await service.get(**{**args, "symbol": "SOLUSDT"})

    now += 16
    assert await service.get(**args) == {"status": "second"}
    assert analyze.await_count == 2


@pytest.mark.parametrize("stalled_source", ["macro", "derivatives"])
async def test_stalled_input_returns_partial_insights_and_cancels_the_slow_call(monkeypatch, stalled_source):
    cancelled = asyncio.Event()

    async def stalled(*args):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    settings = Settings(_env_file=None, screener_cron_enabled=False)
    calls, exchange = exchange_fixture()
    market = BinanceUsdmAdapter(exchange)
    macro = AsyncMock(side_effect=stalled) if stalled_source == "macro" else AsyncMock(return_value=macro_fixture())
    if stalled_source == "macro":
        monkeypatch.setattr(symbol_insights, "_MACRO_SOURCE_TIMEOUT_SECONDS", 0.05)
    else:
        monkeypatch.setattr(symbol_insights, "_MARKET_SOURCE_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(market, "derivatives_snapshot", stalled)
    monkeypatch.setattr(portal, "_shared_runtime", SimpleNamespace(
        settings=settings, futures_market=market, macro_provider=SimpleNamespace(get_context=macro),
    ))
    monkeypatch.setattr(portal, "_cached_instruments", [_make_inst("BTCUSDT")])
    monkeypatch.setattr(portal, "_scan_execution_lock", asyncio.Lock())

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(settings)), base_url="http://atlas.test",
        ) as client:
            response = await asyncio.wait_for(client.get("/api/insights/BTCUSDT"), timeout=2)
            result = response.json()
            assert response.status_code == 200 and result["status"] == "partial"
            assert result["input_issues"] == ["macro_context" if stalled_source == "macro" else "derivatives"]
            assert result["market"]["volume_profile"] is not None
            if stalled_source == "derivatives":
                assert result["setup"] is None
                assert result["directions"]["long"]["gates"]["L6"] == "unknown"
            else:
                assert result["setup"] is not None
            assert cancelled.is_set()
            count = len(calls)
            assert (await client.get("/api/insights/BTCUSDT")).json() == result
            assert len(calls) == count
    finally:
        await exchange.close()
