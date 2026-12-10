"""Tests for atomic SQLite snapshot reads in PBU Shadow Watch."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from algotrader.application.post_blowoff_unwind_watch import PostBlowoffUnwindWatchService
from algotrader.config import Settings
from algotrader.domain.post_blowoff_unwind_watch import (
    POLICY_VERSION,
    PbuWatchEpisode,
    PbuWatchState,
)
from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore

D = Decimal
T1 = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)
T2 = T1 + timedelta(minutes=15)


def _episode(
    *,
    episode_id: str,
    symbol: str,
    state: PbuWatchState,
    enrolled_at: datetime,
    updated_at: datetime,
) -> PbuWatchEpisode:
    return PbuWatchEpisode(
        episode_id=episode_id,
        symbol=symbol,
        base_asset=symbol.removesuffix("USDT"),
        state=state,
        enrolled_at=enrolled_at,
        expires_at=enrolled_at + timedelta(hours=24),
        updated_at=updated_at,
        entry_price=D("1.00"),
        stop_price=D("1.10"),
        target_price=D("0.80"),
        atr_1h=D("0.04"),
        risk_fraction=D("0.10"),
        range_48h_pct=D("45.0"),
        drawdown_from_peak_pct=D("22.0"),
        pos_in_range_48h=D("0.35"),
        quote_volume_24h=D("35000000"),
        latest_price=D("0.98") if state is PbuWatchState.WATCHING else D("0.80"),
        resolved_at=updated_at if state is not PbuWatchState.WATCHING else None,
        resolved_price=D("0.80") if state is not PbuWatchState.WATCHING else None,
        resolved_return_pct=D("20.0") if state is not PbuWatchState.WATCHING else None,
        realized_r=D("2.0") if state is not PbuWatchState.WATCHING else None,
        resolution_reason="target_hit" if state is not PbuWatchState.WATCHING else None,
    )


def _cycle(cycle_id: str, evaluated_at: datetime, *, staging_symbol: str | None = None) -> dict[str, Any]:
    staging = (
        [
            {
                "symbol": staging_symbol,
                "stage": "exhaustion_staging",
                "reason": "exhaustion_ready",
            }
        ]
        if staging_symbol
        else []
    )
    return {
        "cycle_id": cycle_id,
        "evaluated_at": evaluated_at.isoformat(),
        "status": "ok",
        "policy_version": POLICY_VERSION,
        "early_watch_candidates": [],
        "staging_candidates": staging,
    }


class _MidReadCommitProxy:
    """Forwards connection calls and triggers a concurrent writer commit before cycles query."""

    def __init__(self, conn: sqlite3.Connection, on_before_cycles_query: Any) -> None:
        self._conn = conn
        self._on_before_cycles_query = on_before_cycles_query
        self._saw_episodes_select = False
        self._triggered = False

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
        normalized = " ".join(sql.split()).lower()
        if "select" in normalized and "pbu_shadow_episodes" in normalized:
            self._saw_episodes_select = True
        elif (
            self._saw_episodes_select
            and not self._triggered
            and "select" in normalized
            and "pbu_shadow_cycles" in normalized
        ):
            self._triggered = True
            self._on_before_cycles_query()
        return self._conn.execute(sql, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def test_pbu_snapshot_reads_active_and_latest_cycle_in_single_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "pbu_snapshot.sqlite3"
    reader_store = PostBlowoffUnwindWatchStore(db)
    writer_store = PostBlowoffUnwindWatchStore(db)

    old_active = _episode(
        episode_id="ep-old",
        symbol="OLDUSDT",
        state=PbuWatchState.WATCHING,
        enrolled_at=T1,
        updated_at=T1,
    )
    assert reader_store.save_cycle(
        _cycle("C1", T1, staging_symbol="STAGEOLDUSDT"),
        [old_active],
        staged_candidates=[
            {"symbol": "STAGEOLDUSDT", "stage": "exhaustion_staging", "reason": "c1"}
        ],
        evaluated_at=T1,
    )

    old_resolved = _episode(
        episode_id="ep-old",
        symbol="OLDUSDT",
        state=PbuWatchState.TARGET_REACHED,
        enrolled_at=T1,
        updated_at=T2,
    )
    new_active = _episode(
        episode_id="ep-new",
        symbol="NEWUSDT",
        state=PbuWatchState.WATCHING,
        enrolled_at=T2,
        updated_at=T2,
    )

    mid_read_committed = False

    def _commit_c2_on_second_connection() -> None:
        nonlocal mid_read_committed
        ok = writer_store.save_cycle(
            _cycle("C2", T2, staging_symbol="STAGENEWUSDT"),
            [old_resolved, new_active],
            staged_candidates=[
                {"symbol": "STAGENEWUSDT", "stage": "exhaustion_staging", "reason": "c2"}
            ],
            enrolled_symbols=["STAGEOLDUSDT"],
            evaluated_at=T2,
        )
        assert ok
        mid_read_committed = True

    orig_connect = reader_store._connect

    @contextmanager
    def _intercepting_connect() -> Iterator[_MidReadCommitProxy]:
        with orig_connect() as conn:
            yield _MidReadCommitProxy(conn, _commit_c2_on_second_connection)

    monkeypatch.setattr(reader_store, "_connect", _intercepting_connect)

    active_1, recent_1, latest_1, staging_1 = reader_store.read_snapshot_state(
        limit=100,
        now=T2,
        staging_max_age_hours=24,
    )

    assert mid_read_committed is True
    assert [ep.symbol for ep in active_1] == ["OLDUSDT"]
    assert [ep.symbol for ep in recent_1] == ["OLDUSDT"]
    assert latest_1 is not None
    assert latest_1["cycle_id"] == "C1"
    assert "STAGEOLDUSDT" in staging_1
    assert "STAGENEWUSDT" not in staging_1

    monkeypatch.undo()
    active_2, recent_2, latest_2, staging_2 = reader_store.read_snapshot_state(
        limit=100,
        now=T2,
        staging_max_age_hours=24,
    )
    assert [ep.symbol for ep in active_2] == ["NEWUSDT"]
    assert {ep.symbol: ep.state for ep in recent_2} == {
        "OLDUSDT": PbuWatchState.TARGET_REACHED,
        "NEWUSDT": PbuWatchState.WATCHING,
    }
    assert latest_2 is not None
    assert latest_2["cycle_id"] == "C2"
    assert "STAGENEWUSDT" in staging_2
    assert "STAGEOLDUSDT" not in staging_2


def test_pbu_service_snapshot_uses_read_snapshot_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "pbu_service_snapshot.sqlite3"
    store = PostBlowoffUnwindWatchStore(db)
    recent_t = datetime.now(UTC) - timedelta(hours=1)
    old_active = _episode(
        episode_id="ep-1",
        symbol="OLDUSDT",
        state=PbuWatchState.WATCHING,
        enrolled_at=recent_t,
        updated_at=recent_t,
    )
    assert store.save_cycle(
        _cycle("C1", recent_t, staging_symbol="STAGEOLDUSDT"),
        [old_active],
        staged_candidates=[
            {"symbol": "STAGEOLDUSDT", "stage": "exhaustion_staging", "reason": "c1"}
        ],
        evaluated_at=recent_t,
    )

    settings = Settings(state_db_path=db, post_blowoff_unwind_watch_enabled=True)
    service = PostBlowoffUnwindWatchService(store, settings)

    calls: list[dict[str, Any]] = []
    orig_read_snapshot_state = store.read_snapshot_state

    def _spy_read_snapshot_state(
        *,
        limit: int = 100,
        now: datetime | None = None,
        staging_max_age_hours: int = 24,
    ) -> Any:
        calls.append(
            {
                "limit": limit,
                "now": now,
                "staging_max_age_hours": staging_max_age_hours,
            }
        )
        return orig_read_snapshot_state(
            limit=limit,
            now=now,
            staging_max_age_hours=staging_max_age_hours,
        )

    def _forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("service.snapshot() must not issue separate store reads")

    monkeypatch.setattr(store, "read_snapshot_state", _spy_read_snapshot_state)
    monkeypatch.setattr(store, "active_episodes", _forbid)
    monkeypatch.setattr(store, "list_episodes", _forbid)
    monkeypatch.setattr(store, "latest_cycle", _forbid)
    monkeypatch.setattr(store, "recent_staging_records", _forbid)

    snap = service.snapshot(limit=42)

    assert len(calls) == 1
    assert calls[0]["limit"] == 42
    assert calls[0]["staging_max_age_hours"] == 24
    assert isinstance(calls[0]["now"], datetime)
    assert snap["latest_cycle"]["cycle_id"] == "C1"
    assert [item["symbol"] for item in snap["active"]] == ["OLDUSDT"]
    assert [item["symbol"] for item in snap["persisted_staging"]] == ["STAGEOLDUSDT"]


def _watchlist_candidate(symbol: str, *, now: datetime) -> dict[str, Any]:
    titles = (
        "Trend Baseline",
        "Anti-Chasing Validated",
        "Value Acceptance",
        "Volatility Compression",
        "Smart Money Absorption",
    )
    return {
        "symbol": symbol,
        "direction": "long",
        "setup_label": "VCP_COMPRESSION_LONG",
        "execution_mode": "RETEST_ACCUMULATION",
        "score": "88.5",
        "tick_size": "0.01",
        "current_price": "100",
        "suggested_entry": "98",
        "breakout_trigger": "104",
        "suggested_stop": "92",
        "suggested_targets": ["112", "125"],
        "poc_price": "99",
        "vah_price": "105",
        "val_price": "95",
        "evaluated_at": now.isoformat(),
        "first_seen_at": now.isoformat(),
        "radar_status_label": "FRESH COIL",
        "kinetic_reason": "5/5 base coiled; awaiting kinetic trigger",
        "checklist": [
            {"title": title, "passed": True, "status": "passed", "detail": f"{title} intact"}
            for title in titles
        ],
        "radar_signal": {
            "version": 1,
            "episode_id": f"ep-{symbol}-{int(now.timestamp())}",
            "published_at": now.isoformat(),
            "price": "100",
            "quote_observed_at": now.isoformat(),
        },
    }


def _setup_auto_watchlist_portal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    now: datetime,
    cache: dict[str, Any],
    screener_task: Any = None,
    cache_fresh_for_watchlist: bool = True,
) -> tuple[Any, Settings, Any]:
    from types import SimpleNamespace

    from algotrader.api import portal
    from algotrader.application.auto_watchlist_service import AutoWatchlistService

    settings = Settings(
        _env_file=None,
        state_db_path=tmp_path / "auto_watchlist.sqlite3",
        screener_cron_enabled=False,
    )
    svc = AutoWatchlistService(settings.state_db_path)
    assert (
        svc.enroll_pre_ignition_coil(
            _watchlist_candidate("RADARUSDT", now=now),
            published_at=now,
            scan_id="seed-1",
        )
        is not None
    )
    assert (
        svc.enroll_pre_ignition_coil(
            _watchlist_candidate("COILUSDT", now=now),
            published_at=now,
            scan_id="seed-1",
        )
        is not None
    )
    if cache_fresh_for_watchlist:
        svc._last_refresh_at = now

    runtime = SimpleNamespace(settings=settings, futures_market=None, _closed=False)
    monkeypatch.setattr(portal, "_shared_runtime", runtime)
    monkeypatch.setattr(portal, "load_settings", lambda: settings)
    monkeypatch.setattr(portal, "_get_auto_watchlist_service", lambda _runtime=None: svc)
    monkeypatch.setattr(portal, "_screener_cache", cache)
    monkeypatch.setattr(portal, "_cache_timestamp", now)
    monkeypatch.setattr(portal, "_screener_task", screener_task)
    monkeypatch.setattr(portal, "_is_refreshing", False)
    return portal, settings, svc


@pytest.mark.asyncio
async def test_auto_watchlist_reports_current_radar_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from algotrader.api import portal
    from algotrader.domain.screener_policy import screening_policy_version_for

    now = datetime.now(UTC)
    ts = now.isoformat()
    settings = Settings(
        _env_file=None,
        state_db_path=tmp_path / "seed_settings.sqlite3",
        screener_cron_enabled=False,
    )
    cache = {
        "timestamp": ts,
        "scan_id": "scan-current-1",
        "data_status": "current",
        "stale": False,
        "radar_lifecycle_version": portal.RADAR_PUBLICATION_VERSION,
        "screening_policy_version": screening_policy_version_for(settings),
        "opportunities": [{"symbol": "RADARUSDT"}],
        "qualifying_count": 1,
    }
    portal_mod, _, _ = _setup_auto_watchlist_portal(
        tmp_path,
        monkeypatch,
        now=now,
        cache=cache,
        screener_task=None,
    )

    payload = await portal_mod.get_auto_watchlist()

    assert payload["radar_publication"] == {
        "status": "current",
        "timestamp": ts,
        "revision": "scan-current-1",
    }
    assert [item["symbol"] for item in payload["watchlist"]] == ["COILUSDT"]
    assert [item["symbol"] for item in payload["on_radar"]] == ["RADARUSDT"]

    # When scan_id is absent, revision falls back to timestamp
    cache_no_scan_id = {k: v for k, v in cache.items() if k != "scan_id"}
    monkeypatch.setattr(portal_mod, "_screener_cache", cache_no_scan_id)
    payload_no_scan_id = await portal_mod.get_auto_watchlist()
    assert payload_no_scan_id["radar_publication"] == {
        "status": "current",
        "timestamp": ts,
        "revision": ts,
    }


@pytest.mark.asyncio
async def test_auto_watchlist_reports_withheld_radar_publication_on_failed_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from algotrader.api import portal
    from algotrader.domain.screener_policy import screening_policy_version_for

    now = datetime.now(UTC)
    ts = now.isoformat()
    settings = Settings(
        _env_file=None,
        state_db_path=tmp_path / "seed_settings.sqlite3",
        screener_cron_enabled=False,
    )
    cache = {
        "timestamp": ts,
        "scan_id": "scan-failed-1",
        "data_status": "scan_failed",
        "stale": True,
        "radar_lifecycle_version": portal.RADAR_PUBLICATION_VERSION,
        "screening_policy_version": screening_policy_version_for(settings),
        "opportunities": [],
        "qualifying_count": 0,
    }
    portal_mod, _, _ = _setup_auto_watchlist_portal(
        tmp_path,
        monkeypatch,
        now=now,
        cache=cache,
        screener_task=None,
    )

    payload = await portal_mod.get_auto_watchlist()

    assert "refresh_warning" not in payload
    assert payload["radar_publication"] == {
        "status": "scan_failed",
        "timestamp": ts,
        "revision": "scan-failed-1",
    }
    assert {item["symbol"] for item in payload["watchlist"]} == {"RADARUSDT", "COILUSDT"}


@pytest.mark.asyncio
async def test_auto_watchlist_reports_progress_during_manual_scan_on_current_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from algotrader.api import portal
    from algotrader.domain.screener_policy import screening_policy_version_for

    now = datetime.now(UTC)
    settings = Settings(
        _env_file=None,
        state_db_path=tmp_path / "seed_settings.sqlite3",
        screener_cron_enabled=False,
    )
    cache = {
        "timestamp": now.isoformat(),
        "scan_id": "scan-current-2",
        "data_status": "current",
        "stale": False,
        "radar_lifecycle_version": portal.RADAR_PUBLICATION_VERSION,
        "screening_policy_version": screening_policy_version_for(settings),
        "opportunities": [{"symbol": "RADARUSDT"}],
        "qualifying_count": 1,
    }
    running_task = asyncio.create_task(asyncio.sleep(10))
    try:
        portal_mod, _, _ = _setup_auto_watchlist_portal(
            tmp_path,
            monkeypatch,
            now=now,
            cache=cache,
            screener_task=running_task,
        )
        payload = await portal_mod.get_auto_watchlist()
        assert payload["radar_publication"] == {
            "status": "progress",
            "timestamp": None,
            "revision": None,
        }
        assert [item["symbol"] for item in payload["watchlist"]] == ["COILUSDT"]
    finally:
        running_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running_task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "withheld_status",
    ["scan_failed", "stale", "startup_revalidation_required"],
)
async def test_auto_watchlist_withheld_status_takes_precedence_over_manual_scan_and_live_endpoint_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, withheld_status: str
) -> None:
    import asyncio

    from algotrader.api import portal
    from algotrader.domain.screener_policy import screening_policy_version_for

    now = datetime.now(UTC)
    settings = Settings(
        _env_file=None,
        state_db_path=tmp_path / "seed_settings.sqlite3",
        screener_cron_enabled=False,
    )
    stale_ts = (now - timedelta(days=2)).isoformat()
    cache: dict[str, Any] = {
        "timestamp": stale_ts if withheld_status == "stale" else now.isoformat(),
        "data_status": "current" if withheld_status == "stale" else withheld_status,
        "stale": withheld_status != "stale",
        "radar_lifecycle_version": portal.RADAR_PUBLICATION_VERSION,
        "screening_policy_version": screening_policy_version_for(settings),
        "opportunities": [],
        "qualifying_count": 0,
    }
    if withheld_status != "stale":
        cache["scan_id"] = f"scan-{withheld_status}"

    running_task = asyncio.create_task(asyncio.sleep(10))
    try:
        portal_mod, _, _ = _setup_auto_watchlist_portal(
            tmp_path,
            monkeypatch,
            now=now,
            cache=cache,
            screener_task=running_task,
        )
        auto_payload = await portal_mod.get_auto_watchlist()
        live_payload = await portal_mod.get_live_screener()

        assert auto_payload["radar_publication"]["status"] == withheld_status
        assert auto_payload["radar_publication"]["status"] != "progress"
        if withheld_status == "stale":
            assert auto_payload["radar_publication"] == {
                "status": "stale",
                "timestamp": stale_ts,
                "revision": stale_ts,
            }
        else:
            assert auto_payload["radar_publication"] == {
                "status": withheld_status,
                "timestamp": now.isoformat(),
                "revision": f"scan-{withheld_status}",
            }

        assert live_payload["is_scanning"] is True
        assert live_payload["opportunities"] == []
        if withheld_status == "startup_revalidation_required":
            assert live_payload["data_status"] == "startup_revalidation_required"
            assert live_payload["stale"] is True
            assert live_payload["scan_source"] == "scheduled"
        else:
            assert live_payload["scan_source"] == "manual_or_init"
    finally:
        running_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running_task


@pytest.mark.asyncio
async def test_auto_watchlist_attaches_radar_publication_on_refresh_and_exception_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from algotrader.api import portal
    from algotrader.domain.screener_policy import screening_policy_version_for

    now = datetime.now(UTC)
    ts = now.isoformat()
    settings = Settings(
        _env_file=None,
        state_db_path=tmp_path / "seed_settings.sqlite3",
        screener_cron_enabled=False,
    )
    cache = {
        "timestamp": ts,
        "scan_id": "scan-refresh-1",
        "data_status": "current",
        "stale": False,
        "radar_lifecycle_version": portal.RADAR_PUBLICATION_VERSION,
        "screening_policy_version": screening_policy_version_for(settings),
        "opportunities": [{"symbol": "RADARUSDT"}],
        "qualifying_count": 1,
    }
    portal_mod, active_settings, svc = _setup_auto_watchlist_portal(
        tmp_path,
        monkeypatch,
        now=now,
        cache=cache,
        screener_task=None,
        cache_fresh_for_watchlist=False,
    )

    # 1. Post-refresh return path
    refreshed_runtime = SimpleNamespace(
        settings=active_settings,
        futures_market=SimpleNamespace(instruments=AsyncMock(return_value=[])),
    )
    monkeypatch.setattr(portal_mod, "_cached_instruments", None)
    monkeypatch.setattr(portal_mod, "get_portal_runtime", AsyncMock(return_value=refreshed_runtime))
    refresh_payload = await portal_mod.get_auto_watchlist()
    assert "refresh_warning" not in refresh_payload
    assert refresh_payload["radar_publication"] == {
        "status": "current",
        "timestamp": ts,
        "revision": "scan-refresh-1",
    }
    assert [item["symbol"] for item in refresh_payload["watchlist"]] == ["COILUSDT"]

    # 2. Exception fallback return path
    svc._last_refresh_at = None
    monkeypatch.setattr(
        portal_mod,
        "get_portal_runtime",
        AsyncMock(side_effect=RuntimeError("venue offline")),
    )
    fallback_payload = await portal_mod.get_auto_watchlist()
    assert fallback_payload["refresh_warning"] == "RuntimeError: venue offline"
    assert fallback_payload["radar_publication"] == {
        "status": "current",
        "timestamp": ts,
        "revision": "scan-refresh-1",
    }
    assert [item["symbol"] for item in fallback_payload["watchlist"]] == ["COILUSDT"]

    # 3. Empty cache when idle reports needs_refresh
    svc._last_refresh_at = now
    monkeypatch.setattr(portal_mod, "_screener_cache", {})
    needs_refresh_payload = await portal_mod.get_auto_watchlist()
    assert needs_refresh_payload["radar_publication"] == {
        "status": "needs_refresh",
        "timestamp": None,
        "revision": None,
    }


