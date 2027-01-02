from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from algotrader.application.ranked_st2_shadow_service import RankedST2ShadowService
from algotrader.application.st2_entry_shadow import check_entry
from algotrader.domain.models import Candle
from algotrader.domain.st2_entry import BAR, EntryBook, confirmation, entry_status, first_check
from tests.test_ranked_st2_observer import AT, D, _candles, _record


def bar(minutes: int, close: str = "106", *, low: str = "105", high: str = "107") -> Candle:
    started = AT + timedelta(minutes=minutes)
    return Candle(started, started + BAR - timedelta(milliseconds=1), D("106"), D(high), D(low),
                  D(close), D(1))


def test_confirmation_requires_closed_post_signal_bar_and_preserves_barriers() -> None:
    signal = AT + timedelta(seconds=30)
    due = first_check(signal)
    assert due == AT + timedelta(minutes=30)
    policy = dict(signal_at=signal, boundary=due, level=D("105.55"), stop=D(100), target=D(115))
    assert confirmation([bar(0)], **policy) == "unknown_candle_coverage"
    assert confirmation([bar(0), replace(bar(15), closed=False)], **policy) == "unknown_candle_coverage"
    assert confirmation([bar(0, low="99"), bar(15)], **policy) == "unknown_signal_bar_touch"
    assert confirmation([bar(0), bar(15, low="99")], **policy) == "no_fill_stop_breached"
    assert confirmation([bar(0), bar(15, high="115")], **policy) == "no_fill_target_already_reached"
    assert confirmation([bar(0), bar(15), replace(bar(30, high="116"), closed=False)], **policy
                        ) == "no_fill_target_already_reached"
    assert confirmation([bar(0), bar(15, close="105.50")], **policy) == "waiting"
    assert confirmation([bar(0), bar(15)], **policy) == "confirmed"
    assert confirmation([bar(0), bar(15, close="105.50"), bar(30, close="105.50")],
                        **{**policy, "boundary": AT + timedelta(minutes=45)}) == "waiting"
    assert confirmation([bar(i, close="105.50") for i in (0, 15, 30, 45)],
                        **{**policy, "boundary": AT + timedelta(hours=1)}) == "no_fill_no_confirmation"


def test_entry_freshness_spread_and_remaining_risk_reward() -> None:
    now = AT + timedelta(minutes=30, seconds=26)
    gates = dict(after=AT + timedelta(minutes=30), received_at=now, deadline=now + timedelta(seconds=90),
                 stop=D(100), target=D(115))
    assert entry_status(EntryBook(D("105.95"), D(106), now), **gates) == "filled"
    assert entry_status(EntryBook(D("105.95"), D(106), now - timedelta(seconds=11)), **gates) == "unknown_book"
    assert entry_status(EntryBook(D("104"), D(106), now), **gates) == "no_fill_spread"
    assert entry_status(EntryBook(D("109.95"), D(110), now), **gates) == "no_fill_remaining_rr"


class Market:
    def __init__(self, now, ask="105.55"):
        self.now = now
        self.ask = D(ask)
        self.calls = []

    async def st2_entry_candles(self, symbol):
        self.calls.append(("candles", symbol))
        return [bar(0), bar(15)]

    async def st2_entry_book(self, symbol):
        self.calls.append(("book", symbol))
        return EntryBook(self.ask - D("0.05"), self.ask, self.now)


@pytest.mark.parametrize("ask,expected", [("105.55", "filled"), ("110", "no_fill_remaining_rr")])
async def test_persistent_paired_entry_grading_and_no_fill_denominator(tmp_path: Path, ask, expected) -> None:
    record = _record(AT)
    off = RankedST2ShadowService(tmp_path / "off.db", base_v3_enabled=True)
    db = tmp_path / "on.db"
    on = RankedST2ShadowService(db, base_v3_enabled=True, entry_shadow_enabled=True)
    assert off.observe_record(record, recorded_at=record.completed_at) == on.observe_record(
        record, recorded_at=record.completed_at,
    )
    now = AT + timedelta(minutes=30, seconds=26)
    assert off.claim_entry_check(now) is None
    assert on.claim_entry_check(AT + timedelta(minutes=16)) is None
    on = RankedST2ShadowService(db, base_v3_enabled=True, entry_shadow_enabled=True)
    row = on.claim_entry_check(now)
    assert row is not None and row["scan_id"] == record.scan_id
    assert on.claim_entry_check(now) is None
    market = Market(now, ask)
    result = await check_entry(row, market, lambda: now, lambda: True)
    assert result and result["status"] == expected
    assert market.calls == [("candles", "AAAUSDT"), ("book", "AAAUSDT")]
    on.save_entry_check(row, result)

    subsequent = _record(AT + timedelta(hours=2))
    raw = _candles(AT + timedelta(hours=2), 1, 2)
    bars = [replace(raw[0], open=D(106), low=D(105), high=D(107), close=D(106)),
            replace(raw[1], open=D(106), low=D(105), high=D(140), close=D(138))]
    subsequent = replace(subsequent, inputs=(
        subsequent.inputs[0], replace(subsequent.inputs[1], result=bars), *subsequent.inputs[2:],
    ))
    off.observe_record(subsequent, recorded_at=subsequent.completed_at)
    on.observe_record(subsequent, recorded_at=subsequent.completed_at)
    summary = on.build_summary(now=subsequent.completed_at)["entry_shadow"]
    assert summary["original_alerts"] == 1
    assert summary["statuses"] == {expected: 1}
    pair = summary["paired"]["fixed_15r"]["50bps"]
    assert pair["comparable_alerts"] == 1 and pair["control_positive"] == 1
    assert pair["confirmation_positive"] == (1 if expected == "filled" else 0)
    if expected == "filled":
        assert pair["delta_net_r_per_alert"] == 0
    else:
        assert pair["confirmation_measured_entries"] == 0
        assert pair["confirmation_net_r_per_alert"] == 0
    assert off.build_momentum_feed(now=subsequent.completed_at) == on.build_momentum_feed(now=subsequent.completed_at)


def test_interrupted_check_fails_closed_after_restart(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    svc = RankedST2ShadowService(db, base_v3_enabled=True, entry_shadow_enabled=True)
    record = _record(AT)
    svc.observe_record(record, recorded_at=record.completed_at)
    assert svc.claim_entry_check(AT + timedelta(minutes=31)) is not None
    svc = RankedST2ShadowService(db, base_v3_enabled=True, entry_shadow_enabled=True)
    now = AT + timedelta(minutes=33)
    assert svc.claim_entry_check(now) is None
    result = svc.build_summary(now=now)["entry_shadow"]
    assert result["statuses"] == {"unknown_missed_check": 1}
    assert result["paired"]["fixed_15r"]["50bps"]["comparable_alerts"] == 0


async def test_optional_binance_requests_are_public_and_never_retried():
    import httpx

    from algotrader.adapters.binance.client import BinanceHttpClient
    from algotrader.adapters.binance.futures import BinanceUsdmAdapter
    from algotrader.domain.errors import RateLimitError

    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert request.method == "GET" and request.url.params["symbol"] == "AAAUSDT"
        assert "X-MBX-APIKEY" not in request.headers
        if request.url.path.endswith("/klines"):
            assert request.url.params["interval"] == "15m"
            assert request.url.params["limit"] == "8"
            return httpx.Response(429, headers={"x-mbx-used-weight-1m": "1700", "Retry-After": "120"})
        return httpx.Response(200, json={
            "symbol": "AAAUSDT", "bidPrice": "105.54", "askPrice": "105.55",
            "time": int(AT.timestamp() * 1000),
        }, headers={"x-mbx-used-weight-1m": "1"})

    client = BinanceHttpClient("https://fapi.binance.com", transport=httpx.MockTransport(respond))
    try:
        adapter = BinanceUsdmAdapter(client)
        with pytest.raises(RateLimitError):
            await adapter.st2_entry_candles("AAAUSDT")
        assert await adapter.st2_entry_book("AAAUSDT") == EntryBook(D("105.54"), D("105.55"), AT)
        assert client.used_weight_1m == 1700
        assert calls == ["/fapi/v1/klines", "/fapi/v1/ticker/bookTicker"]
    finally:
        await client.close()


async def test_background_tick_yields_to_scan_lock_and_weight(monkeypatch: pytest.MonkeyPatch):
    import asyncio
    from types import SimpleNamespace

    from algotrader.api import portal

    runtime = SimpleNamespace(clients=[SimpleNamespace(used_weight_1m=1800)])

    def forbid(_runtime):
        pytest.fail("busy Core or Scout must take precedence over ST2 collection")

    lock = asyncio.Lock()
    monkeypatch.setattr(portal, "_scan_execution_lock", lock)
    monkeypatch.setattr(portal, "_get_st2_shadow_service", forbid)
    await portal._st2_entry_tick(runtime)
    runtime.clients[0].used_weight_1m = 0
    async with lock:
        await portal._st2_entry_tick(runtime)


def test_entry_floor_allows_confirmation_between_v1_and_v2_caps() -> None:
    from algotrader.domain.st2_entry import LEGACY_POLICY, POLICY

    now = AT + timedelta(minutes=31)
    gates = dict(after=AT + timedelta(minutes=30), received_at=now, deadline=now,
                 stop=D(100), target=D(115))
    book = EntryBook(D("106.65"), D("106.70"), now)
    assert entry_status(book, **gates, policy=LEGACY_POLICY) == "no_fill_remaining_rr"
    assert entry_status(book, **gates, policy=POLICY) == "filled"
    # At this ask and stop, 109.04 is exactly 1.00R after the 50 bps assumption.
    boundary = EntryBook(D("103.95"), D("104"), now)
    assert entry_status(boundary, **{**gates, "target": D("109.04")}, policy=POLICY) == "filled"
    assert entry_status(boundary, **{**gates, "target": D("109.0399")}, policy=POLICY) == "no_fill_remaining_rr"


async def test_legacy_pending_receipt_keeps_v1_floor_and_separate_summary(tmp_path: Path) -> None:
    import sqlite3

    from algotrader.domain.st2_entry import LEGACY_POLICY, POLICY

    db = tmp_path / "state.db"
    svc = RankedST2ShadowService(db, base_v3_enabled=True, entry_shadow_enabled=True)
    old = _record(AT)
    svc.observe_record(old, recorded_at=old.completed_at)
    # A receipt written by v1 had no explicit policy.
    conn = sqlite3.connect(db)
    try:
        with conn:
            conn.execute("UPDATE atlas_st2_entry_shadow SET evidence_json = '{}' WHERE scan_id = ?", (old.scan_id,))
    finally:
        conn.close()

    at = AT + timedelta(minutes=31)
    receipt = svc.claim_entry_check(at)
    assert receipt is not None
    legacy_result = await check_entry(receipt, Market(at, "106.3"), lambda: at, lambda: True)
    assert legacy_result is not None and legacy_result["status"] == "no_fill_remaining_rr"
    svc.save_entry_check(receipt, legacy_result)

    new = _record(AT + timedelta(hours=8), "BBBUSDT")
    svc.observe_record(new, recorded_at=new.completed_at)
    summary = svc.build_summary(now=new.completed_at)["entry_shadow"]
    assert summary["policy"] == POLICY
    assert summary["remaining_rr_floor_50bps"] == "1.00"
    assert summary["original_alerts"] == 1
    assert summary["statuses"] == {"waiting": 1}
    assert summary["legacy"]["policy"] == LEGACY_POLICY
    assert summary["legacy"]["statuses"] == {"no_fill_remaining_rr": 1}
    assert summary["legacy"]["recent"][0]["evidence"]["remaining_rr_floor_50bps"] == "1.20"
