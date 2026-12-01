"""Adversarial family activation, real evaluator routing and bounded performance."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from time import perf_counter

import pytest

from algotrader.domain.crypto_screener_models import SetupLabel
from algotrader.domain.family_activation import assess_family_activation
from algotrader.domain.kinetic_readiness import evaluate_v33_local_base_or_flag
from tests.test_v38_publication_safety import kinetic_inputs  # noqa: F401


@pytest.fixture
def inputs(request):
    source = request.getfixturevalue("kinetic_inputs")
    opp = evaluate_v33_local_base_or_flag(**source)
    assert opp is not None
    bars = list(source["closed_1h"])
    bars[-6:] = [replace(b, quote_volume=b.quote_volume * D("2")) for b in bars[-6:]]
    return opp, source["quote"], bars, source["derivatives"], source["evaluated_at"]


def assess(inputs, label=SetupLabel.MOMENTUM_EMERGING_LONG, **changes):
    opp, q, bars, d, now = inputs
    return assess_family_activation(
        replace(opp, setup_label=label),
        q,
        bars,
        d,
        now=now,
        relative_strength_6h_pp=D("5.2"),
        prior_lane="WATCHLIST_COIL",
        **changes,
    )


@pytest.mark.parametrize(
    "label",
    [
        SetupLabel.COIL_SPRING_LONG,
        SetupLabel.VCP_COMPRESSION_LONG,
        SetupLabel.MOMENTUM_EMERGING_LONG,
        SetupLabel.BREAKOUT_LONG,
    ],
)
def test_confirmed_families_have_futures_only_path(inputs, label):
    result = assess(inputs, label)
    assert result["lane"] == "ON_RADAR", result
    assert result["available"] and all(result["checks"].values())
    assert result["prior_lane"] == "WATCHLIST_COIL"


def test_recovery_requires_its_pivot_and_stronger_positioning(inputs):
    assert assess(inputs, SetupLabel.RECOVERY_RECLAIM_LONG)["lane"] == "WATCHLIST_COIL"
    opp, q, bars, d, now = inputs
    recovered = replace(
        opp,
        setup_label=SetupLabel.RECOVERY_RECLAIM_LONG,
        breakout_trigger=bars[-1].close * D(".999"),
    )
    result = assess_family_activation(
        recovered,
        q,
        bars,
        replace(d, open_interest_change_1h=D(".008"), open_interest_change_4h=D(".02")),
        now=now,
        relative_strength_6h_pp=D(5),
        prior_lane="WATCHLIST_COIL",
    )
    assert result["lane"] == "ON_RADAR"


def test_unavailable_weak_chasing_and_failed_gates_never_activate(inputs):
    opp, q, bars, d, now = inputs

    def call(o=opp, quote=q, history=bars, deriv=d, reference=now):
        return assess_family_activation(
            o,
            quote,
            history,
            deriv,
            now=reference,
            relative_strength_6h_pp=D(5),
            prior_lane="ON_RADAR",
        )

    for deriv in (
        None,
        replace(d, taker_buy_sell_ratio=None),
        replace(d, taker_buy_sell_ratio=D(".8")),
        replace(d, open_interest_change_1h=D("-.03")),
        replace(d, observed_at=now - timedelta(hours=2)),
    ):
        assert call(deriv=deriv)["lane"] == "WATCHLIST_COIL"
    assert (
        call(quote=replace(q, observed_at=now - timedelta(minutes=2)))["lane"] == "WATCHLIST_COIL"
    )
    assert call(o=replace(opp, checklist=opp.checklist[:-1]))["lane"] == "WATCHLIST_COIL"
    assert call(o=replace(opp, breakout_trigger=q.mid * D("1.3")))["lane"] == "WATCHLIST_COIL"
    assert (
        call(o=replace(opp, suggested_targets=(q.mid * D("1.001"), q.mid * D("1.002"))))["lane"]
        == "WATCHLIST_COIL"
    )
    assert call(o=replace(opp, atr14=D("NaN")))["lane"] == "WATCHLIST_COIL"
    assert call(history=bars[:-1])["lane"] == "WATCHLIST_COIL"
    assert (
        call(history=[*bars[:-1], replace(bars[-1], closed_at=now + timedelta(seconds=1))])["lane"]
        == "WATCHLIST_COIL"
    )
    assert (
        call(history=[*bars[:-1], replace(bars[-1], high=bars[-1].close * D("1.2"))])["lane"]
        == "WATCHLIST_COIL"
    )
    assert assess(inputs, btc_cascade=True)["lane"] == "WATCHLIST_COIL"


def test_unknown_family_is_not_a_broad_below_ema_exception(inputs):
    assert assess(inputs, SetupLabel.SQUEEZE_LONG)["lane"] == "WATCHLIST_COIL"


def test_family_activation_smoke_and_performance(inputs):
    start = perf_counter()
    for _ in range(2000):
        assert assess(inputs)["lane"] == "ON_RADAR"
    assert perf_counter() - start < 2


async def test_real_evaluator_routes_family_policy_without_changing_risk_plan(request, monkeypatch):
    from algotrader.adapters.external.models import MacroSentimentContext
    from algotrader.application.crypto_screener import CryptoOpportunityScreener
    from algotrader.config import Settings
    from algotrader.domain.crypto_screener_models import ScreenerMode
    from algotrader.domain.models import Direction

    source = request.getfixturevalue("kinetic_inputs")
    core = evaluate_v33_local_base_or_flag(**source)
    assert core is not None
    settings = Settings(
        _env_file=None, kinetic_ignition_v33_enabled=True, family_activation_enabled=True
    )
    engine = CryptoOpportunityScreener(
        settings, evaluated_at=source["evaluated_at"], feature_contract="discovery_v2"
    )
    monkeypatch.setattr(engine, "_score_accumulation_setup", lambda **kwargs: core)
    btc = [
        replace(b, open=D(100), high=D(101), low=D(99), close=D(100)) for b in source["closed_1h"]
    ]
    kwargs = dict(
        inst=source["inst"],
        quote=source["quote"],
        market=None,
        derivatives_port=None,
        btc_candles=btc,
        macro_context=MacroSentimentContext(),
        mode=ScreenerMode.ALL,
        target_direction=Direction.LONG,
        explicit_derivatives=source["derivatives"],
    )
    quiet = await engine._evaluate_single(
        **kwargs, preloaded_candles=(source["closed_1h"], source["closed_4h"], ())
    )
    assert quiet and quiet[0].activation_evidence is not None
    assert quiet[0].publication_lane == "WATCHLIST_COIL"
    active = list(source["closed_1h"])
    active[-6:] = [replace(b, quote_volume=b.quote_volume * D("2")) for b in active[-6:]]
    result = await engine._evaluate_single(
        **kwargs, preloaded_candles=(active, source["closed_4h"], ())
    )
    assert result and result[0].publication_lane == "ON_RADAR", result
    assert (
        result[0].suggested_stop == core.suggested_stop
        and result[0].suggested_targets == core.suggested_targets
    )
    assert result[0].score == core.score and result[0].checklist == core.checklist
    assert (
        result[0].as_dict()["activation_evidence"]["policy"] == "family-activation-v3-phase-aware"
    )


def test_default_off_and_configuration_dependencies():
    from algotrader.config import Settings
    from algotrader.domain.screener_policy import screening_policy_version_for

    assert not Settings(_env_file=None).family_activation_enabled
    with pytest.raises(ValueError):
        Settings(_env_file=None, family_activation_enabled=True)
    enabled = Settings(
        _env_file=None, kinetic_ignition_v33_enabled=True, family_activation_enabled=True
    )
    assert screening_policy_version_for(enabled).startswith("alfa-v3.10-family-activation-3")


def test_reason_string_is_not_authority_for_spot_confirmation(inputs):
    opp, q, bars, d, now = inputs
    forged = replace(
        opp,
        setup_label=SetupLabel.COIL_SPRING_LONG,
        kinetic_reason="confirmed_15m_coil_cross_with_aligned_spot_flow",
    )
    quiet = [replace(b, quote_volume=D("1000")) for b in bars]
    result = assess_family_activation(
        forged, q, quiet, d, now=now, relative_strength_6h_pp=D(5), prior_lane="WATCHLIST_COIL"
    )
    assert result["lane"] == "WATCHLIST_COIL"
    assert result["checks"]["volume_activation"] is False


def test_extension_uses_the_planned_entry_not_a_different_hourly_close(inputs):
    opp, q, bars, d, now = inputs
    price = q.mid * D("1.01")
    quote = replace(q, bid=price * D(".9996"), ask=price * D("1.0004"), last=price)
    planned = replace(opp, suggested_entry=price, atr14=D(".001"))
    result = assess_family_activation(
        planned, quote, bars, d, now=now, relative_strength_6h_pp=D(5), prior_lane="ON_RADAR"
    )
    assert result["checks"]["limited_live_extension"] is True
    stale = replace(planned, suggested_entry=price * D(".95"))
    result = assess_family_activation(
        stale, quote, bars, d, now=now, relative_strength_6h_pp=D(5), prior_lane="ON_RADAR"
    )
    assert result["checks"]["limited_live_extension"] is False
    assert result["lane"] == "WATCHLIST_COIL"


def test_established_continuation_can_hold_support_without_second_new_high(inputs):
    opp, q, bars, d, now = inputs
    history = list(bars)
    level = history[-1].close
    for n in (-3, -2, -1):
        history[n] = replace(
            history[n],
            open=level * D("1.002"),
            high=level * D("1.006"),
            low=level * D(".994"),
            close=level * D(".998"),
        )
    price = history[-1].close
    quote = replace(q, bid=price * D(".9996"), ask=price * D("1.0004"), last=price)
    candidate = replace(opp, setup_label=SetupLabel.CONTINUATION_LONG)
    evidence = assess_family_activation(
        candidate,
        quote,
        history,
        d,
        now=now,
        relative_strength_6h_pp=D(5),
        prior_lane="WATCHLIST_COIL",
    )
    assert history[-1].close < max(b.high for b in history[-6:-1])
    assert evidence["lane"] == "ON_RADAR", evidence
    assert evidence["features"]["phase"] == "established_break_holding_support"
    weak = assess_family_activation(
        candidate,
        quote,
        history,
        replace(d, taker_buy_sell_ratio=D(".8")),
        now=now,
        relative_strength_6h_pp=D(5),
        prior_lane="ON_RADAR",
    )
    assert weak["lane"] == "WATCHLIST_COIL"
    incomplete = assess_family_activation(
        candidate,
        quote,
        history[-24:],
        d,
        now=now,
        relative_strength_6h_pp=D(5),
        prior_lane="ON_RADAR",
    )
    assert incomplete["lane"] == "WATCHLIST_COIL"
    malformed = list(history)
    malformed[0] = replace(malformed[0], opened_at=malformed[0].opened_at.replace(tzinfo=None))
    unknown = assess_family_activation(
        candidate, quote, malformed, d, now=now, relative_strength_6h_pp=D(5), prior_lane="ON_RADAR"
    )
    assert unknown["lane"] == "WATCHLIST_COIL"
    # A weak first breakout must not masquerade as an established continuation.
    fresh_only = list(history)
    prior_high = max(b.high for b in fresh_only[-12:-6])
    for n in range(-6, -1):
        fresh_only[n] = replace(
            fresh_only[n],
            open=prior_high * D(".999"),
            high=prior_high,
            low=prior_high * D(".997"),
            close=prior_high * D(".999"),
        )
    fresh_only[-1] = replace(fresh_only[-1], high=price * D("1.10"))
    first_break = assess_family_activation(
        candidate,
        quote,
        fresh_only,
        d,
        now=now,
        relative_strength_6h_pp=D(5),
        prior_lane="ON_RADAR",
    )
    assert first_break["checks"]["phase_price_confirmation"] is False
    assert first_break["lane"] == "WATCHLIST_COIL"
    damaged = list(history)
    damaged[-1] = replace(damaged[-1], low=min(b.low for b in history[-6:-3]) * D(".99"))
    failed = assess_family_activation(
        candidate, quote, damaged, d, now=now, relative_strength_6h_pp=D(5), prior_lane="ON_RADAR"
    )
    assert failed["lane"] == "WATCHLIST_COIL"
