from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from algotrader.api import portal
from algotrader.api.portal_app import create_app
from algotrader.application.auto_watchlist_service import AutoWatchlistService
from algotrader.config import Settings
from algotrader.domain.auto_watchlist import (
    AutoWatchStatus,
    build_auto_watch_episode,
    classify_radar_eviction,
    evaluate_auto_watch_episode,
    grade_invalidation_followthrough,
)
from algotrader.domain.models import Candle, Quote, Venue
from tests.conftest import make_instrument

T0 = datetime(2026, 11, 23, 8, 0, tzinfo=UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_state", "reason", "expected_status"),
    [
        ("INVALIDATED", "radar_gates_degraded", AutoWatchStatus.WATCHLIST),
        ("STOP_HIT", "stop_loss_breached", AutoWatchStatus.STOP_BREACHED),
    ],
)
async def test_refresh_preserves_scan_transition_during_market_fetch(
    tmp_path: Path, event_state: str, reason: str, expected_status: AutoWatchStatus,
) -> None:
    service = AutoWatchlistService(tmp_path / "watchlist.sqlite3")
    candidate = _sample_candidate()
    service.sync_from_scan(published_opportunities=[candidate], radar_events=[], now=T0)
    instrument = make_instrument(symbol=candidate["symbol"], venue=Venue.BINANCE_USDM)
    refresh_at = T0 + timedelta(hours=1)
    scan_at = refresh_at + timedelta(seconds=2)
    fetch_started = asyncio.Event()
    allow_fetch = asyncio.Event()

    async def paused_quotes(_instruments):
        fetch_started.set()
        await allow_fetch.wait()
        return []

    market = SimpleNamespace(quotes=paused_quotes, candles=AsyncMock(return_value=[]))
    refresh = asyncio.create_task(service.refresh_and_evaluate(market, [instrument], now=refresh_at))
    try:
        await asyncio.wait_for(fetch_started.wait(), timeout=2)
        event = {
            "symbol": candidate["symbol"],
            "state": event_state,
            "retained": False,
            "reason": reason,
            "candidate": {
                **candidate,
                "checklist": _five_gate_checklist(failed_titles={"Smart Money Absorption"}),
                "radar_metrics": {"taker_buy_sell_ratio": "0.88"},
            },
        }
        service.sync_from_scan(published_opportunities=[], radar_events=[event], now=scan_at)
        [committed] = service.list_episodes(now=scan_at)
        assert committed.status is expected_status
        assert committed.eviction_reason == reason
    finally:
        allow_fetch.set()
        await refresh

    assert service.list_episodes(now=scan_at) == [committed]


@pytest.mark.asyncio
async def test_post_t1_refresh_preserves_newer_continuation_during_market_fetch(tmp_path: Path) -> None:
    db_path = tmp_path / "watchlist.sqlite3"
    service = AutoWatchlistService(db_path)
    other_service = AutoWatchlistService(db_path)
    candidate = _sample_candidate()
    instrument = make_instrument(symbol=candidate["symbol"], venue=Venue.BINANCE_USDM)
    resolved_at = T0 + timedelta(hours=1)
    older_time = resolved_at + timedelta(minutes=5)
    newer_time = older_time + timedelta(minutes=1)
    service.sync_from_scan(published_opportunities=[candidate], radar_events=[], now=T0)
    service.sync_from_scan(
        published_opportunities=[],
        radar_events=[{
            "symbol": candidate["symbol"], "state": "COMPLETED_TARGET", "retained": False,
            "reason": "target_reached", "candidate": candidate,
        }],
        now=resolved_at,
    )
    [resolved] = service.list_episodes(now=resolved_at)
    assert resolved.status is AutoWatchStatus.TARGET_REACHED

    fetch_started = asyncio.Event()
    allow_fetch = asyncio.Event()

    def quote(price: str, observed_at: datetime) -> Quote:
        mid = Decimal(price)
        return Quote(instrument.id, mid - Decimal("0.1"), mid + Decimal("0.1"), mid, Decimal("10000"), observed_at)

    async def paused_quotes(_instruments):
        fetch_started.set()
        await allow_fetch.wait()
        return [quote("115", older_time)]

    older_market = SimpleNamespace(quotes=paused_quotes, candles=AsyncMock(return_value=[]))
    newer_market = SimpleNamespace(
        quotes=AsyncMock(return_value=[quote("130", newer_time)]),
        candles=AsyncMock(return_value=[]),
    )
    refresh = asyncio.create_task(service.refresh_and_evaluate(older_market, [instrument], now=older_time))
    try:
        await asyncio.wait_for(fetch_started.wait(), timeout=2)
        [committed] = await other_service.refresh_and_evaluate(newer_market, [instrument], now=newer_time)
        assert committed.post_t1_continuation is not None
        assert committed.post_t1_continuation["t2_reached"] is True
        assert committed.post_t1_continuation["observed_through"] == newer_time.isoformat()
    finally:
        allow_fetch.set()
        await refresh

    assert service.list_episodes(now=newer_time) == [committed]


def _make_candle(
    opened_at: datetime,
    *,
    o: str = "100",
    h: str = "101",
    low: str = "99",
    c: str = "100",
    closed: bool = True,
) -> Candle:
    return Candle(
        opened_at=opened_at,
        closed_at=opened_at + timedelta(hours=1),
        open=Decimal(o),
        high=Decimal(h),
        low=Decimal(low),
        close=Decimal(c),
        volume=Decimal("1000"),
        closed=closed,
    )


def _five_gate_checklist(*, failed_titles: set[str] | None = None, unknown_titles: set[str] | None = None) -> list[dict]:
    failed = failed_titles or set()
    unknown = unknown_titles or set()
    titles = (
        "Trend Baseline",
        "Anti-Chasing Validated",
        "Value Acceptance",
        "Volatility Compression",
        "Smart Money Absorption",
    )
    out = []
    for title in titles:
        if title in unknown:
            out.append({"title": title, "passed": False, "status": "unknown", "detail": "Unavailable"})
        elif title in failed:
            out.append({"title": title, "passed": False, "status": "failed", "detail": f"{title} weakened"})
        else:
            out.append({"title": title, "passed": True, "status": "passed", "detail": f"{title} intact"})
    return out


def _sample_candidate(
    symbol: str = "USUALUSDT",
    *,
    direction: str = "long",
    execution_mode: str = "RETEST_ACCUMULATION",
    setup_label: str = "VCP_COMPRESSION_LONG",
    published_at: datetime = T0,
    signal_price: str = "100",
    entry: str = "98",
    trigger: str = "104",
    stop: str = "92",
    t1: str = "112",
    episode_id: str | None = None,
    gates_passed: int = 5,
) -> dict:
    failed = set() if gates_passed == 5 else {"Smart Money Absorption"}
    return {
        "symbol": symbol,
        "direction": direction,
        "setup_label": setup_label,
        "execution_mode": execution_mode,
        "score": "88.5",
        "tick_size": "0.01",
        "current_price": signal_price,
        "suggested_entry": entry,
        "breakout_trigger": trigger,
        "suggested_stop": stop,
        "suggested_targets": [t1, "125" if direction == "long" else "75"],
        "poc_price": "99",
        "vah_price": "105",
        "val_price": "95",
        "evaluated_at": published_at.isoformat(),
        "first_seen_at": published_at.isoformat(),
        "radar_status_label": "FRESH COIL",
        "checklist": _five_gate_checklist(failed_titles=failed),
        "radar_signal": {
            "version": 1,
            "episode_id": episode_id or f"ep-{symbol}-{int(published_at.timestamp())}",
            "published_at": published_at.isoformat(),
            "price": signal_price,
            "quote_observed_at": published_at.isoformat(),
        },
    }


def test_only_verified_five_of_five_candidates_enroll_in_on_radar_state():
    bad = _sample_candidate(gates_passed=4)
    assert build_auto_watch_episode(bad) is None
    good = _sample_candidate(gates_passed=5)
    ep = build_auto_watch_episode(good)
    assert ep is not None
    assert ep.status is AutoWatchStatus.ON_RADAR
    assert not ep.is_watchlist  # Never duplicated in Watchlist while ON_RADAR
    assert ep.expires_at == T0 + timedelta(hours=48)
    assert ep.signal_price == Decimal("100")


def test_classify_radar_eviction_separates_soft_flow_dip_from_hard_invalidation():
    ep = build_auto_watch_episode(_sample_candidate(symbol="HMSTRUSDT"))
    assert ep is not None

    # 1. Soft flow dip (HMSTRUSDT pattern: 4/4 structure intact, taker 0.9016, +20.6% 7d OI) -> WATCHLIST
    soft_event = {
        "symbol": "HMSTRUSDT",
        "state": "INVALIDATED",
        "retained": False,
        "reason": "radar_gates_degraded",
        "candidate": {
            "current_price": "101",
            "checklist": _five_gate_checklist(failed_titles={"Smart Money Absorption"}),
            "radar_metrics": {
                "taker_buy_sell_ratio": "0.9016",
                "oi_change_7d_pct": "+20.60%",
                "oi_change_1h_pct": "-0.43%",
                "funding_rate_bps": "+0.50 bps",
                "volume_contraction_ratio": "1.42",
            },
        },
    }
    status, _, summary, cl = classify_radar_eviction(ep, event=soft_event, now=T0 + timedelta(hours=1))
    assert status is AutoWatchStatus.WATCHLIST
    assert summary is not None and "Taker 0.90" in summary and "+20.6%" in summary
    assert sum(1 for c in cl if c["passed"]) == 4  # Honest 4/5 checklist preserved

    # 2. Severe seller dump (taker 0.65 < 0.78) -> HARD_INVALIDATED (must NOT enter Watchlist)
    dump_event = {
        **soft_event,
        "candidate": {
            **soft_event["candidate"],
            "radar_metrics": {**soft_event["candidate"]["radar_metrics"], "taker_buy_sell_ratio": "0.65"},
        },
    }
    dump_status, dump_reason, _, _ = classify_radar_eviction(ep, event=dump_event, now=T0 + timedelta(hours=1))
    assert dump_status is AutoWatchStatus.HARD_INVALIDATED
    assert "severe_seller_dump" in dump_reason

    # 3. Structural gate failure (Trend Baseline lost) -> HARD_INVALIDATED (must NOT enter Watchlist)
    struct_event = {
        **soft_event,
        "candidate": {
            **soft_event["candidate"],
            "checklist": _five_gate_checklist(failed_titles={"Trend Baseline"}),
        },
    }
    struct_status, struct_reason, _, _ = classify_radar_eviction(ep, event=struct_event, now=T0 + timedelta(hours=1))
    assert struct_status is AutoWatchStatus.HARD_INVALIDATED
    assert "structural_gate_failed" in struct_reason

    # 4. Unknown telemetry -> HARD_INVALIDATED (never guesses structure is intact)
    unk_event = {
        **soft_event,
        "candidate": {
            **soft_event["candidate"],
            "checklist": _five_gate_checklist(unknown_titles={"Smart Money Absorption"}),
        },
    }
    unk_status, _, _, _ = classify_radar_eviction(ep, event=unk_event, now=T0 + timedelta(hours=1))
    assert unk_status is AutoWatchStatus.HARD_INVALIDATED


def test_target_reached_immediately_resolves_and_ignores_pre_publication_bars():
    ep = build_auto_watch_episode(_sample_candidate())
    assert ep is not None
    candles = [
        _make_candle(T0 - timedelta(hours=2), h="120", low="85", c="100"),
        _make_candle(T0, o="100", h="101", low="99", c="100.5"),
        _make_candle(T0 + timedelta(hours=1), o="100.5", h="103", low="97.5", c="102"),
        _make_candle(T0 + timedelta(hours=2), o="102", h="113", low="101", c="111"),
    ]
    resolved = evaluate_auto_watch_episode(
        ep,
        candles=candles,
        live_price=Decimal("108"),
        live_observed_at=T0 + timedelta(hours=3),
        now=T0 + timedelta(hours=3),
    )
    assert resolved.status is AutoWatchStatus.TARGET_REACHED
    assert resolved.is_resolved
    assert resolved.barrier_order_certified
    assert resolved.resolved_price == Decimal("112")
    assert resolved.resolved_return_pct == Decimal("12.00")
    assert resolved.retest_touched is True
    assert resolved.breakout_touched is True
    assert resolved.peak_mfe_pct == Decimal("13.00")
    assert resolved.worst_mae_pct == Decimal("-2.50")


def test_stop_breached_takes_conservative_priority_in_same_bar():
    ep = build_auto_watch_episode(_sample_candidate())
    assert ep is not None
    candles = [_make_candle(T0, o="100", h="115", low="90", c="105")]
    resolved = evaluate_auto_watch_episode(
        ep, candles=candles, live_price=Decimal("106"), live_observed_at=T0 + timedelta(hours=1), now=T0 + timedelta(hours=1)
    )
    assert resolved.status is AutoWatchStatus.STOP_BREACHED
    assert resolved.resolution_reason == "stop_and_target_same_bar_conservative_stop"
    assert resolved.resolved_price == Decimal("92")
    assert resolved.resolved_return_pct == Decimal("-8.00")


def test_expired_48h_immediately_resolves_after_window():
    ep = build_auto_watch_episode(_sample_candidate())
    assert ep is not None
    candles = [
        _make_candle(T0 + timedelta(hours=h), o="100", h="106" if h == 10 else "104", low="98.5", c="103.5")
        for h in range(48)
    ] + [_make_candle(T0 + timedelta(hours=50), o="103.5", h="120", low="90", c="115")]
    resolved = evaluate_auto_watch_episode(
        ep, candles=candles, live_price=Decimal("115"), live_observed_at=T0 + timedelta(hours=51), now=T0 + timedelta(hours=51)
    )
    assert resolved.status is AutoWatchStatus.EXPIRED_48H
    assert resolved.is_resolved
    assert resolved.coverage_complete
    assert resolved.resolved_at == T0 + timedelta(hours=48)
    assert resolved.resolved_price == Decimal("103.5")
    assert resolved.resolved_return_pct == Decimal("3.50")
    assert resolved.peak_mfe_pct == Decimal("6.00")


def test_short_direction_live_target_resolution():
    short_cand = _sample_candidate(
        symbol="OUSDT",
        direction="short",
        setup_label="BREAKDOWN_RETEST_SHORT",
        signal_price="100",
        entry="101",
        trigger="96",
        stop="108",
        t1="88",
    )
    ep = build_auto_watch_episode(short_cand)
    assert ep is not None
    hit = evaluate_auto_watch_episode(
        ep,
        candles=[_make_candle(T0 + timedelta(hours=h), o="100", h="100.5", low="95", c="96") for h in range(3)],
        live_price=Decimal("87"),
        live_observed_at=T0 + timedelta(hours=3, minutes=5),
        now=T0 + timedelta(hours=3, minutes=5),
    )
    assert hit.status is AutoWatchStatus.TARGET_REACHED
    assert hit.resolved_return_pct == Decimal("13.00")
    assert hit.breakout_touched is True


@pytest.mark.asyncio
async def test_disjoint_lifecycle_zero_duplication_soft_promotion_and_radar_reentry(tmp_path: Path):
    db_path = tmp_path / "auto_watch.sqlite3"
    events_dir = tmp_path / "radar_events"
    events_dir.mkdir()

    # Scan 1 (T0): HMSTRUSDT and USUALUSDT both live 5/5 on Radar -> NEITHER appears in Watchlist!
    hmstr = _sample_candidate(symbol="HMSTRUSDT", published_at=T0, episode_id="ep-hmstr")
    usual = _sample_candidate(symbol="USUALUSDT", published_at=T0, episode_id="ep-usual")
    svc = AutoWatchlistService(db_path)
    svc.sync_from_scan(published_opportunities=[hmstr, usual], radar_events=[], now=T0, scan_id="s1")

    r1 = svc.build_response(live_radar_symbols=["HMSTRUSDT", "USUALUSDT"], now=T0)
    assert r1["watchlist"] == []  # ZERO duplication with live 5/5 Radar!
    assert {e["symbol"] for e in r1["on_radar"]} == {"HMSTRUSDT", "USUALUSDT"}

    # Scan 2 (T0+1h): HMSTRUSDT soft-evicted (taker 0.90, 4/4 structure intact); USUALUSDT stays on Radar
    hmstr_eviction = {
        "symbol": "HMSTRUSDT",
        "state": "INVALIDATED",
        "retained": False,
        "reason": "radar_gates_degraded",
        "candidate": {
            "current_price": "101",
            "checklist": _five_gate_checklist(failed_titles={"Smart Money Absorption"}),
            "radar_metrics": {"taker_buy_sell_ratio": "0.90", "oi_change_7d_pct": "+20.6%", "oi_change_1h_pct": "-0.4%", "funding_rate_bps": "+0.5 bps"},
        },
    }
    svc.sync_from_scan(
        published_opportunities=[usual],
        radar_events=[hmstr_eviction],
        now=T0 + timedelta(hours=1),
        scan_id="s2",
    )
    r2 = svc.build_response(live_radar_symbols=["USUALUSDT"], now=T0 + timedelta(hours=1))
    assert [e["symbol"] for e in r2["watchlist"]] == ["HMSTRUSDT"]
    assert r2["watchlist"][0]["gates_passed"] == 4
    assert r2["watchlist"][0]["was_promoted_to_watchlist"] is True
    assert [e["symbol"] for e in r2["on_radar"]] == ["USUALUSDT"]

    # Scan 3 (T0+2h): HMSTRUSDT hits Target 1 -> immediately removed from Watchlist into Resolved!
    inst_h = make_instrument(symbol="HMSTRUSDT", venue=Venue.BINANCE_USDM)
    inst_u = make_instrument(symbol="USUALUSDT", venue=Venue.BINANCE_USDM)
    now_check = T0 + timedelta(hours=2)
    market = SimpleNamespace(
        quotes=AsyncMock(
            return_value=[
                Quote(inst_h.id, Decimal("112.9"), Decimal("113.1"), Decimal("113"), Decimal("100000"), now_check),
                Quote(inst_u.id, Decimal("102.9"), Decimal("103.1"), Decimal("103"), Decimal("100000"), now_check),
            ]
        ),
        candles=AsyncMock(
            side_effect=lambda inst, tf, limit: [
                _make_candle(T0, o="100", h="103", low="99", c="102"),
                _make_candle(T0 + timedelta(hours=1), o="102", h="113" if inst.id.symbol == "HMSTRUSDT" else "104", low="101", c="112.5" if inst.id.symbol == "HMSTRUSDT" else "103"),
            ]
        ),
    )
    await svc.refresh_and_evaluate(market, [inst_h, inst_u], force_refresh=True, internal_scheduler=True, now=now_check)

    reopened = AutoWatchlistService(db_path).build_response(live_radar_symbols=["USUALUSDT"], now=now_check)
    assert reopened["watchlist"] == []  # Immediately removed upon TARGET_REACHED!
    assert [e["symbol"] for e in reopened["resolved"]] == ["HMSTRUSDT"]
    assert reopened["resolved"][0]["status"] == AutoWatchStatus.TARGET_REACHED.value
    assert reopened["resolved"][0]["barrier_order_certified"] is True
    assert reopened["evicted_from_radar_cohort"]["target_reached"] == 1
    assert reopened["summary"]["target_hit_rate_pct"] == 100.0


def test_backfill_same_scan_superseded_and_fresh_coil_promotes_soft_eviction_and_auto_heals(tmp_path: Path):
    """Regression for the USUALUSDT 08:01/18:01 UTC bug:
    - Scan 1 (T0): Old USUALUSDT thesis enrolled.
    - Scan 2 (T0+8h): Same radar_events file contains BOTH `SUPERSEDED` (old thesis) AND
      `FRESH_COIL` (new thesis). The new thesis MUST survive as ON_RADAR.
    - Scan 3 (T0+18h): New thesis soft-evicts on `Smart Money Absorption` (taker 0.80 >= 0.78)
      with 4/4 structural gates intact -> MUST land in 48h WATCHLIST.
    - Pre-existing corrupted 0s `HARD_INVALIDATED` (`replaced_by_new_thesis`) row MUST auto-heal.
    """
    db_path = tmp_path / "auto_watch.sqlite3"
    events_dir = tmp_path / "radar_events"
    events_dir.mkdir()

    t_old = T0
    t_new = T0 + timedelta(hours=8)
    t_evict = T0 + timedelta(hours=18)

    old_cand = _sample_candidate(
        symbol="USUALUSDT",
        setup_label="VCP_COMPRESSION_LONG",
        execution_mode="RETEST_ACCUMULATION",
        published_at=t_old,
        signal_price="0.010980",
        entry="0.010780",
        trigger="0.012035",
        stop="0.009200",
        t1="0.013150",
        episode_id="ep-usual-old",
    )
    new_cand = _sample_candidate(
        symbol="USUALUSDT",
        setup_label="BREAKOUT_LONG",
        execution_mode="CEILING_BREAKOUT",
        published_at=t_new + timedelta(seconds=2),
        signal_price="0.011421",
        entry="0.012021",
        trigger="0.012021",
        stop="0.010709",
        t1="0.013989",
        episode_id="ep-usual-new",
    )

    # Write chronological radar_events files
    (events_dir / "01_old.json").write_text(
        json.dumps(
            {
                "schema": "atlas-radar-events-v2",
                "scan_id": "scan-1",
                "at": t_old.isoformat(),
                "events": [
                    {
                        "symbol": "USUALUSDT",
                        "at": t_old.isoformat(),
                        "state": "FRESH_COIL",
                        "retained": True,
                        "reason": "new_setup",
                        "candidate": old_cand,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (events_dir / "02_supersede_and_fresh.json").write_text(
        json.dumps(
            {
                "schema": "atlas-radar-events-v2",
                "scan_id": "scan-2",
                "at": t_new.isoformat(),
                "events": [
                    {
                        "symbol": "USUALUSDT",
                        "at": t_new.isoformat(),
                        "state": "SUPERSEDED",
                        "retained": False,
                        "reason": "replaced_by_new_thesis",
                        "candidate": old_cand,
                    },
                    {
                        "symbol": "USUALUSDT",
                        "at": t_new.isoformat(),
                        "state": "FRESH_COIL",
                        "retained": True,
                        "reason": "replaced_by_new_setup",
                        "candidate": new_cand,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    (events_dir / "03_soft_evict.json").write_text(
        json.dumps(
            {
                "schema": "atlas-radar-events-v2",
                "scan_id": "scan-3",
                "at": t_evict.isoformat(),
                "events": [
                    {
                        "symbol": "USUALUSDT",
                        "at": t_evict.isoformat(),
                        "state": "INVALIDATED",
                        "retained": False,
                        "reason": "radar_gates_degraded",
                        "failed_gates": ["Smart Money Absorption"],
                        "candidate": {
                            **new_cand,
                            "current_price": "0.011496",
                            "checklist": _five_gate_checklist(
                                failed_titles={"Smart Money Absorption"}
                            ),
                            "radar_metrics": {
                                "taker_buy_sell_ratio": "0.7993",
                                "oi_change_7d_pct": "+31.57%",
                                "oi_change_1h_pct": "-2.23%",
                                "funding_rate_bps": "+0.50 bps",
                                "volume_contraction_ratio": "1.415",
                            },
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    svc = AutoWatchlistService(db_path)

    # Pre-seed the exact legacy corrupted state for `ep-usual-new` (resolved_at < published_at)
    assert svc.enroll_candidate(new_cand, published_at=t_new + timedelta(seconds=2), scan_id="scan-2") is not None
    conn = sqlite3.connect(str(db_path))
    try:
        with conn:
            conn.execute(
                """
                UPDATE radar_auto_watchlist
                SET status = 'HARD_INVALIDATED',
                    radar_presence = 'EVICTED_FROM_RADAR',
                    eviction_reason = 'replaced_by_new_thesis',
                    resolution_reason = 'replaced_by_new_thesis',
                    resolved_at = ?
                WHERE episode_id = 'ep-usual-new'
                """,
                (t_new.isoformat(),),
            )
    finally:
        conn.close()

    # Backfill auto-heals the corrupted row and replays all 3 scans cleanly
    svc.backfill_from_radar_events_dir(events_dir, lookback_days=7, live_radar_symbols=[], now=t_evict + timedelta(minutes=5))
    resp = svc.build_response(days=7, live_radar_symbols=[], now=t_evict + timedelta(minutes=5))

    assert [e["episode_id"] for e in resp["watchlist"]] == ["ep-usual-new"]
    watch_ep = resp["watchlist"][0]
    assert watch_ep["symbol"] == "USUALUSDT"
    assert watch_ep["gates_passed"] == 4
    assert watch_ep["soft_gate_summary"] is not None and "Taker 0.80" in watch_ep["soft_gate_summary"]
    assert [e["episode_id"] for e in resp["resolved"]] == ["ep-usual-old"]
    assert resp["resolved"][0]["eviction_reason"] == "replaced_by_new_thesis"


def test_sync_from_scan_supersedes_old_episode_without_duplicating_on_radar(tmp_path: Path):
    db_path = tmp_path / "auto_watch.sqlite3"
    svc = AutoWatchlistService(db_path)

    t1 = T0
    t2 = T0 + timedelta(hours=4)
    old_folks = _sample_candidate(
        symbol="FOLKSUSDT",
        setup_label="VCP_COMPRESSION_LONG",
        published_at=t1,
        episode_id="ep-folks-old",
    )
    new_folks = _sample_candidate(
        symbol="FOLKSUSDT",
        setup_label="VCP_COMPRESSION_LONG",
        published_at=t2,
        signal_price="102",
        episode_id="ep-folks-new",
    )

    svc.sync_from_scan(published_opportunities=[old_folks], radar_events=[], now=t1, scan_id="s1")
    svc.sync_from_scan(
        published_opportunities=[new_folks],
        radar_events=[
            {
                "symbol": "FOLKSUSDT",
                "at": t2.isoformat(),
                "state": "SUPERSEDED",
                "retained": False,
                "reason": "replaced_by_new_thesis",
                "candidate": old_folks,
            }
        ],
        now=t2,
        scan_id="s2",
    )

    resp = svc.build_response(live_radar_symbols=["FOLKSUSDT"], now=t2)
    assert [e["episode_id"] for e in resp["on_radar"]] == ["ep-folks-new"]
    assert resp["watchlist"] == []
    assert [e["episode_id"] for e in resp["resolved"]] == ["ep-folks-old"]
    assert resp["resolved"][0]["eviction_reason"] == "replaced_by_new_thesis"


@pytest.mark.asyncio
async def test_hard_invalidation_mark_and_followthrough_stay_out_of_measured_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = AutoWatchlistService(tmp_path / "watchlist.sqlite3")
    candidate = _sample_candidate()
    service.sync_from_scan(published_opportunities=[candidate], radar_events=[], now=T0)
    invalidated_at = T0 + timedelta(minutes=15)
    invalid = {
        **candidate, "current_price": "101",
        "checklist": _five_gate_checklist(failed_titles={"Anti-Chasing Validated"}),
    }
    service.sync_from_scan(
        published_opportunities=[],
        radar_events=[{
            "symbol": candidate["symbol"], "direction": "long", "state": "INVALIDATED",
            "retained": False, "reason": "radar_gates_degraded", "candidate": invalid,
        }],
        now=invalidated_at,
    )
    at = T0 + timedelta(hours=48)
    first, second = [
        Candle(
            opened_at=T0 + timedelta(minutes=15 * idx),
            closed_at=T0 + timedelta(minutes=15 * (idx + 1)),
            open=Decimal("101"), high=Decimal(high), low=Decimal("99"), close=Decimal("101"),
            volume=Decimal("1000"), closed=True,
        )
        for idx, high in enumerate(("102", "114"))
    ]
    [invalidated] = service.list_episodes(now=at)
    eid, symbol = invalidated.episode_id, invalidated.symbol
    assert not service.record_invalidation_followthrough(eid, symbol, [second], now=at)
    assert not service.record_invalidation_followthrough(eid, "WRONGUSDT", [first, second], now=at)
    assert service.list_episodes(now=at)[0].invalidation_followthrough is None
    assert grade_invalidation_followthrough(invalidated, [first, second, second], now=at) is None
    tie = grade_invalidation_followthrough(invalidated, [first, replace(second, low=Decimal("70"))], now=at)
    assert tie is not None
    assert tie["outcome"] == "stop_first"
    assert tie["same_candle_stop_and_target"] is True

    candle_file = tmp_path / "klines.json"
    values = [
        [int(b.opened_at.timestamp() * 1000), str(b.open), str(b.high), str(b.low), str(b.close),
         str(b.volume), int(b.closed_at.timestamp() * 1000) - 1, "0", 0, "0", "0", "0"]
        for b in (first, second)
    ]
    candle_file.write_text(json.dumps({"symbol": symbol, "interval": "15m", "klines": values}))
    command = [sys.executable, "-m", "scripts.research_watchlist_followthrough", "--state-db",
               str(tmp_path / "watchlist.sqlite3"), "--episode-id", eid, "--candles", str(candle_file)]
    for expected in (True, False):
        smoke = await asyncio.to_thread(
            subprocess.run, command, capture_output=True, text=True, timeout=10, check=True,
        )
        assert json.loads(smoke.stdout)["recorded"] is expected

    persisted = AutoWatchlistService(tmp_path / "watchlist.sqlite3")
    monkeypatch.setattr(persisted, "refresh_due", lambda: False)
    monkeypatch.setattr(portal, "_get_auto_watchlist_service", lambda: persisted)
    monkeypatch.setattr(portal, "get_portal_runtime", AsyncMock(side_effect=AssertionError("unexpected market refresh")))
    settings = Settings(_env_file=None, screener_cron_enabled=False, operator_token="test-operator-token-" * 3)
    monkeypatch.setattr(portal, "load_settings", lambda: settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(settings)), base_url="http://localhost",
    ) as client:
        response = await client.get("/api/watchlist/auto?days=90")
        forced = await client.get("/api/watchlist/auto?refresh=true")
    assert response.status_code == 200 and forced.status_code == 401
    assert response.headers["cache-control"] == "no-store"
    payload = response.json()
    [episode] = payload["resolved"]
    assert episode["status"] == "HARD_INVALIDATED"
    assert episode["resolved_return_pct"] == 1
    assert episode["measurement_status"] == "invalidation_mark"
    assert episode["invalidation_category"] == "structural"
    assert episode["invalidation_followthrough"]["outcome"] == "target_first"
    assert episode["invalidation_followthrough"]["relation_to_invalidation"] == "after_invalidation"
    assert payload["summary"]["measured_resolved"] == 0
    assert payload["summary"]["measured_positive"] == 0
    assert payload["summary"]["hard_invalidation_counts"] == {"structural": 1}
    assert payload["summary"]["invalidation_followthrough_count"] == 1
    assert payload["on_radar"] == payload["watchlist"] == []


@pytest.mark.parametrize(("reason", "category"), [
    ("replaced_by_new_thesis", "administrative"),
    ("eviction_telemetry_missing", "missing_evidence"),
    ("structural_gate_failed:Trend Baseline", "structural"),
    ("severe_short_squeeze_taker_1.50", "risk_guard"),
    ("volume_blowoff_vcr_2.00", "risk_guard"),
    ("other_reason", "other"),
])
def test_hard_invalidation_attribution_does_not_certify_the_mark(reason: str, category: str) -> None:
    episode = build_auto_watch_episode(_sample_candidate(), published_at=T0)
    assert episode is not None
    invalidated = replace(
        episode, status=AutoWatchStatus.HARD_INVALIDATED, resolution_reason=reason,
        resolved_return_pct=Decimal("5"), measurement_status="measured",
    )
    assert invalidated.invalidation_category == category
    assert not invalidated.is_measured_outcome
    assert invalidated.as_dict(now=T0)["measurement_status"] == "invalidation_mark"


def test_followthrough_defers_when_episode_changes_before_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "watchlist.sqlite3"
    service = AutoWatchlistService(db_path)
    episode = build_auto_watch_episode(_sample_candidate(), published_at=T0)
    assert episode is not None
    invalidated = replace(
        episode, status=AutoWatchStatus.HARD_INVALIDATED,
        resolution_reason="structural_gate_failed:Anti-Chasing Validated",
        resolved_at=T0 + timedelta(minutes=15), measurement_status="invalidation_mark",
    )
    with service._lock, service._get_connection() as conn:
        service._upsert_episode_locked(conn, invalidated)

    def simulate_scan_update(*_args, **_kwargs):
        with closing(sqlite3.connect(db_path)) as connection, connection:
            connection.execute(
                "UPDATE radar_auto_watchlist SET resolution_reason = ? WHERE episode_id = ?",
                ("eviction_telemetry_missing", episode.episode_id),
            )
        return {"outcome": "target_first", "return_pct": 12}

    monkeypatch.setattr(
        "algotrader.application.auto_watchlist_service.grade_invalidation_followthrough", simulate_scan_update,
    )
    at = T0 + timedelta(hours=48)
    assert not service.record_invalidation_followthrough(episode.episode_id, episode.symbol, [], now=at)
    [updated] = service.list_episodes(now=at)
    assert updated.invalidation_category == "missing_evidence"
    assert updated.invalidation_followthrough is None
