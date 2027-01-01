"""Tests for Task 5: Rate-bounded :16/:31/:46 15-minute Kinetic Scout Service."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from algotrader.adapters.external.models import MacroSentimentContext
from algotrader.api import portal
from algotrader.application import kinetic_scout_service as scout
from algotrader.application.auto_watchlist_service import AutoWatchlistService
from algotrader.application.kinetic_scout_service import (
    SCOUT_LOCK_RETRY_SECONDS,
    KineticScoutService,
)
from algotrader.config import Settings
from algotrader.domain.auto_watchlist import AutoWatchStatus
from algotrader.domain.coil_graduation import (
    confirmed_coil_cross_and_hold,
    resolve_breakout_shelf_stop,
)
from algotrader.domain.models import (
    AssetClass,
    Candle,
    DerivativesSnapshot,
    Instrument,
    InstrumentId,
    MarketKind,
    Quote,
    Venue,
)
from algotrader.domain.scan_observations import decode_value
from algotrader.domain.screener_policy import screening_policy_version_for
from algotrader.infrastructure.scout_evidence import CAPTURE_KEY, read_scout_evidence
from tests.test_coil_graduation_challenger import _deriv, _make_hold_bars, _staged_episode
from tests.test_kinetic_readiness import _make_opp


def _inst(symbol: str) -> Instrument:
    return Instrument(
        id=InstrumentId(Venue.BINANCE_USDM, symbol),
        base_asset=symbol.removesuffix("USDT"),
        quote_asset="USDT",
        asset_class=AssetClass.CRYPTO,
        market_kind=MarketKind.FUTURES,
        trading=True,
        price_tick=Decimal("0.0001"),
        quantity_step=Decimal("1"),
        min_quantity=Decimal("1"),
        min_notional=Decimal("5"),
    )


def _series_15m(now: datetime, *, accel_mult: Decimal = Decimal("1.0"), gain_pct: Decimal = Decimal("0.0")) -> list[Candle]:
    q_end = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)
    bars: list[Candle] = []
    for i in range(96):
        opened = q_end - timedelta(minutes=15 * (96 - i))
        closed = opened + timedelta(minutes=15)
        is_recent = i >= 72
        qv = Decimal("50000") * (accel_mult if is_recent else Decimal("1.0"))
        base_px = Decimal("1.0000")
        if is_recent:
            step = Decimal(str((i - 71) / 24.0))
            cl = base_px * (Decimal("1") + gain_pct / Decimal("100") * step)
        else:
            cl = base_px
        bars.append(
            Candle(
                opened_at=opened,
                closed_at=closed,
                open=base_px if i == 72 else cl * Decimal("0.998"),
                high=cl * Decimal("1.003"),
                low=cl * Decimal("0.996"),
                close=cl,
                volume=qv / max(cl, Decimal("0.01")),
                quote_volume=qv,
                closed=True,
            )
        )
    return bars


@pytest.mark.asyncio
async def test_scout_skips_top_of_hour_window_with_zero_requests(tmp_path: Path) -> None:
    calls = 0

    class CountingMarket:
        venue = Venue.BINANCE_USDM

        async def instruments(self) -> list[Instrument]:
            nonlocal calls
            calls += 1
            return []

        async def quotes(self, _insts: Any) -> list[Quote]:
            nonlocal calls
            calls += 1
            return []

        async def candles(self, _inst: Instrument, _iv: str, _lim: int) -> list[Candle]:
            nonlocal calls
            calls += 1
            return []

    svc = KineticScoutService(
        settings=Settings(_env_file=None, kinetic_ignition_v33_enabled=True, kinetic_scout_15m_enabled=True),
        market=CountingMarket(),
        derivatives=None,
        macro_provider=None,
        auto_watchlist=AutoWatchlistService(tmp_path / "state.sqlite3"),
        scan_lock=asyncio.Lock(),
    )
    res = await svc.run_quarter_hour_tick(now=datetime(2026, 11, 24, 12, 2, tzinfo=UTC))
    assert res["status"] == "skipped_hourly_window"
    assert calls == 0


@pytest.mark.parametrize(
    ("mode", "status", "requests", "retries"),
    [
        ("release", "no_instruments", 1, 1),
        ("busy", "skipped_scan_lock_busy", 0, 2),
        ("next_candle", "skipped_scheduled_candle_window", 0, 1),
        ("late_start", "skipped_scheduled_candle_window", 0, 0),
        ("hourly_cutoff", "skipped_scheduled_candle_window", 0, 1),
    ],
)
async def test_scheduled_scout_retries_only_a_busy_lock_in_its_original_candle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str, status: str, requests: int, retries: int,
) -> None:
    scheduled = datetime(2026, 12, 5, 12, 46 if mode == "hourly_cutoff" else 16, tzinfo=UTC)
    current = scheduled + timedelta(minutes=15) if mode == "late_start" else scheduled
    lock = asyncio.Lock()
    await lock.acquire()
    calls: list[datetime] = []

    class CountingMarket:
        async def instruments(self) -> list[Instrument]:
            assert lock.locked()
            calls.append(current)
            return []

    async def advance_clock(seconds: float) -> None:
        nonlocal current
        assert seconds == SCOUT_LOCK_RETRY_SECONDS
        if mode == "hourly_cutoff":
            current = scheduled.replace(minute=58)
        elif mode == "next_candle":
            current = scheduled.replace(minute=30)
        else:
            current += timedelta(seconds=seconds)
        if mode != "busy":
            lock.release()

    monkeypatch.setattr(asyncio, "sleep", advance_clock)
    svc = KineticScoutService(
        settings=Settings(_env_file=None), market=CountingMarket(), derivatives=None,
        macro_provider=None, auto_watchlist=AutoWatchlistService(tmp_path / "state.sqlite3"),
        scan_lock=lock, clock=lambda: current,
    )
    try:
        result = await svc.run_scheduled_tick(scheduled_at=scheduled)
        assert result["status"] == status and result["lock_retries"] == retries
        assert len(calls) == requests
        assert result["scheduled_at"] == scheduled.isoformat()
        if calls:
            assert calls == [scheduled + timedelta(seconds=SCOUT_LOCK_RETRY_SECONDS)]
            assert result["at"] == calls[0].isoformat()
    finally:
        if lock.locked():
            lock.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("base_v3_enabled", [False, True])
async def test_scout_stays_within_rate_budget_and_handles_degraded_derivatives_fail_closed(
    tmp_path: Path, base_v3_enabled: bool,
) -> None:
    now = datetime(2026, 11, 24, 12, 16, 10, tzinfo=UTC)
    btc = _inst("BTCUSDT")
    coil = _inst("OUSDT")
    deriv_calls = 0

    watch_svc = AutoWatchlistService(tmp_path / "state.sqlite3")
    watch_svc.enroll_pre_ignition_coil(
        {
            "symbol": "OUSDT",
            "direction": "long",
            "setup_label": "VCP_COMPRESSION_LONG",
            "execution_mode": "RETEST_ACCUMULATION",
            "score": "86.0",
            "tick_size": "0.0001",
            "first_seen_at": (now - timedelta(hours=1)).isoformat(),
            "evaluated_at": (now - timedelta(hours=1)).isoformat(),
            "current_price": "1.0000",
            "suggested_entry": "1.0000",
            "breakout_trigger": "1.0200",
            "suggested_stop": "0.9500",
            "suggested_targets": ["1.1000", "1.1500", "1.2000"],
            "publication_lane": "WATCHLIST_COIL",
            "checklist": [
                {"title": "Trend Baseline", "passed": True, "status": "passed", "detail": "ok"},
                {"title": "Anti-Chasing Validated", "passed": True, "status": "passed", "detail": "ok"},
                {"title": "Value Acceptance", "passed": True, "status": "passed", "detail": "ok"},
                {"title": "Volatility Compression", "passed": True, "status": "passed", "detail": "ok"},
                {"title": "Smart Money Absorption", "passed": True, "status": "passed", "detail": "ok"},
            ],
        },
        published_at=now - timedelta(hours=1),
        scan_id="scan-prev",
    )

    class DegradedMarket:
        venue = Venue.BINANCE_USDM

        async def instruments(self) -> list[Instrument]:
            return [btc, coil]

        async def quotes(self, _insts: Any) -> list[Quote]:
            return [
                Quote(
                    instrument_id=btc.id,
                    bid=Decimal("90000"),
                    ask=Decimal("90001"),
                    last=Decimal("90000.5"),
                    quote_volume_24h=Decimal("500000000"),
                    high_24h=Decimal("91000"),
                    low_24h=Decimal("89000"),
                    price_change_pct_24h=Decimal("0.2"),
                    observed_at=now,
                ),
                Quote(
                    instrument_id=coil.id,
                    bid=Decimal("1.0395"),
                    ask=Decimal("1.0405"),
                    last=Decimal("1.0400"),
                    quote_volume_24h=Decimal("4000000"),
                    high_24h=Decimal("1.0450"),
                    low_24h=Decimal("0.9900"),
                    price_change_pct_24h=Decimal("4.2"),
                    observed_at=now,
                ),
            ]

        async def candles(self, inst: Instrument, iv: str, _lim: int) -> list[Candle]:
            if iv == "15m":
                if inst.id.symbol == "BTCUSDT":
                    return _series_15m(now, accel_mult=Decimal("1.0"), gain_pct=Decimal("0.1"))
                return _series_15m(now, accel_mult=Decimal("2.2"), gain_pct=Decimal("4.0"))
            return []

        async def derivatives_snapshot(self, _inst: Instrument) -> DerivativesSnapshot:
            nonlocal deriv_calls
            deriv_calls += 1
            return DerivativesSnapshot(
                funding_rate=Decimal("0.00005"),
                basis_rate=Decimal("0"),
                open_interest=Decimal("1000000"),
                open_interest_change_1h=None,
                taker_buy_sell_ratio=None,
                bid_depth_notional=Decimal("50000"),
                ask_depth_notional=Decimal("50000"),
                degraded_telemetry=True,
                observed_at=now,
            )

    class DummyMacro:
        async def get_context(self) -> MacroSentimentContext:
            return MacroSentimentContext(observed_at=now)

    mkt = DegradedMarket()
    svc = KineticScoutService(
        settings=Settings(
            _env_file=None, kinetic_ignition_v33_enabled=True, kinetic_scout_15m_enabled=True,
            scout_h1_evidence_capture_enabled=True,
            st2_v3_shadow_enabled=base_v3_enabled,
            st2_entry_shadow_enabled=base_v3_enabled,
        ),
        market=mkt,
        derivatives=mkt,
        macro_provider=DummyMacro(),
        auto_watchlist=watch_svc,
        scan_lock=asyncio.Lock(),
    )
    res = await svc.run_quarter_hour_tick(now=now)
    assert res["status"] == "ok"
    assert res["estimated_fapi_weight"] <= 300
    assert res["futures_data_calls"] <= 40
    assert deriv_calls <= 6
    rank_receipt = res["staged_priority_shadow"]
    assert rank_receipt["publication_enabled"] is False
    assert rank_receipt["baseline"] == rank_receipt["challenger"] == ["OUSDT"]
    assert rank_receipt["pool"][0]["episode_id"]
    assert res["promoted_count"] == 0
    receipt_dir = tmp_path / "scout-receipts"
    portal._persist_scout_receipt(receipt_dir, now, res, True)
    [slot] = receipt_dir.glob("*.json")
    capture = read_scout_evidence(tmp_path / "scout-evidence", json.loads(slot.read_text()))["evidence"]
    [macro_call] = capture["deep"]["macro_calls"]
    assert decode_value(macro_call).result == MacroSentimentContext(observed_at=now)
    assert capture["deep"]["journal"]
    # Because derivatives were degraded, OUSDT must remain safely in WATCHLIST (neither promoted nor invalidated!)
    eps = watch_svc.list_episodes(now=now)
    assert len(eps) == 1 and eps[0].status is AutoWatchStatus.WATCHLIST


@pytest.mark.asyncio
async def test_scout_slices_96_closed_bars_when_live_wire_includes_trailing_open_kline(
    tmp_path: Path,
) -> None:
    """Regression: live Binance `/fapi/v1/klines?interval=15m` appends 1 open candle (`closed=False`).

    Verify KineticScoutService requests `limit=97` (`weight=1`, `< 100`) and slices the 96 closed bars
    so `scout_features` evaluates `available=True` in production instead of failing `len < 96`.
    """
    now = datetime(2026, 11, 24, 12, 16, 10, tzinfo=UTC)
    btc = _inst("BTCUSDT")
    coil = _inst("VVVUSDT")
    requested_limits: list[int] = []

    watch_svc = AutoWatchlistService(tmp_path / "live_wire.sqlite3")
    watch_svc.enroll_pre_ignition_coil(
        {
            "symbol": "VVVUSDT",
            "direction": "long",
            "setup_label": "VCP_COMPRESSION_LONG",
            "execution_mode": "RETEST_ACCUMULATION",
            "score": "88.0",
            "tick_size": "0.0001",
            "first_seen_at": (now - timedelta(hours=2)).isoformat(),
            "evaluated_at": (now - timedelta(hours=1)).isoformat(),
            "current_price": "1.0000",
            "suggested_entry": "1.0000",
            "breakout_trigger": "1.0300",
            "suggested_stop": "0.9500",
            "suggested_targets": ["1.1000", "1.1500", "1.2200"],
            "publication_lane": "WATCHLIST_COIL",
            "checklist": [
                {"title": "Trend Baseline", "passed": True, "status": "passed", "detail": "ok"},
                {"title": "Anti-Chasing Validated", "passed": True, "status": "passed", "detail": "ok"},
                {"title": "Value Acceptance", "passed": True, "status": "passed", "detail": "ok"},
                {"title": "Volatility Compression", "passed": True, "status": "passed", "detail": "ok"},
                {"title": "Smart Money Absorption", "passed": True, "status": "passed", "detail": "ok"},
            ],
        },
        published_at=now - timedelta(hours=1),
        scan_id="scan-prev",
    )

    def _wire_96_closed_plus_1_open(accel_mult: Decimal, gain_pct: Decimal) -> list[Candle]:
        closed_96 = _series_15m(now, accel_mult=accel_mult, gain_pct=gain_pct)
        last_cl = closed_96[-1]
        open_bar = Candle(
            opened_at=last_cl.closed_at,
            closed_at=last_cl.closed_at + timedelta(minutes=15),
            open=last_cl.close,
            high=last_cl.close * Decimal("1.002"),
            low=last_cl.close * Decimal("0.999"),
            close=last_cl.close * Decimal("1.001"),
            volume=Decimal("1000"),
            quote_volume=Decimal("1000"),
            closed=False,
        )
        # If service requested 96, wire would only have 95 closed + 1 open! With limit=97, wire has 96 closed + 1 open.
        return [*closed_96, open_bar]

    class LiveWireMarket:
        venue = Venue.BINANCE_USDM

        async def instruments(self) -> list[Instrument]:
            return [btc, coil]

        async def quotes(self, _insts: Any) -> list[Quote]:
            return [
                Quote(
                    instrument_id=btc.id,
                    bid=Decimal("90000"),
                    ask=Decimal("90001"),
                    last=Decimal("90000.5"),
                    quote_volume_24h=Decimal("500000000"),
                    high_24h=Decimal("91000"),
                    low_24h=Decimal("89000"),
                    price_change_pct_24h=Decimal("0.2"),
                    observed_at=now,
                ),
                Quote(
                    instrument_id=coil.id,
                    bid=Decimal("1.0395"),
                    ask=Decimal("1.0405"),
                    last=Decimal("1.0400"),
                    quote_volume_24h=Decimal("8000000"),
                    high_24h=Decimal("1.0450"),
                    low_24h=Decimal("0.9900"),
                    price_change_pct_24h=Decimal("4.2"),
                    observed_at=now,
                ),
            ]

        async def candles(self, inst: Instrument, iv: str, lim: int) -> list[Candle]:
            if iv == "15m":
                requested_limits.append(lim)
                wire = (
                    _wire_96_closed_plus_1_open(Decimal("1.0"), Decimal("0.1"))
                    if inst.id.symbol == "BTCUSDT"
                    else _wire_96_closed_plus_1_open(Decimal("2.2"), Decimal("4.0"))
                )
                return wire[-lim:]
            return []

    svc = KineticScoutService(
        settings=Settings(_env_file=None, kinetic_ignition_v33_enabled=True, kinetic_scout_15m_enabled=True),
        market=LiveWireMarket(),
        derivatives=None,
        macro_provider=None,
        auto_watchlist=watch_svc,
        scan_lock=asyncio.Lock(),
    )
    res = await svc.run_quarter_hour_tick(now=now)
    assert res["status"] == "ok"
    assert requested_limits == [97, 97]
    assert res["scouted_count"] == 1
    assert res["ignited_count"] == 1


def test_incremental_scout_sync_never_evicts_existing_on_radar_winners(tmp_path: Path) -> None:
    """Regression (COLLECTUSDT 19:31 UTC): 15m scout promoting a new symbol must NOT evict unrelated ON_RADAR winners."""
    t0 = datetime(2026, 11, 26, 17, 1, tzinfo=UTC)
    t1 = datetime(2026, 11, 26, 19, 31, tzinfo=UTC)
    watch_svc = AutoWatchlistService(tmp_path / "collect_regression.sqlite3")

    def _cand(symbol: str, at: datetime, px: str, trig: str, stop: str, t1_px: str) -> dict[str, Any]:
        return {
            "symbol": symbol,
            "direction": "long",
            "setup_label": "VCP_COMPRESSION_LONG",
            "execution_mode": "CEILING_BREAKOUT",
            "score": "92.0",
            "tick_size": "0.0001",
            "first_seen_at": at.isoformat(),
            "evaluated_at": at.isoformat(),
            "current_price": px,
            "suggested_entry": px,
            "breakout_trigger": trig,
            "suggested_stop": stop,
            "suggested_targets": [t1_px],
            "checklist": [
                {"title": "Trend Baseline", "passed": True, "status": "passed", "detail": "ok"},
                {"title": "Anti-Chasing Validated", "passed": True, "status": "passed", "detail": "ok"},
                {"title": "Value Acceptance", "passed": True, "status": "passed", "detail": "ok"},
                {"title": "Volatility Compression", "passed": True, "status": "passed", "detail": "ok"},
                {"title": "Smart Money Absorption", "passed": True, "status": "passed", "detail": "ok"},
            ],
        }

    # 17:01 UTC full hourly scan enrolls COLLECTUSDT onto ON_RADAR
    watch_svc.sync_from_scan(
        published_opportunities=[_cand("COLLECTUSDT", t0, "0.0278", "0.0285", "0.0260", "0.0327")],
        radar_events=[],
        now=t0,
        scan_id="hourly-1701",
    )
    # 19:31 UTC 15m scout promotes a new symbol incrementally
    watch_svc.sync_from_scan(
        published_opportunities=[_cand("VVVUSDT", t1, "26.60", "27.20", "25.00", "31.00")],
        radar_events=[],
        now=t1,
        scan_id="scout-1931",
        incremental=True,
    )
    eps = {e.symbol: e for e in watch_svc.list_episodes(now=t1)}
    assert eps["COLLECTUSDT"].status is AutoWatchStatus.ON_RADAR
    assert eps["COLLECTUSDT"].eviction_reason is None
    assert eps["VVVUSDT"].status is AutoWatchStatus.ON_RADAR





@pytest.mark.parametrize("lead_us", [42, 1016, 200_000])
async def test_scheduled_scout_recovers_early_wake_without_duplicate_requests(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lead_us: int,
) -> None:
    slot = datetime(2026, 12, 12, 13, 6, tzinfo=UTC)
    current = slot - timedelta(microseconds=lead_us)
    calls = []

    class Market:
        async def instruments(self) -> list[Instrument]:
            calls.append(current)
            return []

    async def advance(seconds: float) -> None:
        nonlocal current
        current += timedelta(seconds=seconds)

    monkeypatch.setattr(asyncio, "sleep", advance)
    service = KineticScoutService(
        settings=Settings(_env_file=None), market=Market(), derivatives=None,
        macro_provider=None, auto_watchlist=AutoWatchlistService(tmp_path / "scout.sqlite3"),
        scan_lock=asyncio.Lock(), clock=lambda: current,
    )
    receipt = await service.run_scheduled_tick(scheduled_at=slot)
    if lead_us == 200_000:
        assert receipt["status"] == "skipped_scheduled_candle_window"
        assert not calls
    else:
        assert receipt["status"] == "no_instruments"
        duplicate = await service.run_scheduled_tick(scheduled_at=slot)
        assert duplicate["status"] == "skipped_duplicate_scheduled_slot"
        assert len(calls) == 1 and calls[0] >= slot


class _ScoutFixtureMarket:
    def __init__(self, now: datetime, symbols: list[str], *, confirming: str | None = None) -> None:
        self.now = now
        self.instruments_by_symbol = {symbol: _inst(symbol) for symbol in ["BTCUSDT", *symbols]}
        self.confirming = confirming
        self.candle_calls: list[tuple[str, str, int]] = []
        self.quote_calls: list[tuple[str, ...]] = []
        self.derivatives_calls = 0

    async def instruments(self) -> list[Instrument]:
        return list(self.instruments_by_symbol.values())

    async def quotes(self, instruments: list[Instrument]) -> list[Quote]:
        self.quote_calls.append(tuple(inst.id.symbol for inst in instruments))
        return [
            Quote(
                inst.id, Decimal("1.0089"), Decimal("1.0091"), Decimal("1.009"), Decimal("5000000"),
                price_change_pct_24h=Decimal("3") if inst.id.symbol == "MOVERUSDT" else Decimal("1"),
                observed_at=self.now,
            )
            for inst in instruments
        ]

    async def candles(self, inst: Instrument, interval: str, limit: int) -> list[Candle]:
        self.candle_calls.append((inst.id.symbol, interval, limit))
        bars = _series_15m(self.now)
        if inst.id.symbol == self.confirming:
            hold = _make_hold_bars(end_at=self.now.replace(minute=0))
            return bars[:-len(hold)] + hold
        return bars

    async def derivatives_snapshot(self, _inst: Instrument) -> DerivativesSnapshot:
        self.derivatives_calls += 1
        return _deriv(self.now)


@pytest.mark.parametrize("fresh", ["passed", "failed", "missing", "stale"])
@pytest.mark.parametrize("capture", [False, True])
async def test_scout_frozen_graduation_requires_current_gates_through_publication(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fresh: str, capture: bool,
) -> None:
    now = datetime(2026, 12, 12, 13, 6, tzinfo=UTC)
    symbol = "COILUSDT"
    market = _ScoutFixtureMarket(now, [symbol], confirming=symbol)
    state_db = tmp_path / "atlas.sqlite3"
    settings = Settings(
        _env_file=None, state_db_path=state_db, kinetic_ignition_v33_enabled=True, kinetic_scout_15m_enabled=True,
        scout_h1_evidence_capture_enabled=capture,
        coil_trigger_15m_futures_hold_enabled=True, coil_trigger_15m_shelf_stop_enabled=True,
    )
    ledger = AutoWatchlistService(state_db)
    staged = _staged_episode(symbol=symbol, now=now)
    with ledger._lock, ledger._get_connection() as conn:
        ledger._upsert_episode_locked(conn, staged)
    current = _make_opp(wait_dip=False)
    current = replace(
        current, instrument=market.instruments_by_symbol[symbol], publication_lane="WATCHLIST_COIL",
        evaluated_at=now if fresh != "stale" else now - timedelta(minutes=5),
        checklist=(("Trend Baseline", fresh != "failed", "current gate evidence"), *current.checklist[1:]),
    )

    class ScreenBoundary:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.scan_counts = {"stage2_derivatives_attempted": 1}
            self.journal = kwargs.get("journal")

        async def screen(self, _market: Any, *, derivatives_port: Any, **kwargs: Any) -> list[Any]:
            await _market.candles(current.instrument, "4h", 90)
            await derivatives_port.derivatives_snapshot(current.instrument)
            if self.journal is not None:
                self.journal.note(symbol, "accumulation_gates", fresh, enriched=True, inputs={"ret24": Decimal("0.01")})
            return [] if fresh == "missing" else [current]

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(scout, "CryptoOpportunityScreener", ScreenBoundary)
    monkeypatch.setattr(portal, "_shared_runtime", None)
    monkeypatch.setattr(portal, "load_settings", lambda: settings)
    monkeypatch.setattr(portal, "_get_auto_watchlist_service", lambda _runtime=None: ledger)
    monkeypatch.setattr(portal, "_signal_telegram_radar", lambda **kwargs: None)
    monkeypatch.setattr(portal, "_episode_roster", [])
    monkeypatch.setattr(portal, "_cache_timestamp", now)
    monkeypatch.setattr(portal, "_screener_cache", {
        "opportunities": [], "screening_policy_version": screening_policy_version_for(settings),
        "radar_lifecycle_version": portal.RADAR_PUBLICATION_VERSION,
        "data_status": "current", "timestamp": now.isoformat(),
    })
    service = KineticScoutService(
        settings=settings, market=market, derivatives=market, macro_provider=None, auto_watchlist=ledger,
        scan_lock=asyncio.Lock(), clock=lambda: now, publish=portal._merge_scout_promotions,
    )
    receipt = await service.run_scheduled_tick(scheduled_at=now)
    assert receipt["confirmed_crosses"] == 1
    assert market.derivatives_calls == 1
    assert market.quote_calls == [("BTCUSDT", symbol), ("BTCUSDT", symbol)]
    assert market.candle_calls == [
        ("BTCUSDT", "15m", 97), (symbol, "15m", 97),
        (symbol, "4h", 90),
        *([(symbol, "1h", 250)] if fresh == "passed" else []),
    ]
    assert not service._scan_lock.locked()
    receipt_directory = tmp_path / "scout-receipts"
    portal._persist_scout_receipt(receipt_directory, now, receipt, capture)
    [saved_file] = receipt_directory.glob("*.json")
    saved_receipt = json.loads(saved_file.read_text())
    assert CAPTURE_KEY not in saved_receipt
    if capture:
        archive = read_scout_evidence(tmp_path / "scout-evidence", saved_receipt)
        evidence = archive["evidence"]
        assert archive["publication_enabled"] is False
        assert evidence["baseline_enrichments"] == [symbol]
        assert evidence["staged"][symbol]["episode_id"] == staged.episode_id
        columns = archive["candle_columns"]
        times = {"opened_at", "closed_at"}
        bars = [
            Candle(**{
                key: datetime.fromisoformat(value) if key in times else value if key == "closed" else Decimal(value)
                for key, value in zip(columns, row, strict=True)
            }) for row in evidence["candles_15m"][symbol]
        ]
        assert staged.trigger_price is not None
        assert confirmed_coil_cross_and_hold(bars, staged.trigger_price, now=now)
        deep = evidence["deep"]
        assert deep["top10"] == []
        book = decode_value(deep["effective_quotes"][symbol])
        assert book.ask == Decimal("1.0091")
        assert decode_value(deep["derivatives"][symbol]) == _deriv(now)
        [deep_candle_read] = deep["candles"]
        assert deep_candle_read["interval"] == "4h"
        assert deep_candle_read["symbol"] == symbol
        assert len(deep_candle_read["bars"]) == 96
        assert deep["journal"][0]["inputs"]["ret24"] == "0.01"
        assert bool(deep["published"]) is (fresh == "passed")
        if fresh == "passed":
            assert resolve_breakout_shelf_stop(
                bars, entry=book.ask, tick_size=staged.tick_size, fallback_stop=staged.stop_price,
            ) is not None
        elif fresh == "missing":
            assert deep["opportunities"] == []
        else:
            [opportunity] = deep["opportunities"]
            assert opportunity["checklist"][0][1] is (fresh != "failed")
    else:
        assert "h1_evidence" not in saved_receipt
        assert not (tmp_path / "scout-evidence").exists()
    _, projection = portal._project_public_screener_state(settings, now=now)
    [record] = ledger.list_episodes(now=now)
    assert record.episode_id == staged.episode_id
    if fresh == "passed":
        assert receipt["promoted_count"] == 1
        [card] = projection["opportunities"]
        assert card["checklist"][0]["detail"] == "current gate evidence"
        assert card["staging_episode_id"] == staged.episode_id
        assert record.status is AutoWatchStatus.ON_RADAR
    else:
        assert receipt["promoted_count"] == 0
        assert receipt["blocked_reasons"]["current_graduation_gates_unverified"] == 1
        assert projection["opportunities"] == []
        assert record.status is AutoWatchStatus.WATCHLIST


async def test_h1_capture_keeps_zero_ignition_evidence_and_reports_write_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 24, 13, 6, tzinfo=UTC)
    symbols = [f"ALT{i}USDT" for i in range(50)]
    market = _ScoutFixtureMarket(now, symbols)
    settings = Settings(_env_file=None, scout_h1_evidence_capture_enabled=True)
    service = KineticScoutService(
        settings=settings, market=market, derivatives=market, macro_provider=None,
        auto_watchlist=AutoWatchlistService(tmp_path / "atlas.sqlite3"),
        scan_lock=asyncio.Lock(), clock=lambda: now,
    )
    receipt = await service.run_scheduled_tick(scheduled_at=now)
    assert receipt["scouted_count"] == 48
    assert len(market.candle_calls) == 49
    assert len(market.quote_calls) == 1
    assert market.derivatives_calls == 0
    assert receipt["ignited_count"] == receipt["promoted_count"] == 0

    receipt_dir = tmp_path / "scout-receipts"
    portal._persist_scout_receipt(receipt_dir, now, receipt, True)
    [slot] = receipt_dir.glob("*.json")
    saved = json.loads(slot.read_text())
    evidence_dir = tmp_path / "scout-evidence"
    evidence = read_scout_evidence(evidence_dir, saved)["evidence"]
    assert len(evidence["candles_15m"]) == 48
    assert len(evidence["rank_tickers"]) == 51
    assert evidence["baseline_enrichments"] == []
    assert evidence["deep"] is None

    next_week = now + timedelta(days=7)
    next_receipt = {**receipt, "scheduled_at": next_week.isoformat(), "scan_id": "scout-next-week"}
    portal._persist_scout_receipt(receipt_dir, next_week, next_receipt, True)
    assert len(list(evidence_dir.glob("*.gz"))) == 1
    with pytest.raises(ValueError, match="checksum mismatch"):
        read_scout_evidence(evidence_dir, saved)
    assert read_scout_evidence(evidence_dir, json.loads(slot.read_text()))["scan_id"] == "scout-next-week"

    def broken_disk(*_args: Any) -> None:
        raise OSError("test write failure")

    monkeypatch.setattr(portal, "write_scout_evidence", broken_disk)
    portal._persist_scout_receipt(receipt_dir, next_week, next_receipt, True)
    failed = json.loads(slot.read_text())
    assert failed["h1_evidence"]["status"] == "failed"
    assert failed["status"] == "ok"
    assert failed["promoted_count"] == 0
    assert CAPTURE_KEY not in failed
    with pytest.raises(ValueError, match="unavailable"):
        read_scout_evidence(evidence_dir, failed)


async def test_scout_priority_filters_and_deduplicates_before_capacity(tmp_path: Path) -> None:
    now = datetime(2026, 12, 12, 13, 6, tzinfo=UTC)
    settings = Settings(
        _env_file=None, kinetic_ignition_v33_enabled=True, kinetic_scout_15m_enabled=True,
        coil_trigger_15m_futures_hold_enabled=True,
    )
    symbols = [f"SHORT{i:02}USDT" for i in range(48)]
    market = _ScoutFixtureMarket(now, [*symbols, "COILUSDT", "EXPIREDUSDT", "EMERGINGUSDT", "MOVERUSDT"])
    ledger = AutoWatchlistService(tmp_path / "scout.sqlite3")
    coil = _staged_episode(symbol="COILUSDT", now=now)
    with ledger._lock, ledger._get_connection() as conn:
        for i, symbol in enumerate(symbols):
            ledger._upsert_episode_locked(conn, replace(
                coil, episode_id=f"short-{i}", symbol=symbol, direction="short", was_promoted_to_watchlist=True,
            ))
        for i in range(49):
            ledger._upsert_episode_locked(conn, replace(coil, episode_id=f"dup-{i}"))
        ledger._upsert_episode_locked(conn, replace(
            coil, episode_id="expired", symbol="EXPIREDUSDT", expires_at=now,
        ))
        ledger._upsert_episode_locked(conn, replace(
            coil, episode_id="emerging", symbol="EMERGINGUSDT", setup_label="MOMENTUM_EMERGING_LONG",
        ))

    service = KineticScoutService(
        settings=settings, market=market, derivatives=None, macro_provider=None, auto_watchlist=ledger,
        scan_lock=asyncio.Lock(), clock=lambda: now,
    )
    receipt = await service.run_scheduled_tick(scheduled_at=now)
    fetched = [symbol for symbol, interval, _ in market.candle_calls if interval == "15m"]
    assert receipt["scouted_count"] == scout.SCOUT_MAX_SYMBOLS
    assert receipt["coil_capacity_deferred"] == 0
    assert fetched[:2] == ["BTCUSDT", "COILUSDT"]
    assert "MOVERUSDT" in fetched
    assert len(set(fetched)) == len(fetched) == 49


def test_scout_shadow_ranking_persistence_and_fixed_budget_displacement() -> None:
    """Shadow ranking preserves confirmed-trigger priority and mover slots while displacing
    lower-priority staged coils within the 6-slot enrichment budget."""
    from algotrader.domain.scout_shadow_ranking import (
        rank_staged_coils,
        relative_strength_persistence,
    )

    t0 = datetime(2026, 12, 22, 0, 0, tzinfo=UTC)
    btc_bars = [
        Candle(
            opened_at=t0 + timedelta(minutes=15 * i),
            closed_at=t0 + timedelta(minutes=15 * (i + 1)),
            open=Decimal("100"),
            high=Decimal("100.5"),
            low=Decimal("99.5"),
            close=Decimal("100"),
            volume=Decimal("100"),
            quote_volume=Decimal("10000"),
            closed=True,
        )
        for i in range(36)
    ]
    # 4/4 persistent leader (+2% above BTC across all 4 hourly checks)
    strong_bars = [
        replace(
            b,
            open=Decimal("100") + Decimal("0.12") * i,
            high=Decimal("101") + Decimal("0.12") * i,
            low=Decimal("99.5") + Decimal("0.12") * i,
            close=Decimal("100.2") + Decimal("0.12") * i,
        )
        for i, b in enumerate(btc_bars)
    ]
    assert relative_strength_persistence(strong_bars, btc_bars) == 4
    # Misaligned or unclosed bars fail closed with None
    assert relative_strength_persistence(strong_bars[:-1], btc_bars) is None
    unclosed_last = [*strong_bars[:-1], replace(strong_bars[-1], closed=False)]
    assert relative_strength_persistence(unclosed_last, btc_bars) is None

    # 8-symbol pool > 6-slot cap:
    # - CONF1, CONF2: confirmed triggers (keep top 2 confirmed slots, reranked among themselves)
    # - MOVER1: non-staged mover (not in keys -> MUST stay anchored at index 2)
    # - NOEVID: staged coil lacking persistence evidence (not in keys -> MUST stay anchored at index 4)
    # - COIL_LOW1, COIL_LOW2 (indices 3, 5) vs COIL_HIGH1, COIL_HIGH2 (indices 6, 7):
    #   COIL_HIGH1 & COIL_HIGH2 have stronger persistence/turnover and should displace COIL_LOW1 & COIL_LOW2!
    baseline_order = [
        "CONF1", "CONF2", "MOVER1", "COIL_LOW1", "NOEVID", "COIL_LOW2", "COIL_HIGH1", "COIL_HIGH2",
    ]
    confirmed = {"CONF1", "CONF2"}
    keys = {
        "CONF1": (-2, Decimal("-1.5"), Decimal("0.010"), Decimal("-3.0")),
        "CONF2": (-4, Decimal("-2.0"), Decimal("0.005"), Decimal("-2.5")),
        "COIL_LOW1": (-1, Decimal("-1.4"), Decimal("0.020"), Decimal("-5.0")),
        "COIL_LOW2": (-2, Decimal("-1.5"), Decimal("0.015"), Decimal("-4.0")),
        "COIL_HIGH1": (-4, Decimal("-2.5"), Decimal("0.004"), Decimal("-2.0")),
        "COIL_HIGH2": (-4, Decimal("-1.8"), Decimal("0.006"), Decimal("-2.2")),
    }
    challenger = rank_staged_coils(baseline_order, keys, confirmed, limit=6)
    assert challenger == ["CONF2", "CONF1", "MOVER1", "COIL_HIGH1", "NOEVID", "COIL_HIGH2"]
    assert challenger[2] == "MOVER1"
    assert challenger[4] == "NOEVID"
    assert [s for s in challenger if s not in baseline_order[:6]] == ["COIL_HIGH1", "COIL_HIGH2"]
    assert [s for s in baseline_order[:6] if s not in challenger] == ["COIL_LOW1", "COIL_LOW2"]
