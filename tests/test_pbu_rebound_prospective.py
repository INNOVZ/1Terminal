"""Regression coverage for prospective PBU comparison enrollment and reporting."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from algotrader.domain.models import Candle
from algotrader.domain.pbu_outcome_minutes import HOUR, MINUTE_OUTCOME_VERSION
from algotrader.domain.pbu_rebound import (
    REBOUND_VERSION,
    PbuReboundEvidence,
    capture_rebound_evidence,
)
from algotrader.domain.post_blowoff_unwind_watch import PbuWatchEpisode, PbuWatchState
from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore
from scripts.research_pbu_rebound_prospective import main, report

D = Decimal
T0 = datetime(2026, 12, 4, 9, tzinfo=UTC)


def test_rebound_uses_aligned_closed_hour_and_historical_rounding() -> None:
    bars = [
        Candle(
            T0 - index * HOUR, T0 - (index - 1) * HOUR - timedelta(milliseconds=1),
            D("1"), D("1"), D("1"), D("1"), D("205"),
            quote_volume=D("205"), taker_buy_quote_volume=D("105"),
        )
        for index in range(7, 0, -1)
    ]
    running = replace(bars[-1], opened_at=T0, closed_at=T0 + HOUR, closed=False)
    evidence = capture_rebound_evidence(D("2.996"), [*bars, running], bars, T0)
    assert evidence.decision == "rebound_withheld"
    assert evidence.relative_pp == D("3.00")
    assert evidence.taker_buy_sell_ratio == D("1.05")
    assert evidence.signal_bar_closed_at == bars[-1].closed_at

    assert capture_rebound_evidence(D("3"), bars, bars[:-1], T0).decision == "rebound_inputs_unknown"
    assert capture_rebound_evidence(D("3"), [*bars, bars[-1]], bars, T0).signal_bar_closed_at is None
    no_flow = [*bars[:-1], replace(bars[-1], taker_buy_quote_volume=D("0"))]
    assert capture_rebound_evidence(D("3"), no_flow, bars, T0).decision == "rebound_inputs_unknown"


def test_report_pairs_only_versioned_measured_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    withheld = PbuReboundEvidence(REBOUND_VERSION, D("3"), D("1.05"), T0)
    entered = replace(withheld, relative_pp=D("2"))
    ep = PbuWatchEpisode(
        "stop", "STOPUSDT", "STOP", PbuWatchState.STOP_BREACHED,
        T0, T0 + 24 * HOUR, T0 + 2 * HOUR,
        D(1), D("1.1"), D("0.8"), D("0.05"), D("0.1"), D(40), D(-20), D("0.2"),
        D(20_000_000), D("1.1"),
        rebound_evidence=withheld, outcome_measurement_version=MINUTE_OUTCOME_VERSION, realized_r=D("-1.1"),
    )
    rows = [
        ep,
        replace(ep, episode_id="winner", symbol="WINUSDT", state=PbuWatchState.TARGET_REACHED, realized_r=D("2.0")),
        replace(ep, episode_id="kept", symbol="KEPTUSDT", rebound_evidence=entered,
                state=PbuWatchState.TARGET_REACHED, realized_r=D("3")),
        replace(ep, episode_id="unknown", symbol="UNKNOWNUSDT",
                rebound_evidence=replace(withheld, taker_buy_sell_ratio=None)),
        replace(ep, episode_id="legacy-outcome", symbol="OLDUSDT", outcome_measurement_version=None),
        replace(ep, episode_id="legacy-episode", symbol="OLDERUSDT", rebound_evidence=None),
        replace(ep, episode_id="unmeasured", symbol="MISSUSDT", coverage_complete=False),
        replace(ep, episode_id="active", symbol="ACTIVEUSDT", state=PbuWatchState.WATCHING),
    ]
    db = tmp_path / "ledger.sqlite3"
    store = PostBlowoffUnwindWatchStore(db)
    outside_window = replace(ep, episode_id="outside", enrolled_at=T0 + HOUR)
    store.save_cycle({"cycle_id": "cycle", "evaluated_at": T0.isoformat()}, [*rows, outside_window])
    output = tmp_path / "report.json"
    monkeypatch.setattr(
        "sys.argv", ["report", "--ledger", str(db), "--from", T0.isoformat(),
                     "--to", (T0 + HOUR).isoformat(), "--output", str(output)],
    )
    main()
    result = json.loads(output.read_text())
    assert result["counts"] == {
        "captured": 7, "entered": 1, "ledger_episodes": 8, "measured": 4,
        "outcome_policy_unavailable": 1, "outcome_unmeasured": 1, "pending": 1,
        "rebound_inputs_unknown": 1, "rebound_withheld": 5, "uncaptured": 1,
    }
    assert result["paired"] == {
        "baseline_net_r_sum": "3.9", "baseline_positive": 2, "measured": 3, "net_r_delta": "-0.9",
        "negative_net_r_episodes_withheld": 1, "positive_net_r_episodes_withheld": 1,
        "rebound_net_r_sum_no_reallocation": "3", "rebound_positive": 1,
        "stopped_episodes_withheld": 1, "would_enter": 1, "would_withhold": 2,
    }
    assert result["performance_claims_permitted"] is False
    assert report([])["paired"]["net_r_delta"] is None
    with pytest.raises(FileExistsError):
        main()
