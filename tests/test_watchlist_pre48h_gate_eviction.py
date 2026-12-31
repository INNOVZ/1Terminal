from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from algotrader.application.auto_watchlist_service import AutoWatchlistService
from algotrader.domain.auto_watchlist import (
    AutoWatchStatus,
    _check_watchlist_structural_invalidation,
    build_auto_watch_episode,
    evaluate_auto_watch_episode,
    extract_scan_long_gate_audit,
)
from algotrader.domain.models import Candle, InstrumentId, Quote, Venue

D = Decimal
T0 = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)


def _bar(opened_at: datetime, *, o: str, h: str, low: str, c: str, hours: int = 1) -> Candle:
    return Candle(
        opened_at=opened_at,
        closed_at=opened_at + timedelta(hours=hours),
        open=D(o),
        high=D(h),
        low=D(low),
        close=D(c),
        volume=D("1000"),
        quote_volume=D("100000"),
        closed=True,
    )


def _flat_4h(price: str = "80.0") -> list[Candle]:
    return [
        _bar(T0 - timedelta(hours=4 * (60 - i)), o=price, h=price, low=price, c=price, hours=4)
        for i in range(60)
    ]


def _sample_coil(
    *,
    symbol: str = "TESTUSDT",
    setup_label: str = "VCP_COMPRESSION_LONG",
    execution_mode: str = "CEILING_BREAKOUT",
    signal_price: str = "100.0",
    entry_price: str = "99.0",
    trigger_price: str = "103.0",
    stop_price: str = "92.0",
    target_1: str = "112.0",
    poc_price: str = "99.5",
    val_price: str = "96.0",
    published_at: datetime = T0 - timedelta(hours=6),
):
    cand = {
        "symbol": symbol,
        "direction": "long",
        "setup_label": setup_label,
        "execution_mode": execution_mode,
        "score": "82.0",
        "tick_size": "0.01",
        "current_price": signal_price,
        "suggested_entry": entry_price,
        "breakout_trigger": trigger_price,
        "suggested_stop": stop_price,
        "suggested_targets": [target_1, "120.0", "130.0"],
        "poc_price": poc_price,
        "vah_price": "104.0",
        "val_price": val_price,
        "checklist": [
            {"title": "Trend Baseline", "passed": True, "status": "passed", "detail": "ok"},
            {"title": "Anti-Chasing Validated", "passed": True, "status": "passed", "detail": "ok"},
            {"title": "Value Acceptance", "passed": True, "status": "passed", "detail": "ok"},
            {"title": "Volatility Compression", "passed": True, "status": "passed", "detail": "ok"},
            {"title": "Smart Money Absorption", "passed": True, "status": "passed", "detail": "ok"},
        ],
    }
    ep = build_auto_watch_episode(cand, published_at=published_at, scan_id="scan-origin")
    assert ep is not None
    return replace(ep, status=AutoWatchStatus.WATCHLIST, origin_lane="WATCHLIST_COIL")


def test_value_area_structural_guard_evicts_hard_val_and_deep_poc_but_preserves_tight_wiggle() -> None:
    c4h = _flat_4h("80.0")
    ep = _sample_coil(poc_price="99.5", val_price="96.0", signal_price="100.0")

    # 1. Tight POC wiggle (-1.0% below POC, e.g. LDO profile): MUST survive!
    wiggle_bars = [
        _bar(T0 - timedelta(hours=2), o="99.0", h="99.2", low="98.3", c="98.5"),
        _bar(T0 - timedelta(hours=1), o="98.5", h="99.0", low="98.4", c="98.6"),
    ]
    reason, _ = _check_watchlist_structural_invalidation(
        ep,
        all_closed_1h=wiggle_bars,
        post_bars=wiggle_bars,
        effective_price=D("98.6"),
        breakout_touched=False,
        all_closed_4h=c4h,
        now=T0,
    )
    assert reason is None

    # 2. Deep POC breakdown (>2.5% below POC & <= -1.5% underwater on 2 consec 1H closes + live): EVICTED!
    deep_poc_bars = [
        _bar(T0 - timedelta(hours=2), o="98.0", h="98.2", low="96.5", c="96.8"),
        _bar(T0 - timedelta(hours=1), o="96.8", h="97.0", low="96.4", c="96.6"),
    ]
    reason_poc, chk_poc = _check_watchlist_structural_invalidation(
        ep,
        all_closed_1h=deep_poc_bars,
        post_bars=deep_poc_bars,
        effective_price=D("96.5"),
        breakout_touched=False,
        all_closed_4h=c4h,
        now=T0,
    )
    assert reason_poc == "watchlist_value_area_lost"
    val_item = next(c for c in chk_poc if c["title"] == "Value Acceptance")
    assert val_item["passed"] is False and val_item["status"] == "failed"

    # 3. Single-bar dip only (prev bar still above POC*0.975): MUST survive!
    single_dip = [
        _bar(T0 - timedelta(hours=2), o="99.0", h="99.2", low="98.0", c="98.5"),
        _bar(T0 - timedelta(hours=1), o="98.5", h="98.6", low="96.4", c="96.6"),
    ]
    reason_single, _ = _check_watchlist_structural_invalidation(
        ep,
        all_closed_1h=single_dip,
        post_bars=single_dip,
        effective_price=D("96.5"),
        breakout_touched=False,
        all_closed_4h=c4h,
        now=T0,
    )
    assert reason_single is None

    # 4. BELOW_POC_LONG_ARCHETYPE (RANGE_BOTTOM_ACCUMULATION_LONG) below POC but above VAL: survives;
    #    below VAL * 0.990 (95.04) on 2 consec closes + live: EVICTED!
    ep_rb = _sample_coil(setup_label="RANGE_BOTTOM_ACCUMULATION_LONG", poc_price="102.0", val_price="96.0")
    reason_rb_ok, _ = _check_watchlist_structural_invalidation(
        ep_rb,
        all_closed_1h=deep_poc_bars,
        post_bars=deep_poc_bars,
        effective_price=D("96.5"),
        breakout_touched=False,
        all_closed_4h=c4h,
        now=T0,
    )
    assert reason_rb_ok is None

    below_val_bars = [
        _bar(T0 - timedelta(hours=2), o="95.5", h="95.8", low="94.5", c="94.8"),
        _bar(T0 - timedelta(hours=1), o="94.8", h="95.0", low="94.4", c="94.6"),
    ]
    reason_rb_lost, _ = _check_watchlist_structural_invalidation(
        ep_rb,
        all_closed_1h=below_val_bars,
        post_bars=below_val_bars,
        effective_price=D("94.5"),
        breakout_touched=False,
        all_closed_4h=c4h,
        now=T0,
    )
    assert reason_rb_lost == "watchlist_value_area_lost"


def test_dead_coil_closes_peak_mfe_loophole_and_stale_unbroken_24h_evicts_bleeders() -> None:
    c4h = _flat_4h("80.0")

    # 1. Untriggered coil at 5h, -4.1%, with early bounce peak_mfe=2.6% (closed loophole): EVICTED!
    ep_untrig = _sample_coil(published_at=T0 - timedelta(hours=5), poc_price="90.0", val_price="85.0")
    reason_dd4, _ = _check_watchlist_structural_invalidation(
        ep_untrig,
        all_closed_1h=(),
        post_bars=(),
        effective_price=D("95.9"),
        breakout_touched=False,
        all_closed_4h=c4h,
        now=T0,
        peak_mfe_pct=D("2.60"),
    )
    assert reason_dd4 == "watchlist_dead_coil_drawdown"

    # 2. Untriggered stale coil at 19h bleeding -1.8% across 2 consec 1H closes: EVICTED!
    ep_stale18 = _sample_coil(published_at=T0 - timedelta(hours=19), poc_price="90.0", val_price="85.0")
    bars_18 = [
        _bar(T0 - timedelta(hours=2), o="98.5", h="98.7", low="98.0", c="98.2"),
        _bar(T0 - timedelta(hours=1), o="98.2", h="98.4", low="97.9", c="98.1"),
    ]
    reason_18, _ = _check_watchlist_structural_invalidation(
        ep_stale18,
        all_closed_1h=bars_18,
        post_bars=bars_18,
        effective_price=D("98.0"),
        breakout_touched=False,
        all_closed_4h=c4h,
        now=T0,
    )
    assert reason_18 == "watchlist_dead_coil_drawdown"

    # 3. Retest-touched coil at 25h that NEVER broke out and is still <= -2.5% (2 consec closes): EVICTED!
    ep_ret25 = _sample_coil(
        execution_mode="RETEST_ACCUMULATION",
        published_at=T0 - timedelta(hours=25),
        poc_price="90.0",
        val_price="85.0",
    )
    ep_ret25 = replace(ep_ret25, retest_touched=True, breakout_touched=False)
    bars_25 = [
        _bar(T0 - timedelta(hours=2), o="97.4", h="97.6", low="96.8", c="97.1"),
        _bar(T0 - timedelta(hours=1), o="97.1", h="97.3", low="96.7", c="97.0"),
    ]
    reason_25, _ = _check_watchlist_structural_invalidation(
        ep_ret25,
        all_closed_1h=bars_25,
        post_bars=bars_25,
        effective_price=D("96.8"),
        breakout_touched=False,
        retest_touched=True,
        all_closed_4h=c4h,
        now=T0,
    )
    assert reason_25 == "watchlist_stale_unbroken_coil"

    # 4. Same 25h coil if it DID touch breakout trigger: MUST NOT evict via stale_unbroken!
    reason_25_bo, _ = _check_watchlist_structural_invalidation(
        ep_ret25,
        all_closed_1h=bars_25,
        post_bars=bars_25,
        effective_price=D("96.8"),
        breakout_touched=True,
        retest_touched=True,
        all_closed_4h=c4h,
        now=T0,
    )
    assert reason_25_bo is None


def test_extract_scan_long_gate_audit_and_service_reverification(tmp_path) -> None:
    decisions = [
        # BUSDT fails L1 hard gate
        {"symbol": "BUSDT", "stage": "accumulation_gates", "reason": "failed", "enriched": True, "gates": {"L1": False, "L2": True, "L3": True, "L4": True, "L5": True, "L6": False}},
        # LDOUSDT fails ONLY soft L6 -> soft_or_neutral (never evicted!)
        {"symbol": "LDOUSDT", "stage": "accumulation_gates", "reason": "failed", "enriched": True, "gates": {"L1": True, "L2": True, "L3": True, "L4": True, "L5": True, "L6": False}},
        # ZECUSDT fails ONLY L2 (rallying) -> soft_or_neutral
        {"symbol": "ZECUSDT", "stage": "accumulation_gates", "reason": "failed", "enriched": True, "gates": {"L1": True, "L2": False, "L3": True, "L4": True, "L5": True, "L6": True}},
        # OUTUSDT hit selection_limit -> unavailable (streak untouched)
        {"symbol": "OUTUSDT", "stage": "selection", "reason": "selection_limit"},
    ]
    opps = [{"symbol": "PASSUSDT", "direction": "long"}]
    audit = extract_scan_long_gate_audit(decisions, opps)
    assert audit["PASSUSDT"]["status"] == "passed"
    assert audit["BUSDT"] == {"status": "hard_gate_failed", "reasons": ["L1"]}
    assert audit["LDOUSDT"]["status"] == "soft_or_neutral"
    assert audit["ZECUSDT"]["status"] == "soft_or_neutral"
    assert audit["OUTUSDT"]["status"] == "unavailable"

    svc = AutoWatchlistService(tmp_path / "state.sqlite3")
    t_pub = T0 - timedelta(hours=3)
    for sym in ("BUSDT", "LDOUSDT", "GREENUSDT"):
        cand = {
            "symbol": sym,
            "direction": "long",
            "setup_label": "VCP_COMPRESSION_LONG",
            "execution_mode": "RETEST_ACCUMULATION",
            "score": "80.0",
            "tick_size": "0.01",
            "current_price": "100.0",
            "suggested_entry": "99.0",
            "breakout_trigger": "103.0",
            "suggested_stop": "92.0",
            "suggested_targets": ["112.0", "120.0"],
            "poc_price": "99.0",
            "vah_price": "104.0",
            "val_price": "95.0",
            "checklist": [
                {"title": "Trend Baseline", "passed": True, "status": "passed", "detail": "ok"},
                {"title": "Anti-Chasing Validated", "passed": True, "status": "passed", "detail": "ok"},
                {"title": "Value Acceptance", "passed": True, "status": "passed", "detail": "ok"},
                {"title": "Volatility Compression", "passed": True, "status": "passed", "detail": "ok"},
                {"title": "Smart Money Absorption", "passed": True, "status": "passed", "detail": "ok"},
            ],
        }
        svc.enroll_pre_ignition_coil(cand, published_at=t_pub, scan_id="scan-0")

    def _quote(sym: str, px: str, at: datetime) -> Quote:
        p = D(px)
        return Quote(
            instrument_id=InstrumentId(venue=Venue.BINANCE_USDM, symbol=sym),
            bid=p,
            ask=p,
            last=p,
            quote_volume_24h=D("1000000"),
            observed_at=at,
        )

    audit_all = {
        "BUSDT": {"status": "hard_gate_failed", "reasons": ["L1"]},
        "LDOUSDT": {"status": "soft_or_neutral", "reasons": []},
        "GREENUSDT": {"status": "hard_gate_failed", "reasons": ["L1"]},
    }
    quotes_1 = {
        "BUSDT": _quote("BUSDT", "98.0", T0 - timedelta(hours=1)),      # -2.0% underwater
        "LDOUSDT": _quote("LDOUSDT", "98.0", T0 - timedelta(hours=1)),  # -2.0% but soft L6 only
        "GREENUSDT": _quote("GREENUSDT", "101.5", T0 - timedelta(hours=1)),  # +1.5% green -> spared!
    }

    # Scan 1: BUSDT streak -> 1 (not evicted yet); duplicate scan_id is idempotent!
    assert svc.apply_scan_gate_reverification(audit_all, scan_id="scan-1", now=T0 - timedelta(hours=1), quotes=quotes_1) == 0
    assert svc.apply_scan_gate_reverification(audit_all, scan_id="scan-1", now=T0 - timedelta(hours=1), quotes=quotes_1) == 0
    eps_after_1 = {e.symbol: e for e in svc.list_episodes(now=T0)}
    assert eps_after_1["BUSDT"].status is AutoWatchStatus.WATCHLIST
    assert eps_after_1["BUSDT"].scan_gate_fail_streak == 1

    # Scan 1b: BUSDT rotated out (unavailable) -> streak MUST remain 1!
    assert svc.apply_scan_gate_reverification(
        {"BUSDT": {"status": "unavailable", "reasons": []}},
        scan_id="scan-1b",
        now=T0 - timedelta(minutes=30),
        quotes=quotes_1,
    ) == 0
    assert {e.symbol: e for e in svc.list_episodes(now=T0)}["BUSDT"].scan_gate_fail_streak == 1

    # Scan 2: BUSDT streak -> 2 -> EVICTED before 48h! LDOUSDT (soft L6) & GREENUSDT (+1.5%) survive!
    quotes_2 = {
        "BUSDT": _quote("BUSDT", "97.9", T0),
        "LDOUSDT": _quote("LDOUSDT", "97.9", T0),
        "GREENUSDT": _quote("GREENUSDT", "101.8", T0),
    }
    evicted = svc.apply_scan_gate_reverification(audit_all, scan_id="scan-2", now=T0, quotes=quotes_2)
    assert evicted == 1
    eps_after_2 = {e.symbol: e for e in svc.list_episodes(now=T0)}
    assert eps_after_2["BUSDT"].status is AutoWatchStatus.HARD_INVALIDATED
    assert eps_after_2["BUSDT"].resolution_reason == "watchlist_scan_gate_failed:L1"
    assert eps_after_2["BUSDT"].invalidation_category == "structural"
    tb_item = next(c for c in eps_after_2["BUSDT"].checklist if c["title"] == "Trend Baseline")
    assert tb_item["passed"] is False
    assert eps_after_2["LDOUSDT"].status is AutoWatchStatus.WATCHLIST
    assert eps_after_2["GREENUSDT"].status is AutoWatchStatus.WATCHLIST
    assert eps_after_2["GREENUSDT"].scan_gate_fail_streak == 0


def test_evaluate_auto_watch_episode_evicts_on_value_area_loss_end_to_end() -> None:
    c4h = _flat_4h("80.0")
    ep = _sample_coil(
        symbol="VALLOSTUSDT",
        poc_price="99.5",
        val_price="96.0",
        stop_price="90.0",
        published_at=T0 - timedelta(hours=3),
    )
    bars = [
        _bar(T0 - timedelta(hours=3), o="100.0", h="100.2", low="97.0", c="97.2"),
        _bar(T0 - timedelta(hours=2), o="97.2", h="97.3", low="94.5", c="94.8"),
        _bar(T0 - timedelta(hours=1), o="94.8", h="94.9", low="94.3", c="94.5"),
    ]
    res = evaluate_auto_watch_episode(
        ep,
        candles=bars,
        candles_4h=c4h,
        live_price=D("94.4"),
        live_observed_at=T0,
        now=T0,
    )
    assert res.status is AutoWatchStatus.HARD_INVALIDATED
    assert res.resolution_reason == "watchlist_value_area_lost"
    assert res.invalidation_category == "structural"

