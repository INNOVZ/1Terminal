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
    old_active = _episode(
        episode_id="ep-1",
        symbol="OLDUSDT",
        state=PbuWatchState.WATCHING,
        enrolled_at=T1,
        updated_at=T1,
    )
    assert store.save_cycle(
        _cycle("C1", T1, staging_symbol="STAGEOLDUSDT"),
        [old_active],
        staged_candidates=[
            {"symbol": "STAGEOLDUSDT", "stage": "exhaustion_staging", "reason": "c1"}
        ],
        evaluated_at=T1,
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

