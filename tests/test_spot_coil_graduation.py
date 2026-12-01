"""Independent closed-bar/spot alignment and graduation adversarial cases."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from algotrader.config import Settings
from algotrader.domain.coil_graduation import confirmed_coil_cross, graduate_coil
from algotrader.domain.models import Candle, Quote
from algotrader.domain.spot_lead import assess_spot_lead
from tests.test_kinetic_readiness import _make_opp

D = Decimal
NOW = datetime(2026, 11, 29, 6, 16, tzinfo=UTC)


def inputs():
    end = NOW.replace(minute=15)
    bars = []
    for i in range(96):
        close_at = end - timedelta(minutes=15 * (95 - i))
        q = D("2000") if i >= 72 else D("1000")
        bars.append(
            Candle(
                close_at - timedelta(minutes=15),
                close_at,
                D("1"),
                D("1.01"),
                D(".99"),
                D("1"),
                q,
                q,
                taker_buy_volume=q * D(".6"),
                taker_buy_quote_volume=q * D(".6"),
            )
        )
    bars[-1] = replace(bars[-1], open=D("1"), low=D(".999"), high=D("1.012"), close=D("1.011"))
    return bars


def test_aligned_flow_is_available_and_bounded_not_causal():
    bars = inputs()
    ev = assess_spot_lead(bars, bars, now=NOW)
    assert ev.available and ev.supportive
    assert ev.spot_va6 == D("2") and ev.spot_taker_ratio_1h == D("1.5")
    assert ev.spot_quote_share_6h == D(".5")
    assert ev.spot_aggressor_balance_6h == ev.perp_aggressor_balance_6h == D(".2")


def test_observed_zero_volume_bar_is_valid_but_zero_baseline_is_unavailable():
    bars=inputs()
    bars[0]=replace(bars[0],quote_volume=D(0),taker_buy_quote_volume=D(0))
    assert assess_spot_lead(bars,bars,now=NOW).available
    zeros=[replace(b,quote_volume=D(0),taker_buy_quote_volume=D(0)) for b in bars]
    assert not assess_spot_lead(zeros,bars,now=NOW).available


@pytest.mark.parametrize(
    "corruption", ["missing", "duplicate", "future", "negative", "nan", "mismatch", "stale"]
)
def test_bad_spot_data_never_becomes_confirmation(corruption):
    bars = inputs()
    spot = list(bars)
    now = NOW
    if corruption == "missing":
        spot = spot[1:]
    if corruption == "duplicate":
        spot[-2] = spot[-1]
    if corruption == "future":
        spot[-1] = replace(spot[-1], closed_at=NOW + timedelta(seconds=1))
    if corruption == "negative":
        spot[-1] = replace(spot[-1], taker_buy_quote_volume=D("-1"))
    if corruption == "nan":
        spot[-1] = replace(spot[-1], quote_volume=D("NaN"))
    if corruption == "mismatch":
        spot = [
            replace(
                b,
                opened_at=b.opened_at - timedelta(seconds=1),
                closed_at=b.closed_at - timedelta(seconds=1),
            )
            for b in spot
        ]
    if corruption == "stale":
        now += timedelta(hours=1)
    assert not assess_spot_lead(spot, bars, now=now).available


def test_graduation_requires_current_gates_exact_trigger_flow_and_payoff():
    bars = inputs()
    trigger = D("1.005")
    opp = replace(
        _make_opp(wait_dip=True),
        breakout_trigger=trigger,
        suggested_stop=D(".98"),
        breakout_stop=D(".98"),
        suggested_targets=(D("1.07"), D("1.12"), D("1.16")),
    )
    quote = Quote(
        opp.instrument.id, D("1.0109"), D("1.0111"), D("1.011"), D("5000000"), observed_at=NOW
    )
    ev = assess_spot_lead(bars, bars, now=NOW)
    assert confirmed_coil_cross(bars, trigger, now=NOW)
    promoted = graduate_coil(opp, quote, bars, ev, frozen_trigger=trigger, now=NOW)
    assert promoted is not None and promoted.publication_lane == "ON_RADAR"
    assert promoted.suggested_entry == quote.mid and promoted.breakout_trigger == trigger
    assert promoted.score == opp.score and promoted.checklist == opp.checklist
    assert promoted.breakout_readiness_status == "KINETIC_READY"
    assert (
        graduate_coil(
            opp, quote, bars, replace(ev, available=False), frozen_trigger=trigger, now=NOW
        )
        is None
    )
    assert graduate_coil(opp, quote, bars, ev, frozen_trigger=D("1.004"), now=NOW) is None
    assert (
        graduate_coil(
            replace(opp, checklist=opp.checklist[:-1]),
            quote,
            bars,
            ev,
            frozen_trigger=trigger,
            now=NOW,
        )
        is None
    )
    assert (
        graduate_coil(
            opp,
            replace(quote, observed_at=NOW - timedelta(minutes=2)),
            bars,
            ev,
            frozen_trigger=trigger,
            now=NOW,
        )
        is None
    )
    assert (
        graduate_coil(
            replace(opp, suggested_targets=(D("1.012"), D("1.013"))),
            quote,
            bars,
            ev,
            frozen_trigger=trigger,
            now=NOW,
        )
        is None
    )


def test_cross_is_not_a_wick_or_unchanged_above_trigger():
    bars = inputs()
    assert not confirmed_coil_cross(bars, D("1.012"), now=NOW)
    assert not confirmed_coil_cross(bars, D(".99"), now=NOW)
    assert not confirmed_coil_cross(bars, D(".9"), now=NOW)
    assert not confirmed_coil_cross(bars, D("1.005"), now=NOW + timedelta(hours=1))


def test_new_track_is_default_off_and_requires_scout():
    assert not Settings(_env_file=None).coil_trigger_15m_enabled
    with pytest.raises(ValueError):
        Settings(_env_file=None, coil_trigger_15m_enabled=True)
