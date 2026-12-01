"""Real retention and immediate-label simulation contracts for offline evidence."""

from datetime import UTC, datetime

from scripts.research_early_recovery_replay import simulate_5m_barriers
from scripts.verify_alfa_v33_replay import reconcile_frame
from tests.test_kinetic_readiness import _make_opp


async def test_missing_archived_incumbent_is_unknown_not_a_manufactured_failed_gate():
    previous = _make_opp(wait_dip=False).as_dict()
    events = []
    result = await reconcile_frame(
        {previous["symbol"]: previous},
        {},
        {"inputs": (), "source_quotes": ()},
        datetime(2026, 11, 29, tzinfo=UTC),
        events,
    )
    assert previous["symbol"] in result
    assert events and all(e.get("retained") is True for e in events)
    assert all(e.get("data_status") == "unavailable" for e in events)
    assert all(e["reason"] != "radar_gates_degraded" for e in events)
    assert all(c["status"] == "unknown" for c in result[previous["symbol"]]["checklist"])


def test_executable_sampled_barrier_is_active_at_publication_without_a_retest():
    result = simulate_5m_barriers(
        sym="X",
        t0_ep=0,
        direction="long",
        execution_mode="EXECUTABLE",
        entry=100,
        stop=95,
        t1=110,
        setup_label="MOMENTUM_EMERGING_LONG",
        traj={"X": [(300, 103), (600, 111)]},
    )
    assert result["triggered"] and result["status"] == "target_1_before_stop"
