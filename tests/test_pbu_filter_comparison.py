from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from algotrader.domain.models import Candle
from algotrader.domain.post_blowoff_unwind_watch import BREAKDOWN_RULE_VERSION
from scripts.research_pbu_filter_comparison import (
    compare_episode,
    metrics,
    rebound_decision,
    structural_result,
)

D = Decimal
T0 = datetime(2026, 11, 20, tzinfo=UTC)
HOUR = timedelta(hours=1)


def bar(hour: int) -> Candle:
    start = T0 + hour * HOUR
    return Candle(start, start + HOUR - timedelta(milliseconds=1), D("100"), D("102"), D("97"),
                  D("99"), D("1"), quote_volume=D("100"), taker_buy_quote_volume=D("52"))


def opportunity() -> dict:
    return {
        "episode_id": "fixture", "symbol": "TESTUSDT", "base_asset": "TEST",
        "enrolled_at": T0.isoformat(), "expires_at": (T0 + 24 * HOUR).isoformat(),
        "resolved_at": (T0 + 24 * HOUR).isoformat(), "stop_price": "105", "target_price": "85",
        "atr_1h": "2", "realized_r": 0.1, "state": "expired_24h", "rel_ret_6h_vs_btc": 3.0,
        "breakdown_trigger": {"rule_version": BREAKDOWN_RULE_VERSION},
        "breakdown_observation": {
            "observed_at": (T0 + HOUR).isoformat(), "bar_closed_at": bar(0).closed_at.isoformat(),
            "close_price": "99",
        },
    }


def test_structural_reanchors_after_confirmation_and_excludes_out_of_horizon_candles():
    episode = opportunity()
    bars = [bar(h) for h in range(25)]
    bars[24] = replace(bars[24], low=D("80"))
    result = structural_result(episode, bars)
    assert result["state"] == "expired_24h"
    assert result["modeled_entry"] == "98.97525"
    assert result["delay_hours"] == 1
    assert result["net_r"] < 0
    bars[0] = replace(bars[0], close=D("98"))
    assert structural_result(episode, bars)["status"] == "entry_quote_unknown"


@pytest.mark.parametrize("state", ["confirmation_late", "thesis_ended_before_confirmation", "remaining_net_rr_below_floor"])
def test_structural_rejects_late_stopped_or_overextended_entries(state):
    episode = opportunity()
    if state == "confirmation_late":
        episode["breakdown_observation"].update(
            observed_at=(T0 + 5 * HOUR).isoformat(), bar_closed_at=bar(4).closed_at.isoformat(),
        )
    elif state == "thesis_ended_before_confirmation":
        episode["resolved_at"] = (T0 + HOUR).isoformat()
    else:
        episode["target_price"] = "97"
    assert structural_result(episode, [bar(h) for h in range(24)])["status"] == state


def test_rebound_requires_both_features_and_uses_only_the_closed_signal_bar():
    closed_bar = bar(-1)
    assert rebound_decision(D("3"), closed_bar)[0] == "rebound_withheld"
    assert rebound_decision(D("2.99"), closed_bar)[0] == "entered"
    assert rebound_decision(D("3"), replace(closed_bar, taker_buy_quote_volume=D("50")))[0] == "entered"
    missing = compare_episode(opportunity(), [bar(h) for h in range(25)], "fixture")
    assert missing["rebound"]["status"] == "rebound_inputs_unknown"
    assert metrics([missing], "rebound")["known_r_per_observed_opportunity"] is None
    known = compare_episode(opportunity(), [bar(h) for h in range(-1, 25)], "fixture")
    assert known["rebound"]["status"] == "rebound_withheld"
    assert metrics([known], "rebound")["omitted_control_winners"] == 1
