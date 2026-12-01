import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from time import perf_counter

from algotrader.application.opportunity_transition_store import (
    OpportunityTransitionStore,
    attach_transition_evidence,
)
from algotrader.domain.opportunity_transitions import compare_snapshots

T0 = datetime(2026, 11, 30, 12, tzinfo=UTC)


def snapshot(at=T0, **changes):
    return {
        "symbol": "XUSDT",
        "direction": "long",
        "family": "MOMENTUM_EMERGING_LONG",
        "policy": "p1",
        "observed_at": at.isoformat(),
        "relative_strength_6h_pp": "4",
        "turnover_acceleration": "2",
        "price": "100",
        "price_vs_poc_pct": "1",
        "price_vs_ema50_pct": "2",
        "oi_change_1h": "-.02",
        "taker_ratio_1h": "1.1",
        "trigger_distance_pct": "2",
        "remaining_t2_net_r": "2",
        "plan": ["99", "102", "95", "110", "120"],
        **changes,
    }


def test_unchanged_high_reading_is_not_new_acceleration():
    prior = snapshot()
    result = compare_snapshots(snapshot(T0 + timedelta(minutes=15)), prior)
    assert result["status"] == "comparable"
    assert result["features"]["turnover_acceleration"]["delta"] == "0"
    assert result["observations"]["turnover_accelerating"] is False
    changed = compare_snapshots(
        snapshot(
            T0 + timedelta(minutes=15),
            relative_strength_6h_pp="5",
            turnover_acceleration="2.5",
            oi_change_1h=".002",
        ),
        prior,
    )
    assert changed["observations"]["relative_strength_improving"]
    assert changed["observations"]["oi_flush_stabilizing"]


def test_unknown_and_plan_changed_features_never_invent_improvement():
    prior = snapshot()
    current = snapshot(
        T0 + timedelta(minutes=15), oi_change_1h=None, taker_ratio_1h="NaN", plan=["new"]
    )
    result = compare_snapshots(current, prior)
    for name in ("oi_change_1h", "taker_ratio_1h", "trigger_distance_pct", "remaining_t2_net_r"):
        assert result["features"][name]["delta"] is None
    assert result["observations"]["oi_flush_stabilizing"] is None
    for current in (
        snapshot(T0),
        snapshot(T0 - timedelta(seconds=1)),
        snapshot(T0 + timedelta(hours=3)),
        snapshot(T0 + timedelta(minutes=15), policy="other"),
    ):
        result = compare_snapshots(current, prior)
        assert result["status"] != "comparable"
        assert all(f["delta"] is None for f in result["features"].values())


def test_store_restart_and_late_writes_preserve_latest(tmp_path):
    db = tmp_path / "state.sqlite3"
    assert OpportunityTransitionStore(db).observe(snapshot())["status"] == "first_observation"
    latest = snapshot(T0 + timedelta(minutes=15), relative_strength_6h_pp="5")
    assert (
        OpportunityTransitionStore(db).observe(latest)["features"]["relative_strength_6h_pp"][
            "delta"
        ]
        == "1"
    )
    assert OpportunityTransitionStore(db).observe(snapshot())["status"] == "nonincreasing_time"
    result = OpportunityTransitionStore(db).observe(
        snapshot(T0 + timedelta(minutes=30), relative_strength_6h_pp="6")
    )
    assert result["features"]["relative_strength_6h_pp"]["delta"] == "1"


def test_concurrent_observations_remain_bounded_and_monotonic(tmp_path):
    db = tmp_path / "state.sqlite3"
    OpportunityTransitionStore(db).observe(snapshot())
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(
            pool.map(
                lambda n: OpportunityTransitionStore(db).observe(
                    snapshot(T0 + timedelta(seconds=n))
                ),
                range(1, 50),
            )
        )
    with closing(sqlite3.connect(db)) as conn, conn:
        assert conn.execute("SELECT count(*) FROM opportunity_transition_latest").fetchone()[0] == 1
        assert (
            conn.execute("SELECT observed_at FROM opportunity_transition_latest").fetchone()[0]
            == (T0 + timedelta(seconds=49)).isoformat()
        )


def test_telemetry_failure_never_changes_signal_fields(tmp_path):
    candidate = {"symbol": "X", "score": "85", "transition_snapshot": snapshot()}
    invalid = tmp_path / "directory"
    invalid.mkdir()
    attach_transition_evidence([candidate], invalid, "p1")
    assert candidate["transition_evidence"]["status"] == "unavailable"
    assert candidate["score"] == "85"
    unknown = {"symbol": "missing"}
    attach_transition_evidence([unknown], None, "p1")
    assert unknown["transition_evidence"]["status"] == "unavailable"


def test_transition_smoke_performance():
    first = snapshot()
    second = snapshot(T0 + timedelta(minutes=15))
    started = perf_counter()
    for _ in range(5000):
        assert compare_snapshots(second, first)["status"] == "comparable"
    assert perf_counter() - started < 2


def test_capacity_and_retention_are_enforced(tmp_path):
    import json

    db = tmp_path / "state.sqlite3"
    OpportunityTransitionStore(db).observe(snapshot())
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany(
            "INSERT INTO opportunity_transition_latest VALUES (?,?,?)",
            [(str(i), T0.isoformat(), json.dumps(snapshot())) for i in range(2050)],
        )
    OpportunityTransitionStore(db).observe(snapshot(T0 + timedelta(minutes=15)))
    with closing(sqlite3.connect(db)) as conn, conn:
        assert (
            conn.execute("SELECT count(*) FROM opportunity_transition_latest").fetchone()[0] == 2048
        )
    OpportunityTransitionStore(db).observe(snapshot(T0 + timedelta(hours=49)))
    with closing(sqlite3.connect(db)) as conn, conn:
        assert conn.execute("SELECT count(*) FROM opportunity_transition_latest").fetchone()[0] == 1


def test_store_closes_connections_on_success_late_return_and_rollback(tmp_path, monkeypatch):
    import pytest

    import algotrader.application.opportunity_transition_store as module

    original_connect = sqlite3.connect
    opened = []

    def tracked_connect(*args, **kwargs):
        conn = original_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(module.sqlite3, "connect", tracked_connect)
    store = OpportunityTransitionStore(tmp_path / "closed.sqlite3")
    store.observe(snapshot())
    store.observe(snapshot())  # early non-increasing-time return

    def fail_compare(*args):
        raise ValueError("rollback probe")

    monkeypatch.setattr(module, "compare_snapshots", fail_compare)
    with pytest.raises(ValueError, match="rollback probe"):
        store.observe(snapshot(T0 + timedelta(minutes=15)))
    assert len(opened) == 3
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")
    with closing(original_connect(store.path)) as conn:
        assert (
            conn.execute("SELECT observed_at FROM opportunity_transition_latest").fetchone()[0]
            == T0.isoformat()
        )
