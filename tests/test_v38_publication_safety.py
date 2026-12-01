"""Adversarial v3.8 publication/input boundaries, independent of endpoint positivity."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from algotrader.adapters.binance import futures
from algotrader.domain.indicators import snapshot as compute_snapshot
from algotrader.domain.kinetic_readiness import evaluate_v33_local_base_or_flag
from algotrader.domain.models import DerivativesSnapshot, Quote
from algotrader.domain.scan_observations import encode_value
from algotrader.domain.screener_policy import publication_rejection_reasons
from tests.test_alfa_v37_hardening_e2e_perf import T0, _inst, _make_1h_series, _make_4h_series

D = Decimal


@pytest.fixture
def kinetic_inputs():
    inst = _inst()
    hourly = _make_1h_series(
        count=360,
        start_px=D("1"),
        step_pct=D(".0001"),
        last_jump_pct=D(".055"),
        last_vol_mult=D("2.4"),
    )
    four = _make_4h_series(count=200, start_px=D(".95"), step_pct=D(".0004"))
    price = hourly[-1].close
    four[-1] = replace(
        four[-1],
        high=max(four[-1].high, price * D("1.005")),
        low=min(four[-1].low, price * D(".97")),
        close=price,
    )
    quote = Quote(
        inst.id, price * D(".9996"), price * D("1.0004"), price, D("8500000"), observed_at=T0
    )
    deriv = DerivativesSnapshot(
        D(".00005"),
        D(".0002"),
        D("5000000"),
        D(".004"),
        D("1.24"),
        D("85000"),
        D("85000"),
        open_interest_change_4h=D(".011"),
        open_interest_change_7d=D("-.095"),
        taker_buy_sell_ratio_4h=D("1.22"),
        taker_buy_sell_ratio_24h=D("1.10"),
        observed_at=T0,
    )
    return dict(
        inst=inst,
        quote=quote,
        snap_1h=compute_snapshot(hourly),
        closed_1h=hourly,
        closed_4h=four,
        derivatives=deriv,
        macro_multiplier=D(1),
        macro_narrative="test",
        is_btc_cascade=False,
        beta=D(1),
        residual_24h=D(".05"),
        is_discovery_tier=False,
        evaluated_at=T0,
        btc_relative_6h_pp=D("5.2"),
    )


@pytest.mark.parametrize("multiplier", ["1.20", ".80"])
def test_live_price_cannot_authorize_old_kinetic_plan(kinetic_inputs, multiplier):
    assert evaluate_v33_local_base_or_flag(**kinetic_inputs) is not None
    q = kinetic_inputs["quote"]
    changed = replace(
        q, bid=q.bid * D(multiplier), ask=q.ask * D(multiplier), last=q.last * D(multiplier)
    )
    assert evaluate_v33_local_base_or_flag(**{**kinetic_inputs, "quote": changed}) is None


def test_publication_boundary_rechecks_new_quote(kinetic_inputs):
    candidate = evaluate_v33_local_base_or_flag(**kinetic_inputs)
    assert candidate is not None
    q = kinetic_inputs["quote"]
    changed = replace(q, bid=q.bid * D("1.20"), ask=q.ask * D("1.20"), last=q.last * D("1.20"))
    reasons = publication_rejection_reasons(candidate, quote=changed, reference_at=T0)
    assert "kinetic_live_entry_extension" in reasons
    assert "kinetic_live_payoff_unavailable" in reasons


@pytest.mark.parametrize("age", [timedelta(days=2), timedelta(seconds=-6)])
def test_old_and_future_derivatives_do_not_qualify(kinetic_inputs, age):
    d = replace(kinetic_inputs["derivatives"], observed_at=T0 - age)
    assert evaluate_v33_local_base_or_flag(**{**kinetic_inputs, "derivatives": d}) is None


def test_score_reconciles_components_and_conviction_is_independent(kinetic_inputs):
    first = evaluate_v33_local_base_or_flag(**kinetic_inputs)
    stronger = evaluate_v33_local_base_or_flag(**{**kinetic_inputs, "btc_relative_6h_pp": D("7")})
    assert first is not None and stronger is not None and stronger.score > first.score
    b = first.score_breakdown
    expected = (
        b.trend_score * D(".20")
        + b.momentum_score * D(".20")
        + b.derivatives_score * D(".20")
        + b.alpha_score * D(".15")
        + b.volume_score * D(".10")
        + b.structure_score * D(".15")
    )
    assert first.score == expected.quantize(D(".1"))
    assert first.checklist_verification.value_acceptance == (first.current_price >= first.poc_price)
    assert len(first.checklist) == 5 and all(item[1] for item in first.checklist)
    assert first.breakout_readiness_status == "KINETIC_READY"
    assert "component_observed_at" not in encode_value(kinetic_inputs["derivatives"])["fields"]


@pytest.mark.parametrize(
    "bad_component",
    ["premium", "depth", "missing_depth_time", "crossed", "nan", "negative", "unordered"],
)
async def test_adapter_component_integrity_cannot_be_masked_by_fresh_oi(monkeypatch, bad_component):
    ms = int(T0.timestamp() * 1000)

    class Clock:
        @staticmethod
        def now(tz):
            return T0

    class Client:
        async def request(self, method, path, *, params=None):
            premium = {
                "time": ms,
                "lastFundingRate": ".0001",
                "markPrice": "100",
                "indexPrice": "100",
            }
            depth = {"E": ms, "T": ms, "bids": [["100", "1000"]], "asks": [["101", "1000"]]}
            if bad_component == "premium":
                premium["time"] -= 86400000
            if bad_component == "depth":
                depth["T"] -= 86400000
            if bad_component == "missing_depth_time":
                depth.pop("E")
            if bad_component == "crossed":
                depth["asks"] = [["99", "1000"]]
            if bad_component == "nan":
                depth["bids"] = [["NaN", "1000"]]
            if bad_component == "negative":
                depth["bids"] = [["100", "-10"]]
            if bad_component == "unordered":
                depth["bids"] = [["98", "100"], ["99", "100"]]
            return {
                "/fapi/v1/premiumIndex": premium,
                "/fapi/v1/openInterest": {"time": ms, "openInterest": "1000"},
                "/futures/data/openInterestHist": [
                    {"timestamp": ms - i * 3600000, "sumOpenInterest": str(1000 - i)}
                    for i in range(169)
                ],
                "/futures/data/takerlongshortRatio": [
                    {"timestamp": ms - i * 3600000, "buyVol": "120", "sellVol": "100"}
                    for i in range(1, 27)
                ],
                "/fapi/v1/depth": depth,
            }[path]

    monkeypatch.setattr(futures, "datetime", Clock)
    result = await futures.BinanceUsdmAdapter(Client()).derivatives_snapshot(_inst())
    assert result.degraded_telemetry
    assert not result.is_fresh_at(T0)


async def test_real_evaluator_wires_opt_in_graduation_without_bypassing_five_gates(
    kinetic_inputs, monkeypatch
):
    from algotrader.adapters.external.models import MacroSentimentContext
    from algotrader.application import crypto_screener
    from algotrader.config import Settings
    from algotrader.domain.crypto_screener_models import ScreenerMode
    from algotrader.domain.kinetic_readiness import KineticAssessment
    from algotrader.domain.models import Direction
    from algotrader.domain.spot_lead import assess_spot_lead
    from tests.test_kinetic_readiness import _make_opp
    from tests.test_spot_coil_graduation import inputs

    base = kinetic_inputs
    price = base["quote"].mid
    trigger = price / D("1.005")
    bars = inputs()
    offset = T0 - bars[-1].closed_at
    bars = [
        replace(
            b,
            opened_at=b.opened_at + offset,
            closed_at=b.closed_at + offset,
            open=b.open * trigger / D("1.005"),
            high=b.high * trigger / D("1.005"),
            low=b.low * trigger / D("1.005"),
            close=b.close * trigger / D("1.005"),
        )
        for b in bars
    ]
    # The closed candle proves crossing; the separately supplied quote establishes current entry.
    evidence = assess_spot_lead(bars, bars, now=T0)
    core = replace(
        _make_opp(wait_dip=True),
        instrument=base["inst"],
        breakout_trigger=trigger,
        suggested_stop=price * D(".96"),
        breakout_stop=price * D(".96"),
        suggested_targets=(price * D("1.08"), price * D("1.15"), price * D("1.20")),
        evaluated_at=T0,
    )
    settings = Settings(
        _env_file=None,
        kinetic_ignition_v33_enabled=True,
        kinetic_scout_15m_enabled=True,
        coil_trigger_15m_enabled=True,
    )
    engine = crypto_screener.CryptoOpportunityScreener(
        settings,
        evaluated_at=T0,
        coil_trigger_context={base["inst"].id.symbol: (bars, evidence, trigger)},
    )
    monkeypatch.setattr(engine, "_score_accumulation_setup", lambda **kwargs: core)
    monkeypatch.setattr(
        crypto_screener,
        "assess_kinetic_readiness",
        lambda *args, **kwargs: KineticAssessment(False, "WATCHLIST_COIL", D(1), "waiting"),
    )
    kwargs = dict(
        inst=base["inst"],
        quote=base["quote"],
        market=None,
        derivatives_port=None,
        btc_candles=base["closed_1h"],
        macro_context=MacroSentimentContext(),
        mode=ScreenerMode.ALL,
        target_direction=Direction.LONG,
        preloaded_candles=(base["closed_1h"], base["closed_4h"], ()),
        explicit_derivatives=base["derivatives"],
    )
    result = await engine._evaluate_single(**kwargs)
    assert result and result[0].kinetic_reason == "confirmed_15m_coil_cross_with_aligned_spot_flow"
    core = replace(core, checklist=core.checklist[:-1])
    failed = await engine._evaluate_single(**kwargs)
    assert failed and failed[0].publication_lane == "WATCHLIST_COIL"


async def test_long_scan_refreshes_only_selected_quotes_and_does_not_relabel_failures(
    kinetic_inputs,
):
    from unittest.mock import AsyncMock

    from algotrader.application.quote_refresh import refresh_deep_quotes

    q = kinetic_inputs["quote"]
    inst = kinetic_inputs["inst"]
    old = replace(q, observed_at=T0 - timedelta(minutes=2))
    market = AsyncMock()
    market.quotes.return_value = [q]
    fresh, requested = await refresh_deep_quotes(market, [inst], {inst.id.symbol: old}, T0)
    assert requested and fresh[inst.id.symbol] == q
    market.quotes.assert_awaited_once_with((inst,))
    _, requested = await refresh_deep_quotes(market, [inst], fresh, T0)
    assert not requested
    market.quotes.side_effect = TimeoutError("outage")
    failed, requested = await refresh_deep_quotes(market, [inst], {inst.id.symbol: old}, T0)
    assert (
        requested
        and failed[inst.id.symbol] == old
        and not failed[inst.id.symbol].is_fresh_at(T0, max_age_seconds=60)
    )
