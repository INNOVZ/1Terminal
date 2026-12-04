from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from algotrader.domain.models import Candle
from algotrader.domain.post_blowoff_unwind_watch import BREAKDOWN_RULE_VERSION
from scripts.research_pbu_entry_timing import INTERVAL, compare_entry_times
from scripts.research_pbu_filter_comparison import metrics

D = Decimal
T0 = datetime(2026, 11, 29, tzinfo=UTC)


def example():
    bars = []
    for index, (op, hi, lo, cl) in enumerate(
        [(100, 102, 99, 101), (100, 101, 97, 98), (98, 99, 96, 97), (98, 99, 97, 98),
         (98, 100, 96, 97), (97, 98, 80, 85), (85, 88, 84, 87), (87, 89, 86, 88)]
    ):
        start = T0 + index * INTERVAL
        bars.append(Candle(start, start + INTERVAL - timedelta(milliseconds=1),
                           D(op), D(hi), D(lo), D(cl), D(1),
                           quote_volume=D(100), taker_buy_quote_volume=D(40)))
    episode = {
        "enrolled_at": T0.isoformat(), "expires_at": (T0 + 8 * INTERVAL).isoformat(),
        "entry_price": "100", "stop_price": "105", "target_price": "85",
        "breakdown_trigger": {"rule_version": BREAKDOWN_RULE_VERSION},
        "breakdown_observation": {
            "observed_at": (T0 + 4 * INTERVAL).isoformat(),
            "bar_closed_at": bars[3].closed_at.isoformat(), "close_price": "98",
        },
    }
    return episode, bars


def test_timing_reanchors_after_closed_bars_at_common_expiry():
    episode, bars = example()
    result = compare_entry_times(episode, bars)
    assert result["hourly_rejection"]["state"] == "target_reached"
    assert result["lower_high_15m"]["delay_hours"] == 0.5
    assert result["hourly_breakdown"]["delay_hours"] == 1.0
    assert result["lower_high_15m"]["modeled_entry"] == "97.97550"
    assert result["hourly_rejection"]["net_r"] > result["lower_high_15m"]["net_r"]


def test_timing_does_not_certify_gaps_ambiguous_barriers_or_pre_entry_hits():
    episode, bars = example()
    assert all(value["status"] == "intraday_coverage_unknown"
               for value in compare_entry_times(episode, bars[1:]).values())
    with_gap = [*bars[:2], bars[1], *bars[3:]]
    assert compare_entry_times(episode, with_gap)["hourly_rejection"]["status"] == "intraday_coverage_unknown"
    ambiguous = [*bars[:5], replace(bars[5], high=D(106)), *bars[6:]]
    result = compare_entry_times(episode, ambiguous)
    assert all(value["state"] == "intrabar_order_unknown" and "net_r" not in value for value in result.values())
    early_target = [bars[0], replace(bars[1], low=D(84)), *bars[2:]]
    result = compare_entry_times(episode, early_target)
    assert result["lower_high_15m"]["status"] == "original_barrier_before_confirmation"
    assert result["hourly_breakdown"]["status"] == "original_barrier_before_confirmation"


def test_timing_report_keeps_missing_coverage_unassessable():
    episode, _ = example()
    result = compare_entry_times(episode, [])
    summary = metrics([{**result, "control": result["hourly_rejection"]}], "hourly_breakdown")
    assert summary["unassessable"] == 1
    assert summary["positive_rate_pct"] is None
    assert summary["known_r_per_observed_opportunity"] is None
    assert summary["omitted_control_winners"] == summary["omitted_control_stops"] == 0
