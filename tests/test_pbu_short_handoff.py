"""PBU handoff exercises the real short evaluator without publication side effects."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from algotrader.adapters.external.models import MacroSentimentContext
from algotrader.application.pbu_short_handoff import (
    HandoffInputs,
    PbuHandoffSignal,
    RadarFrame,
    evaluate_pbu_short_handoff,
)
from algotrader.config import Settings
from algotrader.domain.models import Direction
from algotrader.domain.post_blowoff_unwind_watch import BREAKDOWN_RULE_VERSION
from tests.test_bearish_continuation import NOW
from tests.test_bearish_continuation import fixture as bearish_fixture

D = Decimal


def _frame():
    hourly, four_hour, instrument, quote, snapshot = bearish_fixture()
    snapshot = replace(
        snapshot, open_interest_change_24h=D("0.01"), taker_buy_sell_ratio_24h=D("0.9"),
        component_observed_at=dict.fromkeys(("premium", "open_interest", "depth", "depth_event"), NOW),
    )
    quote = replace(
        quote, quote_volume_24h=D("25000000"), exchange_observed_at=NOW, received_at=NOW,
        book_observed_at=NOW, ticker_observed_at=NOW,
    )
    week = datetime(2026, 11, 16, tzinfo=UTC)
    weekly = [
        replace(
            hourly[0], opened_at=week - timedelta(weeks=i),
            closed_at=week - timedelta(weeks=i-1),
        )
        for i in range(8, 0, -1)
    ]
    signal = PbuHandoffSignal(
        "episode", instrument.id.symbol, instrument.base_asset, NOW - timedelta(hours=3),
        NOW + timedelta(hours=21), NOW - timedelta(minutes=30), D("99.9"), D("115"), D("80"),
        hourly[-2].closed_at, hourly[-2].close,
    )
    inputs = HandoffInputs(
        instrument, quote, snapshot, (hourly, four_hour, weekly), hourly,
        MacroSentimentContext(observed_at=NOW), False,
    )
    return signal, inputs


@pytest.mark.asyncio
async def test_real_continuation_handoff_checks_publication_and_radar_capacity():
    signal, inputs = _frame()
    settings = Settings.model_construct(bearish_continuation_enabled=True)

    async def evaluate(frame, radar, flags=settings):
        return await evaluate_pbu_short_handoff(
            signal, decision_at=NOW, inputs=frame, settings=flags,
            feature_contract="discovery_v2", radar=radar,
        )

    accepted = await evaluate(inputs, RadarFrame({}, frozenset(), 1))
    assert accepted["status"] == "would_publish", accepted
    assert accepted["setup"] == "BREAKDOWN_RETEST_SHORT"
    assert D(accepted["remaining_net_rr"]) >= D("1.50")
    assert accepted["reference_bid"] == str(inputs.quote.bid)

    unknown = await evaluate(inputs, None)
    assert unknown["status"] == "qualified_radar_context_unknown"

    capped = await evaluate(inputs, RadarFrame({}, frozenset(), 0))
    assert capped["reasons"] == ["radar_capacity"]

    blocked = await evaluate(inputs, RadarFrame({}, frozenset({signal.symbol}), 1))
    assert blocked["reasons"] == ["radar_base_or_watchlist_conflict"]

    disabled = await evaluate(inputs, RadarFrame({}, frozenset(), 1), Settings.model_construct())
    assert disabled["status"] == "withheld"


@pytest.mark.asyncio
async def test_handoff_requires_causal_market_evidence_and_an_intact_pbu_thesis():
    signal, inputs = _frame()
    settings = Settings.model_construct(bearish_continuation_enabled=True)
    bad_bar = replace(inputs.candles[0][-1], high=signal.stop)
    future_stamp = NOW + timedelta(seconds=1)
    for data, reason in (
        (replace(inputs, quote=replace(inputs.quote, ticker_observed_at=None)), "quote_components_unavailable"),
        (replace(inputs, quote=replace(inputs.quote, book_observed_at=future_stamp)), "quote_components_unavailable"),
        (replace(inputs, derivatives=replace(inputs.derivatives, component_observed_at=None)),
         "derivatives_components_unavailable"),
        (replace(inputs, btc_candles=()), "closed_history_unavailable"),
        (replace(inputs, candles=((*inputs.candles[0][:-1], bad_bar), *inputs.candles[1:])),
         "pbu_barrier_touched_before_handoff"),
    ):
        result = await evaluate_pbu_short_handoff(
            signal, decision_at=NOW, inputs=data, settings=settings,
            feature_contract="discovery_v2", radar=RadarFrame({}, frozenset(), 1),
        )
        assert result["reasons"] == [reason], result


def _trigger_evidence(frozen_at, price):
    floor = str(D(price) + D("0.1"))
    return {
        "rule_version": BREAKDOWN_RULE_VERSION, "price": price, "price_tick": "0.1",
        "retest_ema20": "102", "frozen_at": frozen_at.isoformat(),
        "source_bars": [
            {
                "opened_at": (frozen_at - timedelta(hours=2)).isoformat(),
                "closed_at": (frozen_at - timedelta(hours=1)).isoformat(),
                "low": floor, "open": "101", "close": "103", "high": "104",
            },
            {
                "opened_at": (frozen_at - timedelta(hours=1)).isoformat(),
                "closed_at": frozen_at.isoformat(),
                "low": floor, "open": "103", "close": "102", "high": "104",
            },
        ],
    }


def test_signal_ingestion_does_not_backfill_or_promote_post_expiry_confirmation():
    record = {
        "episode_id": "frozen", "symbol": "BEARUSDT", "base_asset": "BEAR", "shadow_only": True,
        "direction": "short", "enrolled_at": (NOW - timedelta(hours=2)).isoformat(),
        "expires_at": NOW.isoformat(), "stop_price": "105", "target_price": "95",
        "breakdown_trigger": _trigger_evidence(NOW - timedelta(hours=2), "99"),
        "breakdown_observation": {"close_price": "98", "bar_closed_at": (NOW - timedelta(hours=1)).isoformat(),
                                  "observed_at": (NOW - timedelta(minutes=58)).isoformat()},
    }
    assert PbuHandoffSignal.from_episode(record) is not None
    assert PbuHandoffSignal.from_episode({**record, "breakdown_trigger": None}) is None
    assert PbuHandoffSignal.from_episode({
        **record, "breakdown_trigger": {**record["breakdown_trigger"], "price": "99.1"},
    }) is None
    assert PbuHandoffSignal.from_episode({
        **record, "breakdown_observation": {**record["breakdown_observation"], "observed_at": NOW.isoformat()},
    }) is None


@pytest.mark.asyncio
async def test_archived_handoff_pairs_with_baseline_and_counts_only_first_matching_alert(tmp_path):
    from algotrader.application.pbu_handoff_capture import record_pbu_handoff_frame
    from algotrader.domain.crypto_screener_models import ScreenerMode
    from algotrader.domain.post_blowoff_unwind_watch import (
        PbuBracket,
        PbuBreakdownObservation,
        PbuBreakdownTrigger,
        PbuEvaluation,
        PbuTrack,
        PbuWatchState,
        create_pbu_episode,
    )
    from algotrader.domain.scan_observations import RecordedCall, ScanRecord
    from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore
    from algotrader.infrastructure.scan_archive import LocalScanArchive
    from scripts.research_pbu_handoff_replay import replay

    signal, inputs = _frame()
    archive = LocalScanArchive(tmp_path)
    inst = inputs.instrument
    btc = replace(inst, id=replace(inst.id, symbol="BTCUSDT"), base_asset="BTC")
    calls = [
        ("quotes", {"instruments": (inst,)}, (inputs.quote,)),
        ("macro", {}, inputs.macro),
        ("derivatives_snapshot", {"instrument": inst}, inputs.derivatives),
        ("candles", {"instrument": btc, "interval": "1h"}, inputs.btc_candles),
    ]
    calls.extend(
        ("candles", {"instrument": inst, "interval": interval}, bars)
        for interval, bars in zip(("1h", "4h", "1w"), inputs.candles, strict=True)
    )
    first_id = "8b64df64-11df-4d57-84d3-259769ec8dcb"
    later_id = "119bcfa1-c453-4715-8ed8-fbb5a07442df"
    later = NOW + timedelta(minutes=45)
    record = ScanRecord(
        first_id, NOW, NOW, "complete",
        {"configuration": {"bearish_continuation_enabled": True}},
        {"mode": ScreenerMode.ALL, "derivatives_enabled": True, "feature_contract": "discovery_v2"},
        tuple(RecordedCall(method, index, args, value) for index, (method, args, value) in enumerate(calls)),
        ({"symbol": signal.symbol, "stage": "selection_evidence", "selected": True, "core": True},),
        (), {}, (inst,),
    )
    archive.write_scan(record)
    archive.write_scan(replace(record, scan_id=later_id, started_at=later, completed_at=later))
    episode = {
        "episode_id": signal.episode_id, "symbol": signal.symbol, "base_asset": signal.base_asset,
        "shadow_only": True, "direction": "short", "enrolled_at": signal.enrolled_at.isoformat(),
        "expires_at": signal.expires_at.isoformat(), "stop_price": str(signal.stop), "target_price": str(signal.target),
        "breakdown_trigger": _trigger_evidence(signal.enrolled_at, str(signal.trigger)),
        "breakdown_observation": {"close_price": str(signal.confirming_close),
                                  "bar_closed_at": signal.confirming_bar_at.isoformat(),
                                  "observed_at": signal.observed_at.isoformat()},
    }
    frames = {
        first_id: {"complete": True, "decision_at": NOW.isoformat(), "active": [],
                   "blocked_short_symbols": []},
        later_id: {"complete": True, "decision_at": later.isoformat(),
                   "active": [{"base_asset": signal.base_asset, "direction": "short"}],
                   "blocked_short_symbols": []},
    }
    report = await replay(
        {"a": {"episodes": [episode]}, "b": {"episodes": [{**episode, "episode_id": "duplicate"}]}},
        archive, frames,
    )
    assert report["unique_confirmed_pbu_signals"] == 1
    assert report["handoff_statuses"] == {"would_publish": 1}
    assert report["rows"][0]["minutes_to_first_later_observed_radar_short"] == 45
    assert report["performance_claims_permitted"] is False
    assert archive.read_scan(first_id).opportunities == ()
    assert report["unique_signals_with_decision"] == 1

    # Missing baseline must leave the signal pending for a later complete frame.
    report_no_baseline = await replay({"a": {"episodes": [episode]}}, archive, {})
    assert report_no_baseline["rows"] == []
    assert report_no_baseline["coverage"] == {"only_incomplete_failed_or_incompatible_frames": 1}

    # A time-matched complete baseline cannot substitute for Stage-2 market evidence.
    without_derivatives = replace(
        record, inputs=tuple(call for call in record.inputs if call.method != "derivatives_snapshot"),
    )
    incomplete_archive = LocalScanArchive(tmp_path / "without-derivatives")
    incomplete_archive.write_scan(without_derivatives)
    report_no_derivatives = await replay(
        {"a": {"episodes": [episode]}}, incomplete_archive, {first_id: frames[first_id]},
    )
    assert report_no_derivatives["handoff_statuses"] == {"unavailable": 1}
    assert report_no_derivatives["archived_input_gap_attempt_counts"] == {"derivatives_missing": 1}
    assert report_no_derivatives["unique_attempted_signals_without_decision"] == 1

    queued = [
        {**episode, "symbol": f"QUEUE{i}USDT", "base_asset": f"QUEUE{i}", "episode_id": f"queue-{i}"}
        for i in range(5)
    ]
    pressure = await replay({"a": {"episodes": queued}}, archive, frames)
    assert pressure["capacity_deferred_frame_checks"] == 2
    assert [row["symbol"] for row in pressure["rows"] if row["scan_id"] == first_id] == [
        "QUEUE0USDT", "QUEUE1USDT", "QUEUE2USDT", "QUEUE3USDT",
    ]
    assert next(row for row in pressure["rows"] if row["scan_id"] == later_id)["symbol"] == "QUEUE4USDT"

    pbu = create_pbu_episode(
        symbol=signal.symbol, base_asset=signal.base_asset,
        now=signal.enrolled_at,
        evaluation=PbuEvaluation(
            signal.symbol, True, "fixture", track=PbuTrack.HTF_DOWNTREND_FAILED_RETEST,
            bracket=PbuBracket(D("101"), signal.stop, signal.target, D("1"), D("0.14")),
            breakdown_trigger=PbuBreakdownTrigger.from_dict(episode["breakdown_trigger"]),
        ),
    )
    pbu = replace(
        pbu, breakdown_observation=PbuBreakdownObservation(
            signal.confirming_bar_at, signal.observed_at, signal.confirming_close,
        ),
    )
    store = PostBlowoffUnwindWatchStore(tmp_path / "pbu.sqlite3")
    store.save_cycle(
        {"cycle_id": "test", "evaluated_at": NOW.isoformat(), "status": "ok"}, [pbu],
    )
    for scan_id, at, active in (
        (first_id, NOW, []),
        (later_id, later, [{"base_asset": signal.base_asset, "direction": "short"}]),
    ):
        if scan_id == later_id:
            stopped_at = NOW + timedelta(minutes=15)
            store.save_cycle(
                {"cycle_id": "stopped", "evaluated_at": stopped_at.isoformat(), "status": "ok"},
                [replace(pbu, state=PbuWatchState.STOP_BREACHED, resolved_at=stopped_at, updated_at=stopped_at)],
            )
        record_pbu_handoff_frame(
            archive=archive, store=store, scan_id=scan_id, started_at=at, decision_at=at,
            baseline_observed_at=at + timedelta(seconds=12), published=active, blocked_radar_pairs={},
        )
    frame = archive.read_pbu_handoff_frame(first_id)
    assert frame is not None and len(frame["episodes"]) == 1
    assert "realized_r" not in frame["episodes"][0]
    assert frame["unavailable_episodes"] == {}
    later_frame = archive.read_pbu_handoff_frame(later_id)
    assert later_frame is not None
    assert later_frame["unavailable_episodes"] == {pbu.episode_id: "pbu_episode_resolved_before_handoff"}
    assert archive.read_scan(first_id) == record
    automatic = await replay({}, archive, {})
    assert automatic["captured_frames"] == 2
    assert automatic["handoff_statuses"] == {"would_publish": 1}
    assert automatic["rows"][0]["minutes_to_first_later_observed_radar_short"] == 45.2

    # A ledger updated after the frame does not attest which state held at the decision.
    future_state_archive = LocalScanArchive(tmp_path / "future-state")
    future_state_archive.write_scan(record)
    record_pbu_handoff_frame(
        archive=future_state_archive, store=store, scan_id=first_id, started_at=NOW, decision_at=NOW,
        baseline_observed_at=NOW + timedelta(seconds=12), published=[], blocked_radar_pairs={},
    )
    future_state = await replay({}, future_state_archive, {})
    assert future_state["handoff_statuses"] == {"unavailable": 1}
    assert future_state["rows"][0]["reasons"] == ["pbu_episode_state_after_handoff"]


@pytest.mark.asyncio
async def test_rejection_recheck_runs_the_real_short_engine_before_shelf_break(tmp_path, monkeypatch):
    prior_signal, inputs = _frame()
    bars = list(inputs.candles[0])
    bars[-3] = replace(bars[-3], open=D("106"))
    retest, rejection = bars[-3:-1]
    enrolled = rejection.closed_at
    episode = {
        "episode_id": prior_signal.episode_id, "symbol": prior_signal.symbol,
        "base_asset": prior_signal.base_asset, "shadow_only": True, "direction": "short",
        "conviction_tier": "tier_a", "pre_peak_pump_pct": 35,
        "enrolled_at": enrolled.isoformat(), "expires_at": (enrolled + timedelta(hours=24)).isoformat(),
        "stop_price": "115", "target_price": "80",
        "breakdown_trigger": {
            "rule_version": BREAKDOWN_RULE_VERSION, "price": "99.0", "price_tick": "0.1",
            "retest_ema20": "106", "frozen_at": enrolled.isoformat(),
            "source_bars": [
                {
                    "opened_at": bar.opened_at.isoformat(), "closed_at": bar.closed_at.isoformat(),
                    "open": str(bar.open), "high": str(bar.high), "low": str(bar.low), "close": str(bar.close),
                }
                for bar in (retest, rejection)
            ],
        },
        "breakdown_observation": None,
    }
    signal = PbuHandoffSignal.from_episode(episode, entry_basis="rejection")
    assert signal is not None and signal.observed_at == enrolled
    assert PbuHandoffSignal.from_episode(episode) is None
    assert signal.trigger < inputs.quote.bid <= signal.confirming_close
    assert PbuHandoffSignal.from_episode({**episode, "conviction_tier": "tier_b"}, entry_basis="rejection") is None

    async def check(data):
        return await evaluate_pbu_short_handoff(
            signal, decision_at=NOW, inputs=data,
            settings=Settings.model_construct(bearish_continuation_enabled=True),
            feature_contract="discovery_v2", radar=RadarFrame({}, frozenset(), 1),
        )

    missing_source = await check(inputs)
    assert missing_source["reasons"] == ["rejection_source_bars_unverified"]
    result = await check(replace(inputs, candles=(bars, *inputs.candles[1:])))
    assert result["status"] == "would_publish", result
    assert result["entry_basis"] == "rejection"
    assert result["minutes_since_rejection"] == 60

    breakdown_observed_at = NOW + timedelta(minutes=2)
    breakdown = PbuHandoffSignal.from_episode({
        **episode,
        "breakdown_observation": {
            "close_price": "98.9",
            "bar_closed_at": NOW.isoformat(),
            "observed_at": breakdown_observed_at.isoformat(),
        },
    })
    assert breakdown is not None and breakdown.episode_id == result["episode_id"]
    settings = Settings.model_construct(bearish_continuation_enabled=True)
    early = await evaluate_pbu_short_handoff(
        breakdown, decision_at=NOW, inputs=None, settings=settings,
        feature_contract="discovery_v2", radar=RadarFrame({}, frozenset(), 1),
    )
    assert early["reasons"] == ["breakdown_not_known_at_decision"]

    # When this same episode later confirms, an existing core short is overlap.
    overlap = await evaluate_pbu_short_handoff(
        breakdown, decision_at=breakdown_observed_at, inputs=None, settings=settings,
        feature_contract="discovery_v2", radar=RadarFrame({breakdown.base_asset: Direction.SHORT}, frozenset(), 1),
    )
    assert overlap["status"] == "already_on_radar"
    assert overlap["episode_id"] == result["episode_id"]

    from unittest.mock import AsyncMock

    from algotrader.application.pbu_handoff_capture import FRAME_SCHEMA
    from algotrader.domain.crypto_screener_models import ScreenerMode
    from algotrader.domain.scan_observations import RecordedCall, ScanRecord
    from algotrader.infrastructure.scan_archive import LocalScanArchive
    from scripts import research_pbu_capture_once
    from scripts.research_pbu_handoff_replay import replay, supplemental_derivatives

    archive = LocalScanArchive(tmp_path)
    scan_id = "8b64df64-11df-4d57-84d3-259769ec8dcb"
    baseline = NOW + timedelta(seconds=2)
    captured = NOW + timedelta(seconds=3)
    inst = inputs.instrument
    btc = replace(inst, id=replace(inst.id, symbol="BTCUSDT"))
    calls = [
        ("quotes", {}, (inputs.quote,)),
        ("macro", {}, inputs.macro),
        ("candles", {"instrument": btc, "interval": "1h"}, inputs.btc_candles),
    ]
    calls.extend(("candles", {"instrument": inst, "interval": interval}, history)
                 for interval, history in zip(("1h", "4h", "1w"), (bars, *inputs.candles[1:]), strict=True))
    record = ScanRecord(
        scan_id, NOW, NOW, "complete", {"configuration": {"bearish_continuation_enabled": True}},
        {"mode": ScreenerMode.ALL, "derivatives_enabled": True, "feature_contract": "discovery_v2"},
        tuple(RecordedCall(method, index, args, value) for index, (method, args, value) in enumerate(calls)),
        ({"symbol": signal.symbol, "stage": "selection_evidence", "selected": True, "core": True},), (), {}, (inst,),
    )
    archive.write_scan(record)
    frame = {
        "schema": FRAME_SCHEMA, "scan_id": scan_id, "started_at": NOW.isoformat(),
        "decision_at": NOW.isoformat(), "baseline_observed_at": baseline.isoformat(),
        "complete": True, "active": [], "blocked_short_symbols": [], "capture_overflow": 0,
        "episodes": [episode], "unavailable_episodes": {},
    }
    archive.write_pbu_handoff_frame(scan_id, frame)
    before = await replay({}, archive, {}, entry_basis="rejection")
    assert before["archived_input_gap_attempt_counts"] == {"derivatives_missing": 1}
    assert before["derivatives_coverage"] == {
        "reused": 0, "captured": 0, "stale": 0, "unavailable": 1, "deferred": 0,
        "verified_count": 0, "total_checks": 1, "verified_coverage_pct": 0.0,
    }
    assert before["decision_ready_coverage"] == {
        "decision_ready_count": 0, "decision_ready_from_reused": 0, "decision_ready_from_captured": 0,
        "unavailable_after_derivatives_present": 0, "unavailable_total": 1, "deferred": 0,
        "total_checks": 1, "decision_ready_pct": 0.0,
    }

    provider = AsyncMock()
    provider.derivatives_snapshot.return_value = replace(
        inputs.derivatives, observed_at=captured,
        component_observed_at=dict.fromkeys(("premium", "open_interest", "depth", "depth_event"), captured),
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return captured.astimezone(tz)

    monkeypatch.setattr(research_pbu_capture_once, "datetime", Clock)
    receipt = await research_pbu_capture_once.capture_derivatives_frame(archive, frame, provider)
    assert receipt == [{"episode_id": signal.episode_id, "symbol": signal.symbol, "status": "captured",
                        "captured_at": captured.isoformat()}]
    assert await research_pbu_capture_once.capture_derivatives_frame(archive, frame, provider) == receipt
    provider.derivatives_snapshot.assert_awaited_once_with(inst)
    after = await replay({}, archive, {}, entry_basis="rejection")
    assert after["handoff_statuses"] == {"would_publish": 1}, after["rows"]
    assert after["rows"][0]["decision_at"] == captured.isoformat()
    assert after["rows"][0]["derivatives_source"] == "research_supplement"
    assert after["derivatives_coverage"] == {
        "reused": 0, "captured": 1, "stale": 0, "unavailable": 0, "deferred": 0,
        "verified_count": 1, "total_checks": 1, "verified_coverage_pct": 100.0,
    }
    assert after["decision_ready_coverage"] == {
        "decision_ready_count": 1, "decision_ready_from_reused": 0, "decision_ready_from_captured": 1,
        "unavailable_after_derivatives_present": 0, "unavailable_total": 0, "deferred": 0,
        "total_checks": 1, "decision_ready_pct": 100.0,
    }
    assert archive.read_scan(scan_id) == record
    assert archive.read_pbu_handoff_frame(scan_id) == frame

    supplement = archive.read_pbu_derivatives_frame(scan_id)
    assert supplement is not None
    supplement["attempts"][0]["captured_at"] = NOW.isoformat()
    with pytest.raises(ValueError, match="timestamps"):
        supplemental_derivatives(supplement, frame, signal)

    stale_archive = LocalScanArchive(tmp_path / "expired-quote")
    stale_time = NOW - timedelta(seconds=59)
    stale = replace(inputs.quote, exchange_observed_at=stale_time, received_at=stale_time,
                    book_observed_at=stale_time, ticker_observed_at=stale_time)
    stale_calls = (replace(record.inputs[0], result=(stale,)), *record.inputs[1:])
    stale_archive.write_scan(replace(record, inputs=stale_calls))
    stale_archive.write_pbu_handoff_frame(scan_id, frame)
    refreshed = replace(inputs.quote, exchange_observed_at=captured, received_at=captured,
                        book_observed_at=captured, ticker_observed_at=captured)
    quote_provider = AsyncMock(return_value=refreshed)
    await research_pbu_capture_once.capture_derivatives_frame(
        stale_archive, frame, provider, quote_provider=quote_provider,
    )
    quote_provider.assert_awaited_once_with(inst)
    replay_refreshed = await replay({}, stale_archive, {}, entry_basis="rejection")
    assert replay_refreshed["handoff_statuses"] == {"would_publish": 1}, replay_refreshed["rows"]
    assert replay_refreshed["rows"][0]["decision_at"] == captured.isoformat()

    reuse_archive = LocalScanArchive(tmp_path / "baseline-complete")
    reuse_archive.write_scan(replace(record, inputs=(
        *record.inputs, RecordedCall("derivatives_snapshot", len(record.inputs), {"instrument": inst}, inputs.derivatives),
    )))
    reuse_archive.write_pbu_handoff_frame(scan_id, frame)
    provider.reset_mock()
    reuse = await research_pbu_capture_once.capture_derivatives_frame(reuse_archive, frame, provider)
    assert reuse[0]["status"] == "reused_baseline"
    provider.derivatives_snapshot.assert_not_awaited()
    reuse_replay = await replay({}, reuse_archive, {}, entry_basis="rejection")
    assert reuse_replay["derivatives_coverage"] == {
        "reused": 1, "captured": 0, "stale": 0, "unavailable": 0, "deferred": 0,
        "verified_count": 1, "total_checks": 1, "verified_coverage_pct": 100.0,
    }
    assert reuse_replay["decision_ready_coverage"] == {
        "decision_ready_count": 1, "decision_ready_from_reused": 1, "decision_ready_from_captured": 0,
        "unavailable_after_derivatives_present": 0, "unavailable_total": 0, "deferred": 0,
        "total_checks": 1, "decision_ready_pct": 100.0,
    }

    # Verify decision_ready_coverage separates fresh derivatives from post-validation unavailability
    # (e.g., derivatives fresh at decision_at, but quote is >60s stale).
    unready_archive = LocalScanArchive(tmp_path / "fresh-deriv-stale-quote")
    expired_quote_at = NOW - timedelta(seconds=120)
    expired_quote = replace(
        inputs.quote, exchange_observed_at=expired_quote_at, received_at=expired_quote_at,
        book_observed_at=expired_quote_at, ticker_observed_at=expired_quote_at,
    )
    unready_calls = (
        replace(record.inputs[0], result=(expired_quote,)),
        *record.inputs[1:],
        RecordedCall("derivatives_snapshot", len(record.inputs), {"instrument": inst}, inputs.derivatives),
    )
    unready_archive.write_scan(replace(record, inputs=unready_calls))
    unready_archive.write_pbu_handoff_frame(scan_id, frame)
    unready_replay = await replay({}, unready_archive, {}, entry_basis="rejection")
    assert unready_replay["derivatives_coverage"]["reused"] == 1
    assert unready_replay["derivatives_coverage"]["verified_coverage_pct"] == 100.0
    assert unready_replay["decision_ready_coverage"] == {
        "decision_ready_count": 0, "decision_ready_from_reused": 0, "decision_ready_from_captured": 0,
        "unavailable_after_derivatives_present": 1, "unavailable_total": 1, "deferred": 0,
        "total_checks": 1, "decision_ready_pct": 0.0,
    }
