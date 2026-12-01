"""Bounded emerging monitoring and durable one-shot fresh requalification."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from time import perf_counter

from algotrader.application.auto_watchlist_service import AutoWatchlistService
from algotrader.domain.auto_watchlist import (
    AutoWatchStatus,
    _check_watchlist_structural_invalidation,
    build_auto_watch_episode,
)
from algotrader.domain.requalification import (
    emerging_requalification_allowed,
    frozen_requalification_candidate,
)
from tests.conftest import trending_candles
from tests.test_auto_watchlist import T0, _sample_candidate


def episode():
    ep = build_auto_watch_episode(
        _sample_candidate(setup_label="MOMENTUM_EMERGING_LONG", trigger="101")
    )
    assert ep is not None
    return replace(ep, status=AutoWatchStatus.WATCHLIST, was_promoted_to_watchlist=True)


def qualified(ep, now):
    row = _sample_candidate(
        setup_label=ep.setup_label, signal_price="101.1", trigger="101", published_at=now
    )
    row.update(
        evaluated_at=now.isoformat(), oi_change_1h_pct="+0.5%", taker_buy_sell_ratio_1h="1.2"
    )
    return row


def test_requalification_requires_material_current_full_confirmation():
    ep = episode()
    now = T0 + timedelta(hours=2)
    c = qualified(ep, now)
    assert emerging_requalification_allowed(ep, c, now)
    for changes in (
        {"oi_change_1h_pct": "-1%"},
        {"taker_buy_sell_ratio_1h": "0.91"},
        {"current_price": "100.9"},
        {"current_price": "110"},
        {"checklist": c["checklist"][:-1]},
        {"evaluated_at": T0.isoformat()},
        {"oi_change_1h_pct": "NaN"},
        {"direction": "short"},
        {"suggested_stop": "102"},
        {"suggested_entry": "NaN"},
        {"suggested_targets": ["110", "109"]},
        {"suggested_targets": ["101.2", "102"]},
    ):
        assert not emerging_requalification_allowed(ep, {**c, **changes}, now)
    assert not emerging_requalification_allowed(replace(ep, graduation_count=1), c, now)
    assert not emerging_requalification_allowed(
        ep, qualified(ep, T0 + timedelta(hours=6)), T0 + timedelta(hours=6)
    )


def test_service_reentry_preserves_anchors_and_survives_restart(tmp_path):
    ep = episode()
    db = tmp_path / "state.sqlite3"
    svc = AutoWatchlistService(db, emerging_monitoring=True)
    with svc._lock, svc._get_connection() as conn:
        svc._upsert_episode_locked(conn, ep)
    now = T0 + timedelta(hours=2)
    assert (
        svc.enroll_candidate(
            {**qualified(ep, now), "taker_buy_sell_ratio_1h": "0.8"}, published_at=now
        )
        is None
    )
    restored = svc.enroll_candidate(qualified(ep, now), published_at=now)
    assert restored is not None and restored.status is AutoWatchStatus.ON_RADAR
    assert (
        restored.episode_id,
        restored.published_at,
        restored.expires_at,
        restored.stop_price,
        restored.entry_price,
    ) == (ep.episode_id, ep.published_at, ep.expires_at, ep.stop_price, ep.entry_price)
    assert restored.graduation_count == 1
    reread = AutoWatchlistService(db, emerging_monitoring=True).list_episodes(now=now)[0]
    assert reread.episode_id == ep.episode_id and reread.graduation_count == 1


def test_fresh_live_plan_requalifies_using_frozen_episode_payoff_and_identity(tmp_path):
    ep = episode()
    now = T0 + timedelta(hours=2)
    candidate = {
        **qualified(ep, now),
        "suggested_entry": "101.1",
        "suggested_stop": "97",
        "breakout_trigger": "102",
        "suggested_targets": ["110", "121"],
    }
    restored = frozen_requalification_candidate(ep, candidate, now)
    assert restored is not None
    assert restored["suggested_entry"] == str(ep.entry_price)
    assert restored["suggested_stop"] == str(ep.stop_price)
    assert restored["breakout_trigger"] == str(ep.trigger_price)
    assert restored["suggested_targets"] == [str(ep.target_1), str(ep.target_2)]
    assert restored["radar_signal"]["episode_id"] == ep.episode_id
    assert restored["radar_signal"]["published_at"] == ep.published_at.isoformat()
    assert restored["requalification_evidence"]["fresh_plan"]["suggested_entry"] == "101.1"
    assert candidate["suggested_entry"] == "101.1"  # never mutate the fresh evaluation
    assert restored["expected_value_r"] is None
    svc = AutoWatchlistService(tmp_path / "live.sqlite3", emerging_monitoring=True)
    with svc._lock, svc._get_connection() as conn:
        svc._upsert_episode_locked(conn, ep)
    enrolled = svc.enroll_candidate(restored, published_at=now)
    assert enrolled is not None and enrolled.episode_id == ep.episode_id
    assert enrolled.entry_price == ep.entry_price and enrolled.stop_price == ep.stop_price
    assert enrolled.published_at == ep.published_at and enrolled.expires_at == ep.expires_at
    assert svc.enroll_candidate(candidate, published_at=now).graduation_count == 1
    # A profitable-looking fresh plan cannot rescue an exhausted original bracket.
    assert frozen_requalification_candidate(replace(ep, target_2=D("103")), candidate, now) is None


def test_monitoring_is_not_a_general_ema_bypass_and_keeps_failure_guards():
    ep = episode()
    bars = trending_candles(count=200)
    bars = [replace(b, close=D("100"), open=D("100"), high=D("101"), low=D("99")) for b in bars]
    bars[-1] = replace(bars[-1], close=D("98"), low=D("97"))
    kwargs = dict(
        all_closed_1h=(),
        post_bars=(),
        effective_price=D("98"),
        breakout_touched=False,
        all_closed_4h=bars,
        now=T0 + timedelta(hours=2),
    )
    assert (
        _check_watchlist_structural_invalidation(ep, **kwargs)[0] == "watchlist_trend_baseline_lost"
    )
    reason, checks = _check_watchlist_structural_invalidation(
        ep, **kwargs, emerging_monitoring=True
    )
    assert reason is None and checks[0]["passed"] is False
    for candidate in (
        replace(ep, setup_label="VCP_COMPRESSION_LONG"),
        replace(ep, was_promoted_to_watchlist=False),
        replace(ep, stop_price=D("99")),
        replace(ep, val_price=D("100")),
    ):
        assert (
            _check_watchlist_structural_invalidation(candidate, **kwargs, emerging_monitoring=True)[
                0
            ]
            == "watchlist_trend_baseline_lost"
        )
    assert (
        _check_watchlist_structural_invalidation(
            ep, **{**kwargs, "now": T0 + timedelta(hours=6)}, emerging_monitoring=True
        )[0]
        == "watchlist_trend_baseline_lost"
    )


def test_monitoring_smoke_performance():
    ep = episode()
    now = T0 + timedelta(hours=2)
    candidate = qualified(ep, now)
    started = perf_counter()
    for _ in range(5000):
        assert emerging_requalification_allowed(ep, candidate, now)
    assert perf_counter() - started < 2


def test_monitoring_cannot_conceal_stop_or_failed_breakout():
    from algotrader.domain.auto_watchlist import evaluate_auto_watch_episode
    from tests.test_auto_watchlist import _make_candle

    ep = episode()
    candles = [_make_candle(T0, o="100", h="115", low="90", c="105")]
    stopped = evaluate_auto_watch_episode(
        ep,
        candles=candles,
        live_price=D("106"),
        live_observed_at=T0 + timedelta(hours=1),
        now=T0 + timedelta(hours=1),
        emerging_monitoring=True,
    )
    assert stopped.status is AutoWatchStatus.STOP_BREACHED
    assert stopped.resolution_reason == "stop_and_target_same_bar_conservative_stop"
    # No EMA data needed for the independent failed-breakout guard.
    reason, _ = _check_watchlist_structural_invalidation(
        ep,
        all_closed_1h=(),
        post_bars=candles,
        effective_price=D("96"),
        breakout_touched=True,
        now=T0 + timedelta(hours=2),
        emerging_monitoring=True,
    )
    assert reason == "failed_breakout_rejection"


def test_real_generated_live_candidate_can_restore_a_different_frozen_plan(tmp_path):
    from algotrader.domain.kinetic_readiness import evaluate_v33_local_base_or_flag
    from tests.test_v38_publication_safety import kinetic_inputs

    source = kinetic_inputs.__wrapped__()
    current = evaluate_v33_local_base_or_flag(**source)
    assert current is not None
    candidate = current.as_dict()
    assert candidate["suggested_entry"] == candidate["current_price"]
    now = source["evaluated_at"]
    original = {
        **candidate,
        "suggested_entry": str(current.suggested_entry * D(".98")),
        "breakout_trigger": str(current.current_price * D(".999")),
        "radar_signal": {
            "episode_id": "original-live-episode",
            "price": str(current.current_price * D(".99")),
            "published_at": (now - timedelta(hours=2)).isoformat(),
        },
    }
    ep = build_auto_watch_episode(original)
    assert ep is not None
    ep = replace(ep, status=AutoWatchStatus.WATCHLIST, was_promoted_to_watchlist=True)
    assert ep.entry_price != current.suggested_entry
    restored = frozen_requalification_candidate(ep, candidate, now)
    assert restored is not None
    store = AutoWatchlistService(tmp_path / "actual-plan.sqlite3", emerging_monitoring=True)
    with store._lock, store._get_connection() as conn:
        store._upsert_episode_locked(conn, ep)
    active = store.enroll_candidate(restored, published_at=now)
    assert active is not None and active.status is AutoWatchStatus.ON_RADAR
    assert active.episode_id == ep.episode_id
    assert active.entry_price == ep.entry_price and active.trigger_price == ep.trigger_price
    assert active.last_price == current.current_price  # not the historical signal quote
    assert active.signal_price == ep.signal_price and active.expires_at == ep.expires_at
    assert active.graduation_count == 1
