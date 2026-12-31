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
    assert summary["alerts_by_arm"] == {"rs6": 2, "rotation": 2, "rs6_bw055": 2}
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


def test_st2_excludes_btcdom_and_rejects_non_positive_6h_momentum() -> None:
    """ST2 v2 must exclude index contracts (BTCDOM/DEFI) and block falling-knife `return_6h <= 0`."""
    obs = RankedST2Observer()
    rec_idx = _record(AT, "BTCDOMUSDT")
    rep_idx = obs.observe(rec_idx)
    assert rep_idx["eligible_count"] == 0
    assert rep_idx["alerts"] == {}

    # Falling-knife relative-only: alt rallied +5% earlier (so ret24=+4% and above EMA20) then dipped -0.5%
    # over last 6h while BTC fell -4.5% over 6h -> RS6 >= +4pp for 4 bars, yet return_6h = -0.5% <= 0!
    obs2 = RankedST2Observer()
    rec_rel = _record(AT, "KNIFEUSDT")
    knife_1h = list(rec_rel.inputs[1].result)
    btc_1h = list(rec_rel.inputs[3].result)
    for i in range(len(btc_1h)):
        c = btc_1h[i]
        # BTC declines steadily over the last 6 bars (-0.75% per bar)
        back_from_end = len(btc_1h) - 1 - i
        px = D("100") - D("0.75") * max(0, 6 - back_from_end)
        btc_1h[i] = replace(c, open=px, high=px + D("0.2"), low=px - D("0.2"), close=px)
    for i in range(len(knife_1h) - 10, len(knife_1h)):
        c = knife_1h[i]
        # Alt jumped to 105.0 at -7h.. -4h, then slid to 104.5 at -1h (ret24=+4.5%, above EMA20, ret6=-0.48%)
        px = D("105.0") if i < len(knife_1h) - 3 else D("104.5")
        knife_1h[i] = replace(c, open=px, high=px + D("0.5"), low=px - D("0.5"), close=px)
    rec_knife = replace(
        rec_rel,
        inputs=(
            rec_rel.inputs[0],
            replace(rec_rel.inputs[1], result=knife_1h),
            rec_rel.inputs[2],
            replace(rec_rel.inputs[3], result=btc_1h),
            rec_rel.inputs[4],
        ),
    )
    rep_knife = obs2.observe(rec_knife)
    assert rep_knife["eligible_count"] == 0
    assert rep_knife["symbol_decisions"]["KNIFEUSDT"] == "non_positive_6h_momentum"


def test_st2_archive_only_24h_lifecycle_and_public_momentum_endpoint(tmp_path: Path) -> None:
    """Verify archive-only 24h lifecycle (ACTIVE -> TARGET / STOP-first / EXPIRED_24H) and public feed."""
    import asyncio

    import algotrader.api.portal as portal_mod
    from algotrader.application.ranked_st2_shadow_service import RankedST2ShadowService

    db_path = tmp_path / "state.sqlite3"
    svc = RankedST2ShadowService(db_path)

    # Scan 1 (T0): AAAUSDT enrolled as ACTIVE RS6 leader (entry=105.55, stop~101.33, target~111.88)
    rec1 = _record(AT, "AAAUSDT")
    obs1 = svc.observe_record(rec1, recorded_at=AT + timedelta(seconds=10))
    assert obs1 is not None and obs1["paired_alert"] is True
    feed1 = svc.build_momentum_feed(days=14, now=AT + timedelta(minutes=5))
    assert feed1["separate_from_core_radar"] is True
    assert feed1["network_requests"] == 0
    assert feed1["summary"]["active_count"] == 1
    assert feed1["active"][0]["symbol"] == "AAAUSDT"
    assert feed1["active"][0]["status"] == "ACTIVE"
    target_px = D(str(feed1["active"][0]["target_price"]))
    stop_px = D(str(feed1["active"][0]["stop_price"]))

    # Scan 2 (T0 + 2h): archived 1h candle (inputs[1]) breaches target_px -> resolves TARGET_REACHED cleanly!
    t2 = AT + timedelta(hours=2)
    rec2 = _record(t2, "AAAUSDT")
    hit_bars = list(rec2.inputs[1].result)
    last_bar = hit_bars[-1]
    hit_bars[-1] = replace(
        last_bar,
        open=D("106.0"),
        high=target_px + D("1.0"),
        low=stop_px + D("1.0"),
        close=target_px + D("0.5"),
    )
    rec2_hit = replace(
        rec2,
        inputs=(
            rec2.inputs[0],
            replace(rec2.inputs[1], result=hit_bars),
            rec2.inputs[2],
            rec2.inputs[3],
            rec2.inputs[4],
        ),
    )
    svc.observe_record(rec2_hit, recorded_at=t2 + timedelta(seconds=10))
    feed2 = svc.build_momentum_feed(days=14, now=t2 + timedelta(minutes=1))
    assert feed2["summary"]["active_count"] == 0
    assert feed2["summary"]["target_reached"] == 1
    assert feed2["summary"]["cumulative_net_r"] > 1.3
    assert feed2["resolved"][0]["status"] == "TARGET_REACHED"

    # Scan 3 (T0 + 8h): enroll BBBUSDT, then Scan 4 (T0 + 10h) touches BOTH stop and target in same 1h bar -> conservative STOP_BREACHED!
    t3 = AT + timedelta(hours=8)
    rec3 = _record(t3, "BBBUSDT")
    svc.observe_record(rec3, recorded_at=t3 + timedelta(seconds=10))
    feed3 = svc.build_momentum_feed(days=14, now=t3 + timedelta(minutes=1))
    assert feed3["summary"]["active_count"] == 1
    b_stop = D(str(feed3["active"][0]["stop_price"]))
    b_target = D(str(feed3["active"][0]["target_price"]))

    t4 = AT + timedelta(hours=10)
    rec4 = _record(t4, "BBBUSDT")
    tie_bars = list(rec4.inputs[1].result)
    tie_bars[-1] = replace(
        tie_bars[-1],
        open=D("105.0"),
        high=b_target + D("2.0"),
        low=b_stop - D("1.0"),
        close=b_target + D("1.0"),
    )
    rec4_tie = replace(
        rec4,
        inputs=(
            rec4.inputs[0],
            replace(rec4.inputs[1], result=tie_bars),
            rec4.inputs[2],
            rec4.inputs[3],
            rec4.inputs[4],
        ),
    )
    svc.observe_record(rec4_tie, recorded_at=t4 + timedelta(seconds=10))
    feed4 = svc.build_momentum_feed(days=14, now=t4 + timedelta(minutes=1))
    assert feed4["summary"]["active_count"] == 0
    assert feed4["summary"]["stop_breached"] == 1
    assert feed4["resolved"][0]["symbol"] == "BBBUSDT"
    assert feed4["resolved"][0]["status"] == "STOP_BREACHED"
    assert feed4["resolved"][0]["realized_net_r"] < -1.0

    # Scan 5 (T0 + 16h): enroll CCCUSDT, then Scan 6 (T0 + 41h, >24h later, flat inside bracket) resolves EXPIRED_24H cleanly!
    t5 = AT + timedelta(hours=16)
    rec5 = _record(t5, "CCCUSDT")
    svc.observe_record(rec5, recorded_at=t5 + timedelta(seconds=10))
    t6 = AT + timedelta(hours=41)
    rec6 = _record(t6, "CCCUSDT")
    flat_bars = [
        replace(b, open=D("105.5"), high=D("107.0"), low=D("104.0"), close=D("106.5"))
        for b in rec6.inputs[1].result
    ]
    rec6_flat = replace(
        rec6,
        inputs=(
            rec6.inputs[0],
            replace(rec6.inputs[1], result=flat_bars),
            rec6.inputs[2],
            rec6.inputs[3],
            rec6.inputs[4],
        ),
    )
    svc.observe_record(rec6_flat, recorded_at=t6 + timedelta(seconds=10))
    feed6 = svc.build_momentum_feed(days=14, now=t6 + timedelta(minutes=1))
    assert feed6["summary"]["expired_24h"] == 1
    assert any(ep["symbol"] == "CCCUSDT" and ep["status"] == "EXPIRED_24H" for ep in feed6["resolved"])

    # Verify public /api/screener/st2-momentum endpoint handler works cleanly off-thread
    prev_svc = portal_mod._st2_shadow_service
    try:
        portal_mod._st2_shadow_service = svc
        body = asyncio.run(portal_mod.get_st2_momentum(days=30, limit=20))
        assert body["schema_version"] == "atlas-st2-momentum-v1"
        assert body["separate_from_core_radar"] is True
        assert body["summary"]["target_reached"] == 1
        assert body["summary"]["stop_breached"] == 1
        assert body["summary"]["expired_24h"] == 1
    finally:
        portal_mod._st2_shadow_service = prev_svc


def _wide_uptrend_4h_candles(at: datetime, count: int = 200) -> list[Candle]:
    """Build 4H candles with a clean macro uptrend (EMA20 > EMA50 >= EMA200) and bw ~0.32 (>0.22, <=0.55)."""
    interval = timedelta(hours=4)
    end = at.replace(hour=at.hour - at.hour % 4, minute=0, second=0, microsecond=0)
    result: list[Candle] = []
    for index in range(count):
        opened = end - (count - index) * interval
        if index < count - 20:
            close = D("70") + D("0.05") * index
        else:
            step = index - (count - 20)
            close = D("80") + D("1.30") * step  # ramps 80 -> 104.7, bw ~0.31 > 0.22, close > EMA20 > EMA50 > EMA200
        result.append(
            Candle(
                opened,
                opened + interval - timedelta(milliseconds=1),
                close,
                close + D("1.5"),
                close - D("1.5"),
                close,
                D("100"),
                D("10000"),
            )
        )
    return result


def test_bw055_challenger_arm_runs_isolated_in_shadow_and_persists_3_arm_performance(tmp_path: Path) -> None:
    """`rs6_bw055` catches liquid stair-step macro uptrends (`bw in (0.22, 0.55]`) in shadow without
    altering baseline `rotation`/`rs6` alerts or public `build_momentum_feed`."""
    from algotrader.application.ranked_st2_shadow_service import RankedST2ShadowService

    base_rec = _record(AT, "FRAXUSDT")
    wide_4h = _wide_uptrend_4h_candles(AT, count=200)
    wide_rec = replace(
        base_rec,
        inputs=(
            base_rec.inputs[0],
            base_rec.inputs[1],
            replace(base_rec.inputs[2], result=wide_4h),
            base_rec.inputs[3],
            base_rec.inputs[4],
        ),
    )

    obs = RankedST2Observer()
    report = obs.observe(wide_rec)
    assert report["eligible_count"] == 0
    assert report["bw055_eligible_count"] == 1
    assert report["alerts"] == {}
    assert report["symbol_decisions"]["FRAXUSDT"] == "compression_missing"
    assert "rs6_bw055" in report["challenger_alerts"]
    ch = report["challenger_alerts"]["rs6_bw055"]
    assert ch["symbol"] == "FRAXUSDT"
    assert D(ch["modeled_net_rr_at_ask"]) >= D("1.25")

    svc = RankedST2ShadowService(tmp_path / "state.sqlite3")
    saved = svc.observe_record(wide_rec, recorded_at=AT + timedelta(seconds=35))
    assert saved is not None
    assert saved["bw055_divergent_slot"] is True
    assert saved["quote_book_by_arm"]["rs6_bw055"]["ask"] == "105.55"

    # Restart safety: next scan in same 8h slot must NOT re-fire rs6_bw055!
    rec_same_slot = replace(
        _record(AT + timedelta(hours=1), "STRKUSDT"),
        inputs=(
            _record(AT + timedelta(hours=1), "STRKUSDT").inputs[0],
            _record(AT + timedelta(hours=1), "STRKUSDT").inputs[1],
            replace(_record(AT + timedelta(hours=1), "STRKUSDT").inputs[2], result=_wide_uptrend_4h_candles(AT + timedelta(hours=1), 200)),
            _record(AT + timedelta(hours=1), "STRKUSDT").inputs[3],
            _record(AT + timedelta(hours=1), "STRKUSDT").inputs[4],
        ),
    )
    saved2 = svc.observe_record(rec_same_slot, recorded_at=AT + timedelta(hours=1, seconds=35))
    assert saved2 is not None
    assert saved2["challenger_alerts"] == {}

    # Summary reports 3 arms and build_momentum_feed stays strictly on baseline rs6!
    summ = svc.build_summary(days=14, now=AT + timedelta(hours=2))
    assert summ["alerts_by_arm"] == {"rs6": 0, "rotation": 0, "rs6_bw055": 1}
    assert summ["bw055_divergent_slots"] == 1
    assert summ["arm_performance"]["rs6_bw055"]["total"] == 1
    assert summ["arm_performance"]["rs6"]["total"] == 0
    feed = svc.build_momentum_feed(days=14, now=AT + timedelta(hours=2))
    assert feed["summary"]["active_count"] == 0


def test_bw055_rejects_short_history_young_coins_below_200_4h_bars() -> None:
    """`rs6_bw055` must fail closed when fewer than 200 closed 4H bars exist so `ema200_4h`
    cannot collapse into `ema50_4h` on newly listed perpetuals."""
    base_rec = _record(AT, "NEWCOINUSDT")
    short_wide_4h = _wide_uptrend_4h_candles(AT, count=60)
    short_rec = replace(
        base_rec,
        inputs=(
            base_rec.inputs[0],
            base_rec.inputs[1],
            replace(base_rec.inputs[2], result=short_wide_4h),
            base_rec.inputs[3],
            base_rec.inputs[4],
        ),
    )
    report = RankedST2Observer().observe(short_rec)
    assert report["eligible_count"] == 0
    assert report["bw055_eligible_count"] == 0
    assert report["challenger_alerts"] == {}


def test_bw055_burns_slot_symmetrically_with_baseline_when_pool_in_cooldown() -> None:
    """When all eligible symbols in an 8h slot are in 48h cooldown, `rs6_bw055` must burn the
    slot symmetrically with baseline `rs6`/`rotation` instead of staying armed for later hours."""
    obs = RankedST2Observer()
    first = obs.observe(_record(AT, "AAAUSDT"))
    assert first["alerts"]["rs6"]["symbol"] == "AAAUSDT"
    assert first["challenger_alerts"]["rs6_bw055"]["symbol"] == "AAAUSDT"

    # Next 8h slot (AT + 8h): only AAAUSDT is eligible, blocked by 48h cooldown in all arms
    cooldown_slot = obs.observe(_record(AT + timedelta(hours=8), "AAAUSDT"))
    assert cooldown_slot["alerts"] == {}
    assert cooldown_slot["challenger_alerts"] == {}

    # One hour later in the SAME 8h slot (AT + 9h): fresh BBBUSDT arrives; both baseline and
    # rs6_bw055 must treat the slot as already consumed for strict paired-slot symmetry.
    later_same_slot = obs.observe(_record(AT + timedelta(hours=9), "BBBUSDT"))
    assert later_same_slot["alerts"] == {}
    assert later_same_slot["challenger_alerts"] == {}


def test_base_v3_receipts_control_isolation_and_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from algotrader.application.ranked_st2_observer import BASE_V3_ARMS
    from algotrader.application.ranked_st2_shadow_service import RankedST2ShadowService
    from algotrader.config import Settings

    def deny_network(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Base-v3 attempted a network call")

    monkeypatch.setattr(socket, "socket", deny_network)
    monkeypatch.delenv("ATLAS_ST2_V3_SHADOW_ENABLED", raising=False)
    assert not Settings(_env_file=None).st2_v3_shadow_enabled
    monkeypatch.setenv("ATLAS_ST2_V3_SHADOW_ENABLED", "true")
    assert Settings(_env_file=None).st2_v3_shadow_enabled
    archive = LocalScanArchive(tmp_path / "scans")
    rec = _record(AT)
    rec = replace(rec, decisions=(*rec.decisions, {
        "stage": "liquidity", "symbol": "QUIETUSDT", "reason": "below_floor",
    }))
    archive.write_scan(rec)
    old = RankedST2ShadowService(tmp_path / "old.db")
    new = RankedST2ShadowService(tmp_path / "v3.db", base_v3_enabled=True)
    old_saved = old.observe_archived_scan(archive.root, rec.scan_id, recorded_at=AT + timedelta(minutes=1))
    new_saved = new.observe_archived_scan(archive.root, rec.scan_id, recorded_at=AT + timedelta(minutes=1))
    assert old_saved is not None and new_saved is not None
    assert old_saved["base_v3"] is None
    assert old_saved["alerts"] == new_saved["alerts"]
    assert old_saved["challenger_alerts"] == new_saved["challenger_alerts"]
    assert set(new_saved["base_v3"]["alerts"]) == set(BASE_V3_ARMS)
    assert new_saved["base_v3"]["available_count"] == 1
    assert new_saved["market_breadth"] == {"positive_24h": 1, "measured": 1}
    receipt = new.read_receipt(rec.scan_id)
    assert receipt is not None
    assert receipt["receipt_coverage"]["symbol_coverage"]["QUIETUSDT"]["liquidity"] == "below_floor"
    at = AT + timedelta(hours=2)
    assert old.build_momentum_feed(now=at) == new.build_momentum_feed(now=at)

    restored = RankedST2ShadowService(tmp_path / "v3.db", base_v3_enabled=True)
    assert restored.observe_record(rec) is None
    assert restored.observe_record(_record(AT + timedelta(hours=1)))["base_v3"]["status"] == "slot_consumed"
    assert restored.observe_record(_record(AT + timedelta(hours=8)))["base_v3"]["status"] == "cooldown"
    assert restored.observe_record(_record(AT + timedelta(hours=48)))["base_v3"]["status"] == "paired"


def test_research_grader_keeps_market_cross_and_path_barriers_separate(tmp_path: Path) -> None:
    from algotrader.application.ranked_st2_observer import BASE_V3_ARMS
    from algotrader.application.ranked_st2_shadow_service import RankedST2ShadowService

    service = RankedST2ShadowService(tmp_path / "phase1.db", base_v3_enabled=True)
    first = _record(AT)
    service.observe_record(first, recorded_at=AT + timedelta(minutes=1))
    later = _record(AT + timedelta(hours=2))
    bars = _candles(AT + timedelta(hours=2), 1, 2)
    bars = [
        replace(bars[0], open=D(105), low=D(104), high=D(106), close=D(105)),
        replace(bars[1], open=D(105), low=D(99), high=D(140), close=D(130)),
    ]
    quote = replace(later.inputs[0].result[0], price_change_pct_24h=D(32))
    later = replace(later, inputs=(
        replace(later.inputs[0], result=[quote]),
        replace(later.inputs[1], result=bars),
        *later.inputs[2:],
    ))
    service.observe_record(later, recorded_at=later.completed_at)
    summary = service.build_summary(now=later.completed_at)["research_paths"]
    for arm in BASE_V3_ARMS:
        assert summary["by_arm"][arm]["market_plus30"] == {"observed_after_signal": 1}
        assert summary["by_arm"][arm]["plus30_before_stop"] == {"unknown_barrier_order": 1}
        assert summary["by_arm"][arm]["exits"]["fixed_15r"]["statuses"] == {"stop_first": 1}
        assert summary["by_arm"][arm]["exits"]["split_trail12"]["statuses"] == {"stop_first": 1}
    assert summary["base_v3_paired_exits"]["fixed_15r"]["50bps"] == {
        "measured_pairs": 1, "ranked_minus_rotation_r": 0.0,
    }
    receipt = service.read_receipt(later.scan_id)
    assert receipt is not None
    assert receipt["market_plus30"]["AAAUSDT"]["return_24h_pct"] == "32"


def test_base_v3_extended_band_does_not_change_v2() -> None:
    record = _record(AT)
    hourly = record.inputs[1]
    bars = list(hourly.result)
    bars[-1] = replace(bars[-1], high=D("109.5"), close=D("109"))
    record = replace(record, inputs=(
        record.inputs[0], replace(hourly, result=bars), *record.inputs[2:],
    ))
    report = RankedST2Observer(base_v3_enabled=True).observe(record)
    assert report["symbol_decisions"] == {"AAAUSDT": "outside_return_band"}
    assert report["alerts"] == {}
    assert report["base_v3"]["status"] == "paired"
    assert report["base_v3"]["symbol_overrides"] == {"AAAUSDT": "eligible"}


def test_st2_runner_and_plus30_can_continue_after_fixed_target() -> None:
    from algotrader.domain.st2_outcomes import grade_st2_path

    bars = _candles(AT + timedelta(hours=3), 1, 3)
    bars = [
        replace(bars[0], open=D(100), low=D(99), high=D(112), close=D(111)),
        replace(bars[1], open=D(111), low=D(108), high=D(132), close=D(131)),
        replace(bars[2], open=D(127), low=D(110), high=D(128), close=D(111)),
    ]
    args = {"entered_at": AT, "as_of": AT + timedelta(hours=3), "entry": D(100), "stop": D(92)}
    fixed = grade_st2_path(bars, kind="fixed_15r", **args)
    trail = grade_st2_path(bars, kind="split_trail12", **args)
    plus30 = grade_st2_path(bars, kind="plus30", **args)
    assert fixed.status == "target_first" and fixed.net_r_50bps == D("1.4375")
    assert plus30.status == "target_first" and plus30.observed_at == bars[1].closed_at
    assert trail.status == "stop_first" and trail.net_r_50bps == D("1.6975")

    assert grade_st2_path(bars[1:], kind="plus30", **args).status == "pending"
    assert grade_st2_path(bars[1:], kind="plus30", **{
        **args, "as_of": AT + timedelta(hours=30),
    }).status == "unknown_missing_coverage"
    assert grade_st2_path(bars, kind="fixed_15r", **{
        **args, "entered_at": AT + timedelta(minutes=2),
    }).status == "unknown_boundary_touch"


def test_base_v3_relaxes_persistence_only_in_rising_btc() -> None:
    record = _record(AT)
    btc_call = record.inputs[3]
    btc = [
        replace(bar, open=price, close=price, high=price + 1, low=price - 1)
        for i, bar in enumerate(btc_call.result)
        for price in [D(100) + D("0.3") * i]
    ]
    rising = replace(record, inputs=(*record.inputs[:3], replace(btc_call, result=btc), record.inputs[4]))
    report = RankedST2Observer(base_v3_enabled=True).observe(rising)
    assert D(report["btc_ret_6h_pct"]) >= 1
    assert report["symbol_decisions"] == {"AAAUSDT": "rs6_or_ema20_not_persistent"}
    assert report["base_v3"]["status"] == "paired"


@pytest.mark.asyncio
async def test_real_archive_worker_runs_after_core_publication_and_unlocks_scout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from types import SimpleNamespace

    from algotrader.api import portal
    from algotrader.application.ranked_st2_shadow_service import RankedST2ShadowService

    rec = _record(AT)
    archive = LocalScanArchive(tmp_path / "scans")
    archive.write_scan(rec)
    service = RankedST2ShadowService(tmp_path / "state.sqlite3", base_v3_enabled=True)
    st2_done = asyncio.Event()
    entered_worker = asyncio.Event()
    release_worker = asyncio.Event()
    runtime = SimpleNamespace(settings=SimpleNamespace(research_archive_dir=archive.root))
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(portal, "_scan_execution_lock", asyncio.Lock())
    monkeypatch.setattr(portal, "_st2_shadow_task_lock", asyncio.Lock())
    monkeypatch.setattr(portal, "_get_st2_shadow_service", lambda _: service)
    published = {"opportunities": list(rec.opportunities)}

    async def publish(*_args, shadow_out, **_kwargs):
        assert portal._scan_execution_lock.locked()
        shadow_out.update(st2_scan_id=rec.scan_id, st2_runtime=runtime)
        return published

    original = service.observe_archived_scan

    def observe(*args, **kwargs):
        assert not portal._scan_execution_lock.locked()
        loop.call_soon_threadsafe(entered_worker.set)
        asyncio.run_coroutine_threadsafe(release_worker.wait(), loop).result(timeout=2)
        try:
            return original(*args, **kwargs)
        finally:
            loop.call_soon_threadsafe(st2_done.set)

    monkeypatch.setattr(service, "observe_archived_scan", observe)
    monkeypatch.setattr(portal, "_do_crypto_screen_locked", publish)
    assert await portal._do_crypto_screen() == published
    await asyncio.wait_for(entered_worker.wait(), timeout=2)

    # Scout can acquire the same scan lock while the real archive worker is active.
    async with portal._scan_execution_lock:
        assert not st2_done.is_set()
    release_worker.set()
    await asyncio.wait_for(st2_done.wait(), timeout=2)
    receipt = service.read_receipt(rec.scan_id)
    assert receipt is not None
    assert receipt["base_v3"]["status"] == "paired"


def test_st2_receipt_requires_operator_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from algotrader.api import portal
    from algotrader.application.ranked_st2_shadow_service import RankedST2ShadowService

    service = RankedST2ShadowService(tmp_path / "receipt.db")
    rec = _record(AT)
    service.observe_record(rec)
    monkeypatch.setattr(portal, "_st2_shadow_service", service)
    token = "st2-receipt-local-fixture-token-with-valid-length"
    monkeypatch.setenv("ATLAS_OPERATOR_TOKEN", token)
    app = FastAPI()
    app.include_router(portal.portal_router)
    with TestClient(app) as client:
        url = f"/api/screener/st2-shadow/receipt/{rec.scan_id}"
        assert client.get(url).status_code == 401
        headers = {"Authorization": f"Bearer {token}"}
        receipt = client.get(url, headers=headers)
        assert receipt.status_code == 200
        assert receipt.json()["receipt_coverage"]["symbol_coverage"]["AAAUSDT"]["v2"] == "eligible"
        assert client.get(f"/api/screener/st2-shadow/receipt/{uuid4()}", headers=headers).status_code == 404


def test_st2_quote_freshness_does_not_mask_ohlcv_or_derivatives_and_preserves_admission() -> None:
    """Stale >60s Stage-0 quotes must not mask OHLCV or missing-derivatives diagnostics,
    while strict 60s fresh-ask enforcement still withholds admission identically for v2 & Base-v3."""
    # Case 1: Scan takes 75s -> Stage-0 quote is 75s old at completed_at.
    # Symbol passes v2 OHLCV and has fresh derivatives, but quote is >60s stale -> still rejected!
    rec_fresh_deriv = _record(AT)
    stale_q_call = replace(
        rec_fresh_deriv.inputs[0],
        result=[replace(rec_fresh_deriv.inputs[0].result[0], observed_at=AT - timedelta(seconds=15))],
    )
    rec_stale_q = replace(
        rec_fresh_deriv,
        completed_at=AT + timedelta(seconds=75),
        inputs=(stale_q_call, *rec_fresh_deriv.inputs[1:]),
    )
    rep_stale_q = RankedST2Observer(base_v3_enabled=True).observe(rec_stale_q)
    assert rep_stale_q["symbol_decisions"] == {"AAAUSDT": "quote_missing_or_stale"}
    assert rep_stale_q["eligible_count"] == 0
    assert rep_stale_q["alerts"] == {}
    assert rep_stale_q["base_v3"]["eligible_count"] == 0
    assert rep_stale_q["base_v3"]["alerts"] == {}

    # Case 2: Stale >60s Stage-0 quote + NO Stage-2 derivatives (unprobed) + valid v2 OHLCV
    # -> reports derivatives_missing_or_stale instead of quote_missing_or_stale, zero alerts.
    rec_no_deriv = replace(rec_stale_q, inputs=rec_stale_q.inputs[:-1])
    rep_no_deriv = RankedST2Observer(base_v3_enabled=True).observe(rec_no_deriv)
    assert rep_no_deriv["symbol_decisions"] == {"AAAUSDT": "derivatives_missing_or_stale"}
    assert rep_no_deriv["eligible_count"] == 0
    assert rep_no_deriv["alerts"] == {}
    assert rep_no_deriv["base_v3"]["eligible_count"] == 0
    assert rep_no_deriv["base_v3"]["alerts"] == {}

    # Case 3: Stale >60s Stage-0 quote + NO Stage-2 derivatives + +9.0% 24h return
    # -> v2 reports outside_return_band, Base-v3 override surfaces derivatives_missing_or_stale, zero alerts!
    hourly = rec_no_deriv.inputs[1]
    bars = list(hourly.result)
    bars[-1] = replace(bars[-1], high=D("109.5"), close=D("109"))
    rec_v3_only_unprobed = replace(
        rec_no_deriv,
        inputs=(rec_no_deriv.inputs[0], replace(hourly, result=bars), *rec_no_deriv.inputs[2:]),
    )
    rep_v3_unprobed = RankedST2Observer(base_v3_enabled=True).observe(rec_v3_only_unprobed)
    assert rep_v3_unprobed["symbol_decisions"] == {"AAAUSDT": "outside_return_band"}
    assert rep_v3_unprobed["base_v3"]["symbol_overrides"] == {"AAAUSDT": "derivatives_missing_or_stale"}
    assert rep_v3_unprobed["eligible_count"] == 0
    assert rep_v3_unprobed["alerts"] == {}
    assert rep_v3_unprobed["base_v3"]["eligible_count"] == 0
    assert rep_v3_unprobed["base_v3"]["alerts"] == {}

