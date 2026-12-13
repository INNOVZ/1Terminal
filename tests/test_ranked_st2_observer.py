from __future__ import annotations

import socket
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from algotrader.application.ranked_st2_observer import ARMS, POLICY_VERSION, RankedST2Observer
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
from algotrader.domain.scan_observations import RecordedCall, ScanRecord
from algotrader.infrastructure.scan_archive import LocalScanArchive

D = Decimal
AT = datetime(2026, 12, 5, tzinfo=UTC)


def _candles(at: datetime, hours: int, count: int, *, leader: bool = False) -> list[Candle]:
    interval = timedelta(hours=hours)
    end = at.replace(hour=at.hour - at.hour % hours, minute=0, second=0, microsecond=0)
    result = []
    for index in range(count):
        opened = end - (count - index) * interval
        close = D("100") + (D("0.55") * max(0, index - count + 11) if leader else 0)
        result.append(Candle(opened, opened + interval - timedelta(milliseconds=1), close,
                             close + 1, close - 1, close, D("10"), D("1000")))
    return result


def _record(at: datetime, symbol: str = "AAAUSDT") -> ScanRecord:
    ident = InstrumentId(Venue.BINANCE_USDM, symbol)
    btc_ident = InstrumentId(Venue.BINANCE_USDM, "BTCUSDT")
    instrument = Instrument(ident, symbol[:-4], "USDT", AssetClass.CRYPTO, MarketKind.FUTURES, True,
                            D("0.01"), D("1"), D("1"), D("5"))
    btc = replace(instrument, id=btc_ident, base_asset="BTC")
    quote = Quote(ident, D("105.45"), D("105.55"), D("105.50"), D("18000000"), observed_at=at,
                  price_change_pct_24h=D("5.50"))
    deriv = DerivativesSnapshot(D("0.0001"), D("0"), D("1000"), D("0"), D("1.1"), D("35000"), D("35000"),
                                open_interest_change_4h=D("0"), observed_at=at)
    inputs = (
        RecordedCall("quotes", 0, {}, [quote]),
        RecordedCall("candles", 1, {"instrument": instrument, "interval": "1h"}, _candles(at, 1, 169, leader=True)),
        RecordedCall("candles", 2, {"instrument": instrument, "interval": "4h"}, _candles(at, 4, 60)),
        RecordedCall("candles", 3, {"instrument": btc, "interval": "1h"}, _candles(at, 1, 12)),
        RecordedCall("derivatives_snapshot", 4, {"instrument": instrument}, deriv),
    )
    return ScanRecord(str(uuid4()), at, at + timedelta(seconds=30), "complete", {}, {}, inputs,
                      ({"symbol": symbol, "stage": "selection", "reason": "selected"},),
                      ({"symbol": symbol, "direction": "long"},), {}, (instrument,))


def test_observer_reads_checksummed_archive_without_network_and_freezes_leader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def deny_network(*_args: object, **_kwargs: object) -> None:
        pytest.fail("offline observer attempted a network call")

    monkeypatch.setattr(socket, "socket", deny_network)
    record = _record(AT)
    archive = LocalScanArchive(tmp_path)
    archive.write_scan(record)
    report = RankedST2Observer().observe(archive.read_scan(record.scan_id))
    assert report == RankedST2Observer().observe(record)
    assert report["policy"] == POLICY_VERSION == "ranked-st2-observer-v2"
    assert report["publication_enabled"] is False
    assert report["network_requests"] == 0
    assert report["performance_claims_permitted"] is False
    assert report["btc_cascade_active"] is False
    assert set(report["alerts"]) == set(ARMS) == {"rotation", "rs6"}
    for alert in report["alerts"].values():
        assert alert["symbol"] == "AAAUSDT"
        assert alert["state"] == "observed_24h_momentum_bracket"
        assert alert["horizon_hours"] == 24
        assert alert["absolute_momentum"] == "positive"
        assert D(alert["frozen_24h_ceiling"]) == D("106.5")
        assert D("4.00") <= D(alert["stop_distance_pct"]) <= D("8.00")
        ask = D(alert["ask_at_observation"])
        stop = D(alert["structural_stop"])
        target = D(alert["target_1_5r"])
        assert stop < ask < target
        assert ((target - ask) / (ask - stop)).quantize(D("0.01")) == D("1.50")
        assert alert["core_lane_in_scan"] == "ON_RADAR"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"funding_rate": D("0.00021")}, "crowded_funding"),
        ({"open_interest_change_1h": D("-0.021")}, "oi_unwinding"),
        ({"open_interest_change_4h": None}, "derivatives_components_missing"),
        ({"observed_at": AT + timedelta(minutes=1)}, "derivatives_missing_or_stale"),
        ({"observed_at": AT - timedelta(minutes=6)}, "derivatives_missing_or_stale"),
    ],
)
def test_observer_withholds_stale_missing_or_risky_flow(change: dict[str, object], reason: str) -> None:
    record = _record(AT)
    deriv = record.inputs[-1]
    amended = replace(record, inputs=record.inputs[:-1] + (replace(deriv, result=replace(deriv.result, **change)),))
    report = RankedST2Observer().observe(amended)
    assert report["eligibility_counts"] == {reason: 1}
    assert report["alerts"] == {}


def test_observer_rejects_gapped_history_and_already_ranked_names() -> None:
    record = _record(AT)
    hourly = record.inputs[1]
    gapped = replace(record, inputs=(record.inputs[0], replace(hourly, result=hourly.result[:-1]), *record.inputs[2:]))
    assert RankedST2Observer().observe(gapped)["eligibility_counts"] == {"closed_history_missing_or_unaligned": 1}
    quotes = record.inputs[0]
    already_top = replace(quotes, result=[replace(quotes.result[0], price_change_pct_24h=D("10"))])
    assert RankedST2Observer().observe(replace(record, inputs=(already_top, *record.inputs[1:])))["alerts"] == {}


def test_observer_has_matched_slots_per_arm_cooldown_and_no_replayed_slots() -> None:
    observer = RankedST2Observer()
    first = observer.observe(_record(AT))
    assert set(first["alerts"]) == set(ARMS)
    assert observer.observe(_record(AT + timedelta(hours=1), "BBBUSDT"))["alerts"] == {}
    assert observer.observe(_record(AT + timedelta(hours=8)))["alerts"] == {}
    third_slot = observer.observe(_record(AT + timedelta(hours=16), "BBBUSDT"))
    assert set(third_slot["alerts"]) == set(ARMS)
    with pytest.raises(ValueError, match="strictly increasing"):
        observer.observe(_record(AT))
    assert set(observer.observe(_record(AT + timedelta(hours=48)))["alerts"]) == set(ARMS)


@pytest.mark.parametrize("symbol", ["PAXGUSDT", "XAUTUSDT", "USDCUSDT"])
def test_observer_rejects_non_crypto_gold_and_stablecoin_pegs(symbol: str) -> None:
    report = RankedST2Observer().observe(_record(AT, symbol=symbol))
    assert report["eligibility_counts"] == {"non_crypto_pegged_asset": 1}
    assert report["alerts"] == {}


def test_observer_withholds_alerts_during_btc_cascade_without_burning_slot() -> None:
    observer = RankedST2Observer()
    record = _record(AT)
    btc_call = record.inputs[3]
    btc_bars = list(btc_call.result)
    last = btc_bars[-1]
    crash_close = last.close * D("0.97")  # -3.0% 1h drop triggers production _btc_cascade_context
    btc_bars[-1] = replace(last, close=crash_close, low=crash_close - D("0.5"))
    cascade_record = replace(
        record,
        inputs=(*record.inputs[:3], replace(btc_call, result=btc_bars), record.inputs[4]),
    )
    withheld = observer.observe(cascade_record)
    assert withheld["status"] == "observed_btc_cascade_withheld"
    assert withheld["btc_cascade_active"] is True
    assert withheld["eligible_count"] == 1
    assert withheld["alerts"] == {}

    # Slot was NOT burned by the cascade withhold: clean recovery inside the same 8h slot can fire
    recovered = observer.observe(_record(AT + timedelta(hours=1), "BBBUSDT"))
    assert recovered["status"] == "observed"
    assert recovered["btc_cascade_active"] is False
    assert set(recovered["alerts"]) == set(ARMS)


def test_shadow_service_persists_state_across_restarts_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Durable restart continuity: fresh service instance preserves used_slot, 48h cooldown, and idempotency."""
    from algotrader.application.ranked_st2_shadow_service import (
        ST2_SHADOW_SCHEMA_VERSION,
        RankedST2ShadowService,
    )

    def deny_network(*_args: object, **_kwargs: object) -> None:
        pytest.fail("archive-only ST2 shadow service attempted a network call")

    monkeypatch.setattr(socket, "socket", deny_network)
    archive_dir = tmp_path / "archive"
    db_path = tmp_path / "state.sqlite3"
    archive = LocalScanArchive(archive_dir)

    rec1 = _record(AT, "AAAUSDT")
    archive.write_scan(rec1)
    svc1 = RankedST2ShadowService(db_path)
    obs1 = svc1.observe_archived_scan(archive_dir, rec1.scan_id, recorded_at=AT + timedelta(minutes=1))
    assert obs1 is not None
    assert obs1["schema_version"] == ST2_SHADOW_SCHEMA_VERSION
    assert obs1["publication_enabled"] is False
    assert obs1["network_requests"] == 0
    assert obs1["paired_alert"] is True
    assert obs1["quote_book_by_arm"]["rs6"]["bid"] == "105.45"
    assert obs1["quote_book_by_arm"]["rs6"]["ask"] == "105.55"

    # Simulate container restart with a brand-new service instance on the same SQLite DB
    svc2 = RankedST2ShadowService(db_path)
    # Duplicate scan_id is idempotently ignored
    assert svc2.observe_archived_scan(archive_dir, rec1.scan_id) is None

    # Scan inside the same 8h slot -> observed, but slot already used (no duplicate alert!)
    rec2 = _record(AT + timedelta(hours=1), "BBBUSDT")
    archive.write_scan(rec2)
    obs2 = svc2.observe_archived_scan(archive_dir, rec2.scan_id, recorded_at=AT + timedelta(hours=1, minutes=1))
    assert obs2 is not None
    assert obs2["alerts"] == {}

    # Next 8h slot with AAAUSDT -> blocked by durable 48h cooldown!
    rec3 = _record(AT + timedelta(hours=8), "AAAUSDT")
    archive.write_scan(rec3)
    obs3 = svc2.observe_archived_scan(archive_dir, rec3.scan_id, recorded_at=AT + timedelta(hours=8, minutes=1))
    assert obs3 is not None
    assert obs3["alerts"] == {}

    # Next 8h slot with BBBUSDT -> alerts cleanly!
    rec4 = _record(AT + timedelta(hours=16), "BBBUSDT")
    archive.write_scan(rec4)
    obs4 = svc2.observe_archived_scan(archive_dir, rec4.scan_id, recorded_at=AT + timedelta(hours=16, minutes=1))
    assert obs4 is not None
    assert obs4["paired_alert"] is True
    assert obs4["alerts"]["rs6"]["symbol"] == "BBBUSDT"

    # Out-of-order older scan is skipped safely without raising
    older = _record(AT + timedelta(hours=2), "CCCUSDT")
    archive.write_scan(older)
    assert svc2.observe_archived_scan(archive_dir, older.scan_id) is None

    summary = svc2.build_summary(days=14, limit=20, now=AT + timedelta(hours=17))
    assert summary["policy"] == POLICY_VERSION
    assert summary["publication_enabled"] is False
    assert summary["zero_live_admission_impact"] is True
    assert summary["network_requests"] == 0
    assert summary["total_scans_observed"] == 4
    assert summary["paired_slots"] == 2
    assert summary["alerts_by_arm"] == {"rs6": 2, "rotation": 2}
    assert len(summary["recent_alerts"]) == 2
    assert summary["state"]["used_slot"] == int((AT + timedelta(hours=16, seconds=30)).timestamp()) // (8 * 3600)


def test_shadow_service_endpoint_and_sqlite_contention_off_event_loop(tmp_path: Path) -> None:
    """Private /api/screener/st2-shadow endpoint works read-only and SQLite contention never stalls event loop."""
    import asyncio
    import contextlib
    import sqlite3
    import time

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from algotrader.api import portal as portal_mod
    from algotrader.application.ranked_st2_shadow_service import RankedST2ShadowService

    db_path = tmp_path / "state.sqlite3"
    archive_dir = tmp_path / "archive"
    archive = LocalScanArchive(archive_dir)
    rec = _record(AT, "AAAUSDT")
    archive.write_scan(rec)

    svc = RankedST2ShadowService(db_path)
    assert svc.observe_archived_scan(archive_dir, rec.scan_id, recorded_at=AT + timedelta(minutes=1)) is not None

    # Verify private backend endpoint returns clean read-only summary
    app = FastAPI()
    app.include_router(portal_mod.portal_router)
    prev_svc = portal_mod._st2_shadow_service
    try:
        portal_mod._st2_shadow_service = svc
        client = TestClient(app)
        resp = client.get("/api/screener/st2-shadow?days=30&limit=10")
        assert resp.status_code == 200
        body = resp.json()
        assert body["policy"] == POLICY_VERSION
        assert body["publication_enabled"] is False
        assert body["network_requests"] == 0
        assert body["total_scans_observed"] == 1
        assert body["paired_slots"] == 1
        assert body["recent_alerts"][0]["quote_book_by_arm"]["rs6"]["ask"] == "105.55"
    finally:
        portal_mod._st2_shadow_service = prev_svc

    # Verify SQLite write contention fails fast off the asyncio event loop (<1.2s, heartbeat uninterrupted)
    rec2 = _record(AT + timedelta(hours=8), "BBBUSDT")
    archive.write_scan(rec2)
    blocker = sqlite3.connect(str(db_path), isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        async def _probe() -> tuple[float, float, int]:
            ticks: list[float] = []
            stop_ev = asyncio.Event()

            async def _hb() -> None:
                while not stop_ev.is_set():
                    ticks.append(time.monotonic())
                    await asyncio.sleep(0.05)

            hb_task = asyncio.create_task(_hb())
            t0 = time.monotonic()
            with contextlib.suppress(sqlite3.OperationalError, TimeoutError):
                await asyncio.wait_for(
                    asyncio.to_thread(svc.observe_archived_scan, archive_dir, rec2.scan_id),
                    timeout=1.5,
                )
            elapsed = time.monotonic() - t0
            stop_ev.set()
            await hb_task
            max_gap = max((b - a for a, b in zip(ticks, ticks[1:], strict=False)), default=0.0)
            return elapsed, max_gap, len(ticks)

        elapsed, max_gap, tick_count = asyncio.run(_probe())
        assert elapsed < 1.2, f"Expected fast fail under contention, took {elapsed:.2f}s"
        assert max_gap < 0.20, f"Event loop stalled for {max_gap:.2f}s"
        assert tick_count >= 5
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()


def test_shadow_service_preserves_full_stage0_board_on_scans_longer_than_60s(tmp_path: Path) -> None:
    """Scans taking >60s must retain Stage-0 bulk quotes for the $5M/+10% board while rejecting future quotes."""
    from algotrader.application.ranked_st2_shadow_service import RankedST2ShadowService

    started_at = AT
    completed_at = AT + timedelta(seconds=95)
    stage0_at = started_at + timedelta(seconds=2)  # 93s before completed_at (>60s)
    stage2_at = completed_at - timedelta(seconds=5)  # 5s before completed_at (<=60s)
    future_at = completed_at + timedelta(seconds=2)  # strictly future -> MUST be rejected

    base_rec = _record(started_at, "AAAUSDT")
    btc_inst = Instrument(
        InstrumentId(Venue.BINANCE_USDM, "BTCUSDT"), "BTC", "USDT",
        AssetClass.CRYPTO, MarketKind.FUTURES, True, D("0.1"), D("0.001"), D("0.001"), D("5"),
    )
    cohort_list = [base_rec.cohort[0], btc_inst]
    stage0_quotes: list[Quote] = [
        Quote(
            base_rec.cohort[0].id, D("105.45"), D("105.55"), D("105.50"), D("18000000"),
            observed_at=stage2_at, price_change_pct_24h=D("5.50"),
        ),
    ]
    # Add 104 Stage-0 $5M symbols (including 2 Top-10 gainers >= +10%) + 1 future-timestamped gainer
    for idx in range(104):
        sym = f"B{idx:03d}USDT"
        inst = Instrument(
            InstrumentId(Venue.BINANCE_USDM, sym), f"B{idx:03d}", "USDT",
            AssetClass.CRYPTO, MarketKind.FUTURES, True, D("0.01"), D("1"), D("1"), D("5"),
        )
        cohort_list.append(inst)
        chg = D("18.5") if idx == 0 else (D("12.4") if idx == 1 else D("1.5"))
        stage0_quotes.append(
            Quote(inst.id, D("10.00"), D("10.02"), D("10.01"), D("8000000"), observed_at=stage0_at, price_change_pct_24h=chg)
        )
    fut_inst = Instrument(
        InstrumentId(Venue.BINANCE_USDM, "FUTUREUSDT"), "FUTURE", "USDT",
        AssetClass.CRYPTO, MarketKind.FUTURES, True, D("0.01"), D("1"), D("1"), D("5"),
    )
    cohort_list.append(fut_inst)
    stage0_quotes.append(
        Quote(fut_inst.id, D("10.00"), D("10.02"), D("10.01"), D("9000000"), observed_at=future_at, price_change_pct_24h=D("50.0"))
    )

    deriv = replace(base_rec.inputs[4].result, observed_at=stage2_at)
    long_scan = replace(
        base_rec,
        completed_at=completed_at,
        inputs=(
            RecordedCall("quotes", 0, {}, stage0_quotes),
            base_rec.inputs[1],
            base_rec.inputs[2],
            base_rec.inputs[3],
            replace(base_rec.inputs[4], result=deriv),
        ),
        cohort=tuple(cohort_list),
    )
    svc = RankedST2ShadowService(tmp_path / "state.sqlite3")
    obs = svc.observe_record(long_scan, recorded_at=completed_at + timedelta(seconds=2))
    assert obs is not None
    # All 105 valid $5M symbols counted (FUTUREUSDT rejected!), both >= +10% gainers on board!
    assert obs["board_5m_eligible_count"] == 105
    assert obs["board_5m_top10"] == ["B000USDT", "B001USDT"]
    assert obs["paired_alert"] is True
    assert obs["quote_book_by_arm"]["rs6"]["ask"] == "105.55"

    summ = svc.build_summary(days=14, now=completed_at + timedelta(minutes=1))
    assert summ["observed_board_hours_5m"] == 1
