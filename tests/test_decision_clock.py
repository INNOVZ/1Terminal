"""Delayed acquisition uses decision time; strict future-data checks remain intact."""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from algotrader.adapters.external.models import MacroSentimentContext
from algotrader.application import crypto_screener, scan_recording
from algotrader.application.crypto_screener import CryptoOpportunityScreener
from algotrader.application.scan_recording import capture_scan
from algotrader.application.scan_replay import replay_scan
from algotrader.config import Settings
from algotrader.domain.crypto_screener_models import ScreenerMode
from algotrader.domain.kinetic_readiness import evaluate_v33_local_base_or_flag
from algotrader.domain.models import Direction
from tests.test_v38_publication_safety import kinetic_inputs


def inputs(monkeypatch):
    source = kinetic_inputs.__wrapped__()
    now = source["evaluated_at"]
    state = {"at": now}
    core = evaluate_v33_local_base_or_flag(**source)
    assert core is not None
    scored = []

    def score(self, **kwargs):
        if kwargs["derivatives"] is not None:
            scored.append(kwargs["derivatives"])
        return core

    monkeypatch.setattr(CryptoOpportunityScreener, "_score_accumulation_setup", score)
    market = AsyncMock()
    market.instruments.return_value = [source["inst"]]
    market.quotes.return_value = [source["quote"]]

    async def candles(inst, interval, limit):
        state["at"] = now + timedelta(seconds=10)
        return (
            source["closed_1h"]
            if interval == "1h"
            else source["closed_4h"]
            if interval == "4h"
            else []
        )

    market.candles.side_effect = candles
    macro = AsyncMock()
    macro.get_context.return_value = MacroSentimentContext()
    return source, state, scored, market, macro


@pytest.mark.parametrize(
    "bearish,recovery", [(False, False), (True, False), (False, True), (True, True)]
)
async def test_every_capture_configuration_records_post_fetch_clocks_and_replays(
    monkeypatch, bearish, recovery
):
    from scripts.research_verified_replay import offline

    source, state, scored, market, macro = inputs(monkeypatch)
    now = source["evaluated_at"]

    class Clock:
        @staticmethod
        def now(tz):
            return state["at"]

    async def derivatives(inst):
        state["at"] = now + timedelta(seconds=20)
        return replace(source["derivatives"], observed_at=state["at"])

    market.derivatives_snapshot.side_effect = derivatives
    monkeypatch.setattr(scan_recording, "datetime", Clock)
    settings = Settings(
        _env_file=None, bearish_continuation_enabled=bearish, early_recovery_enabled=recovery
    )
    captured = await capture_scan(
        market,
        market,
        macro,
        settings,
        {
            "min_score": 0,
            "max_symbols": 1,
            "mode": ScreenerMode.ACCUMULATION,
            "target_direction": Direction.LONG,
            "enforce_quality": False,
        },
    )
    assert captured.failure is None
    assert scored, captured.record.decisions
    assert not any(
        r["reason"] == "derivatives_stale_or_degraded" for r in captured.record.decisions
    )
    clocks = [
        c.result for c in captured.record.inputs if c.method == "early_recovery_decision_time"
    ]
    assert clocks and all(at >= now + timedelta(seconds=20) for at in clocks)
    with offline():
        replay = await replay_scan(captured.record)
    assert replay.matches


@pytest.mark.parametrize(
    "offset,expected", [(0, True), (5, True), (6, False), (-601, False), (None, False)]
)
@pytest.mark.parametrize("fixed_decision", [False, True])
async def test_direct_fetch_checks_post_await_clock_not_feature_anchor(
    monkeypatch, offset, expected, fixed_decision
):
    source, state, scored, market, _ = inputs(monkeypatch)
    now = source["evaluated_at"]

    class Clock:
        @staticmethod
        def now(tz):
            return state["at"]

    async def derivatives(inst):
        state["at"] = now + timedelta(seconds=20)
        observed = state["at"] + timedelta(seconds=offset) if offset is not None else None
        return replace(source["derivatives"], observed_at=observed)

    market.derivatives_snapshot.side_effect = derivatives
    monkeypatch.setattr(crypto_screener, "datetime", Clock)
    engine = CryptoOpportunityScreener(
        Settings(_env_file=None),
        evaluated_at=now,
        feature_contract="discovery_v2",
        decision_at=now if fixed_decision else None,
    )
    await engine._evaluate_single(
        inst=source["inst"],
        quote=source["quote"],
        market=market,
        derivatives_port=market,
        btc_candles=source["closed_1h"],
        macro_context=MacroSentimentContext(),
        mode=ScreenerMode.ACCUMULATION,
        target_direction=Direction.LONG,
    )
    assert bool(scored) is (expected and not fixed_decision)
    assert engine._recovery_decision_at[source["inst"].id.symbol] == (
        now if fixed_decision else now + timedelta(seconds=20)
    )
