"""Unit, integration, cross-layer parity, and smoke/performance tests for ALFA v3.8.1 (Phase 1 + Phase 2).

Covers:
  - Phase 1: Decoupling K-B side-door (`evaluate_v33_local_base_or_flag`) behind
    `ATLAS_KINETIC_LOCAL_BASE_ENABLED=false`, keeping K-A (`assess_kinetic_readiness`)
    on verified 5/5 core setups, config validation, and versioned policy identities.
  - Phase 2: Shared family-aware Trend Baseline contract (`evaluate_long_trend_baseline`)
    across `radar_lifecycle.py` and `auto_watchlist.py` (closing `probe.py`'s cross-layer
    unchanged-price invalidation bug), plus tighter Watchlist dead-coil bleeder pruning.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from typing import Any

import pytest

from algotrader.adapters.external.models import MacroSentimentContext
from algotrader.application.auto_watchlist_service import AutoWatchlistService
from algotrader.application.crypto_screener import CryptoOpportunityScreener
from algotrader.application.scan_recording import screening_configuration
from algotrader.config import Settings
from algotrader.domain.auto_watchlist import (
    AutoWatchEpisode,
    AutoWatchStatus,
    RadarPresence,
    _check_watchlist_structural_invalidation,
    evaluate_auto_watch_episode,
)
from algotrader.domain.crypto_screener_models import ScreenerMode
from algotrader.domain.gate_contract import evaluate_long_trend_baseline
from algotrader.domain.kinetic_readiness import (
    KineticAssessment,
    evaluate_v33_local_base_or_flag,
)
from algotrader.domain.models import Candle, Direction
from algotrader.domain.radar_lifecycle import reverify_candidate_gates
from algotrader.domain.screener_policy import (
    ALFA_V33_SCREENING_POLICY_VERSION,
    ALFA_V38_LOCAL_BASE_POLICY_VERSION,
    SCREENING_POLICY_VERSION,
    screening_policy_version_for,
)

D = Decimal
T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
pytest_plugins = ["tests.test_v38_publication_safety"]


def _flat_4h_bars(price: Decimal, count: int = 200, end_at: datetime = T0) -> list[Candle]:
    return [
        Candle(
            opened_at=end_at - timedelta(hours=4 * (count - i)),
            closed_at=end_at - timedelta(hours=4 * (count - i - 1)),
            open=price,
            high=price * D("1.005"),
            low=price * D("0.995"),
            close=price,
            volume=D("10000"),
            quote_volume=price * D("10000"),
            closed=True,
        )
        for i in range(count)
    ]


def _make_watch_episode(
    *,
    symbol: str = "TESTUSDT",
    setup_label: str = "MOMENTUM_EMERGING_LONG",
    signal_price: Decimal = D("1.0936"),
    stop_price: Decimal = D("1.0400"),
    target_1: Decimal = D("1.1800"),
    target_2: Decimal = D("1.2600"),
    val_price: Decimal | None = D("1.0500"),
    published_at: datetime = T0 - timedelta(hours=5),
    was_promoted: bool = True,
) -> AutoWatchEpisode:
    return AutoWatchEpisode(
        episode_id=f"ep-{symbol.lower()}",
        symbol=symbol,
        direction="long",
        setup_label=setup_label,
        execution_mode="EXECUTABLE",
        score=D("84.0"),
        tick_size=D("0.0001"),
        published_at=published_at,
        expires_at=published_at + timedelta(hours=48),
        signal_price=signal_price,
        entry_price=signal_price,
        trigger_price=signal_price * D("1.005"),
        stop_price=stop_price,
        target_1=target_1,
        target_2=target_2,
        target_3=target_2 * D("1.08"),
        poc_price=signal_price * D("1.02"),
        vah_price=target_1,
        val_price=val_price,
        status=AutoWatchStatus.WATCHLIST,
        radar_presence=RadarPresence.EVICTED_FROM_RADAR,
        radar_status_label="WATCHLIST",
        eviction_reason="soft_flow_dip",
        soft_gate_summary="Smart Money Absorption",
        checklist=(
            {"title": "Trend Baseline", "passed": True, "status": "passed", "detail": "ok"},
            {"title": "Anti-Chasing Validated", "passed": True, "status": "passed", "detail": "ok"},
            {"title": "Value Acceptance", "passed": True, "status": "passed", "detail": "ok"},
            {"title": "Volatility Compression", "passed": True, "status": "passed", "detail": "ok"},
            {"title": "Smart Money Absorption", "passed": False, "status": "failed", "detail": "dip"},
        ),
        last_price=signal_price,
        last_checked_at=published_at + timedelta(hours=1),
        was_promoted_to_watchlist=was_promoted,
        graduation_count=0,
    )


# ---------------------------------------------------------------------------
# 1. UNIT TESTS — PHASE 1 CONFIG, POLICY IDENTITY, AND SCAN RECORDING
# ---------------------------------------------------------------------------


def test_phase1_flags_default_off_and_dependency_validation() -> None:
    s_default = Settings(_env_file=None)
    assert s_default.kinetic_ignition_v33_enabled is False
    assert s_default.kinetic_local_base_enabled is False
    assert screening_policy_version_for(s_default) == SCREENING_POLICY_VERSION

    with pytest.raises(ValueError, match="kinetic local-base fast-track requires kinetic"):
        Settings(_env_file=None, kinetic_local_base_enabled=True)

    s_core_kinetic = Settings(_env_file=None, kinetic_ignition_v33_enabled=True)
    assert s_core_kinetic.kinetic_local_base_enabled is False
    assert screening_policy_version_for(s_core_kinetic) == ALFA_V33_SCREENING_POLICY_VERSION
    assert screening_policy_version_for(s_core_kinetic) == "alfa-v3.8.1-core-kinetic-1"
    cfg_core = screening_configuration(s_core_kinetic)
    assert cfg_core.get("kinetic_ignition_v33_enabled") is True
    assert "kinetic_local_base_enabled" not in cfg_core

    s_local_base = Settings(
        _env_file=None,
        kinetic_ignition_v33_enabled=True,
        kinetic_local_base_enabled=True,
    )
    assert screening_policy_version_for(s_local_base) == ALFA_V38_LOCAL_BASE_POLICY_VERSION
    assert screening_configuration(s_local_base).get("kinetic_local_base_enabled") is True


# ---------------------------------------------------------------------------
# 2. UNIT TESTS — PHASE 2 SHARED TREND BASELINE & BLEEDER PRUNING
# ---------------------------------------------------------------------------


def test_phase2_shared_trend_baseline_closes_sub_ema50_split_brain() -> None:
    # Exact counterexample from review.md probe.py: emerging setup admitted at 1.0936
    # below 4H EMA50 1.21723 with stop 1.0400 -> base_floor = max(1.06626, 1.0452) = 1.06626.
    ema50 = D("1.21723")
    disc = D("1.0936")
    stop = D("1.0400")

    radar_ok = evaluate_long_trend_baseline(
        setup_label="MOMENTUM_EMERGING_LONG",
        current_price=disc,
        ema50_4h=ema50,
        discovery_price=disc,
        stop_price=stop,
        ema_tolerance=D("0.992"),
    )
    wl_ok = evaluate_long_trend_baseline(
        setup_label="MOMENTUM_EMERGING_LONG",
        current_price=disc,
        ema50_4h=ema50,
        discovery_price=disc,
        stop_price=stop,
        ema_tolerance=D("0.985"),
    )
    assert radar_ok.is_sub_ema50_base is True
    assert wl_ok.is_sub_ema50_base is True
    assert radar_ok.base_floor == wl_ok.base_floor == disc * D("0.975")
    assert radar_ok.passed is True and wl_ok.passed is True

    # Breaking below the shared base_floor fails BOTH Radar and Watchlist consistently.
    broken_px = D("1.0600")
    assert (
        evaluate_long_trend_baseline(
            setup_label="MOMENTUM_EMERGING_LONG",
            current_price=broken_px,
            ema50_4h=ema50,
            discovery_price=disc,
            stop_price=stop,
            ema_tolerance=D("0.992"),
        ).passed
        is False
    )
    assert (
        evaluate_long_trend_baseline(
            setup_label="MOMENTUM_EMERGING_LONG",
            current_price=broken_px,
            ema50_4h=ema50,
            discovery_price=disc,
            stop_price=stop,
            ema_tolerance=D("0.985"),
        ).passed
        is False
    )

    # Non-eligible family (VCP_COMPRESSION_LONG) must NOT inherit the sub-EMA50 shelf.
    vcp_check = evaluate_long_trend_baseline(
        setup_label="VCP_COMPRESSION_LONG",
        current_price=disc,
        ema50_4h=ema50,
        discovery_price=disc,
        stop_price=stop,
        ema_tolerance=D("0.985"),
    )
    assert vcp_check.is_sub_ema50_base is False
    assert vcp_check.passed is False


def test_phase2_tighter_dead_coil_bleeder_pruning_protects_shallow_pullbacks() -> None:
    c4h_bull = _flat_4h_bars(D("0.0800"))  # Above EMA50 so EMA guard doesn't mask bleed guard

    # 1. Fast dead bleed: 4.5h old, -4.3%, peak_mfe 0.4% -> EVICTED
    ep_fast = _make_watch_episode(
        symbol="FASTBLEEDUSDT",
        setup_label="VCP_COMPRESSION_LONG",
        signal_price=D("0.1000"),
        stop_price=D("0.0850"),
        target_1=D("0.1150"),
        target_2=D("0.1250"),
        published_at=T0 - timedelta(hours=4, minutes=30),
    )
    reason_fast, _ = _check_watchlist_structural_invalidation(
        ep_fast,
        all_closed_1h=(),
        post_bars=(),
        effective_price=D("0.0957"),
        breakout_touched=False,
        all_closed_4h=c4h_bull,
        now=T0,
        peak_mfe_pct=D("0.40"),
    )
    assert reason_fast == "watchlist_dead_coil_drawdown"

    # 2. Deep unrecovered bleed (live HEIUSDT profile: >=6h, -7.2%, early bounce peak_mfe 2.75%) -> EVICTED
    ep_hei = _make_watch_episode(
        symbol="HEIUSDT",
        setup_label="SHORT_SQUEEZE_ABSORPTION_LONG",
        signal_price=D("0.0860"),
        stop_price=D("0.0740"),
        target_1=D("0.0960"),
        target_2=D("0.1050"),
        published_at=T0 - timedelta(hours=8),
    )
    reason_hei, _ = _check_watchlist_structural_invalidation(
        ep_hei,
        all_closed_1h=(),
        post_bars=(),
        effective_price=D("0.0798"),  # -7.21%
        breakout_touched=False,
        all_closed_4h=c4h_bull,
        now=T0,
        peak_mfe_pct=D("2.75"),
    )
    assert reason_hei == "watchlist_dead_coil_drawdown"

    # 3. Healthy shallow pullback (VANA/VVV profile: -1.8% after 5h) -> PRESERVED
    ep_ok = _make_watch_episode(
        symbol="HEALTHYUSDT",
        setup_label="COIL_SPRING_LONG",
        signal_price=D("0.1000"),
        stop_price=D("0.0880"),
        target_1=D("0.1120"),
        target_2=D("0.1220"),
        published_at=T0 - timedelta(hours=5),
    )
    reason_ok, _ = _check_watchlist_structural_invalidation(
        ep_ok,
        all_closed_1h=(),
        post_bars=(),
        effective_price=D("0.0982"),  # -1.8%
        breakout_touched=False,
        all_closed_4h=c4h_bull,
        now=T0,
        peak_mfe_pct=D("0.50"),
    )
    assert reason_ok is None


# ---------------------------------------------------------------------------
# 3. INTEGRATION TESTS — REAL EVALUATOR ROUTING & CROSS-LAYER SQLITE LIFECYCLE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase1_integration_kb_disabled_by_default_and_ka_still_routes_core(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = request.getfixturevalue("kinetic_inputs")
    kb_opp = evaluate_v33_local_base_or_flag(**source)
    assert kb_opp is not None

    btc = [
        replace(b, open=D("100"), high=D("101"), low=D("99"), close=D("100"))
        for b in source["closed_1h"]
    ]
    eval_kwargs: dict[str, Any] = dict(
        inst=source["inst"],
        quote=source["quote"],
        market=None,
        derivatives_port=None,
        btc_candles=btc,
        macro_context=MacroSentimentContext(),
        mode=ScreenerMode.ALL,
        target_direction=Direction.LONG,
        preloaded_candles=(source["closed_1h"], source["closed_4h"], ()),
        explicit_derivatives=source["derivatives"],
    )

    # A) Default Phase 1 (`kinetic_ignition_v33_enabled=True, kinetic_local_base_enabled=False`):
    #    when core `_score_accumulation_setup` returns None, K-B must NOT inject a side-door card!
    s_phase1 = Settings(_env_file=None, kinetic_ignition_v33_enabled=True)
    scr_p1 = CryptoOpportunityScreener(
        s_phase1, evaluated_at=source["evaluated_at"], feature_contract="discovery_v2"
    )
    monkeypatch.setattr(scr_p1, "_score_accumulation_setup", lambda **kwargs: None)
    assert await scr_p1._evaluate_single(**eval_kwargs) == []

    # B) Explicit opt-in (`kinetic_local_base_enabled=True`): K-B side-door fires as opted in.
    s_optin = Settings(
        _env_file=None, kinetic_ignition_v33_enabled=True, kinetic_local_base_enabled=True
    )
    scr_opt = CryptoOpportunityScreener(
        s_optin, evaluated_at=source["evaluated_at"], feature_contract="discovery_v2"
    )
    monkeypatch.setattr(scr_opt, "_score_accumulation_setup", lambda **kwargs: None)
    opt_out = await scr_opt._evaluate_single(**eval_kwargs)
    assert len(opt_out) == 1 and opt_out[0].setup_label.value in (
        "MOMENTUM_EMERGING_LONG",
        "BREAKOUT_LONG",
    )

    # C) Phase 1 (`kinetic_local_base_enabled=False`) STILL routes core 5/5 setups via K-A!
    import algotrader.application.crypto_screener as cs_mod

    monkeypatch.setattr(scr_p1, "_score_accumulation_setup", lambda **kwargs: kb_opp)
    monkeypatch.setattr(
        cs_mod,
        "assess_kinetic_readiness",
        lambda *args, **kwargs: KineticAssessment(False, "WATCHLIST_COIL", D("0.8"), "quiet_coil"),
    )
    routed = await scr_p1._evaluate_single(**eval_kwargs)
    assert len(routed) == 1
    assert routed[0].publication_lane == "WATCHLIST_COIL"
    assert routed[0].kinetic_reason == "quiet_coil"


def test_phase2_integration_radar_and_watchlist_agree_across_sqlite_reload(tmp_path: Path) -> None:
    """End-to-end probe.py parity: below-EMA50 emerging setup passes Radar, survives soft demotion
    at the unchanged price, persists across SQLite reload, and invalidates cleanly on shelf break.
    """
    ema50 = D("1.21723")
    disc_px = D("1.0936")
    stop_px = D("1.0400")
    c4h = _flat_4h_bars(ema50, count=200, end_at=T0)
    c4h[-1] = replace(c4h[-1], close=disc_px, low=disc_px * D("0.99"), high=disc_px * D("1.01"))

    cand = {
        "symbol": "PROBEUSDT",
        "direction": "long",
        "setup_label": "MOMENTUM_EMERGING_LONG",
        "execution_mode": "EXECUTABLE",
        "score": "84.0",
        "tick_size": "0.0001",
        "first_seen_at": (T0 - timedelta(hours=1)).isoformat(),
        "evaluated_at": (T0 - timedelta(hours=1)).isoformat(),
        "discovery_price": str(disc_px),
        "current_price": str(disc_px),
        "suggested_entry": str(disc_px),
        "breakout_trigger": str(disc_px * D("1.005")),
        "suggested_stop": str(stop_px),
        "suggested_targets": [str(disc_px * D("1.08")), str(disc_px * D("1.15")), str(disc_px * D("1.22"))],
        "poc_price": str(disc_px * D("1.02")),
        "vah_price": str(disc_px * D("1.08")),
        "val_price": str(D("1.0500")),
        "checklist": [
            {"title": "Trend Baseline", "passed": True, "status": "passed", "detail": "ok"},
            {"title": "Anti-Chasing Validated", "passed": True, "status": "passed", "detail": "ok"},
            {"title": "Value Acceptance", "passed": True, "status": "passed", "detail": "ok"},
            {"title": "Volatility Compression", "passed": True, "status": "passed", "detail": "ok"},
            {"title": "Smart Money Absorption", "passed": True, "status": "passed", "detail": "ok"},
        ],
    }

    # 1. Radar retention verifies Trend Baseline PASSES at unchanged price 1.0936
    items, *_ = reverify_candidate_gates(
        cand,
        current_price=disc_px,
        ema50_4h=ema50,
    )
    trend_item = next(x for x in items if x["title"] == "Trend Baseline")
    assert trend_item["passed"] is True

    # 2. Enroll in SQLite AutoWatchlistService, soft-demote at unchanged price -> MUST stay WATCHLIST
    db = tmp_path / "phase2_parity.sqlite3"
    svc = AutoWatchlistService(db)
    ep = svc.enroll_candidate(cand, published_at=T0 - timedelta(hours=1), scan_id="scan-1")
    assert ep is not None
    ep_wl = replace(
        ep,
        status=AutoWatchStatus.WATCHLIST,
        radar_presence=RadarPresence.EVICTED_FROM_RADAR,
        was_promoted_to_watchlist=True,
    )
    ev_same = evaluate_auto_watch_episode(
        ep_wl,
        candles=(),
        candles_4h=c4h,
        live_price=disc_px,
        live_observed_at=T0,
        now=T0,
        emerging_monitoring=False,
    )
    assert ev_same.status is AutoWatchStatus.WATCHLIST

    # 3. Break below shared base_floor (1.06626) -> BOTH Radar and Watchlist invalidate!
    broken = D("1.0600")
    c4h_broken = list(c4h)
    c4h_broken[-1] = replace(c4h_broken[-1], close=broken, low=broken * D("0.995"))
    items_broken, *_ = reverify_candidate_gates(
        cand,
        current_price=broken,
        ema50_4h=ema50,
    )
    assert next(x for x in items_broken if x["title"] == "Trend Baseline")["passed"] is False

    ev_broken = evaluate_auto_watch_episode(
        ep_wl,
        candles=(),
        candles_4h=c4h_broken,
        live_price=broken,
        live_observed_at=T0,
        now=T0,
        emerging_monitoring=False,
    )
    assert ev_broken.status is AutoWatchStatus.HARD_INVALIDATED
    assert ev_broken.resolution_reason == "watchlist_trend_baseline_lost"

    # 4. Reload fresh service instance from SQLite to confirm clean persistence & zero handle leaks
    svc_reload = AutoWatchlistService(db)
    loaded = svc_reload.list_episodes(days=3, now=T0)
    assert len(loaded) == 1 and loaded[0].symbol == "PROBEUSDT"


# ---------------------------------------------------------------------------
# 4. SMOKE / LATENCY PERFORMANCE TEST
# ---------------------------------------------------------------------------


def test_phase1_phase2_smoke_latency_and_determinism() -> None:
    ema50 = D("1.21723")
    disc = D("1.0936")
    stop = D("1.0400")
    t0 = perf_counter()
    results = [
        evaluate_long_trend_baseline(
            setup_label="MOMENTUM_EMERGING_LONG",
            current_price=disc,
            ema50_4h=ema50,
            discovery_price=disc,
            stop_price=stop,
            ema_tolerance=D("0.985"),
        )
        for _ in range(5000)
    ]
    dt = perf_counter() - t0
    assert all(r == results[0] and r.passed for r in results)
    assert dt < 1.0, f"5,000 shared trend-baseline evaluations took {dt:.3f}s (>1.0s)"


# ---------------------------------------------------------------------------
# 5. REGRESSION TESTS — GRADUATION ATTRIBUTION LINKAGE & UNTRIGGERED PRUNING
# ---------------------------------------------------------------------------


def test_graduation_links_staging_and_radar_activation_plans_bidirectionally(tmp_path: Path) -> None:
    """Issue 1: Graduating a WATCHLIST_COIL preserves staging brackets AND records explicit
    linkage to Radar's UUID + activation brackets (RUNEUSDT live reproduction), enables
    UUID-matched SUPERSEDED eviction, and self-heals pre-fix graduated rows.
    """
    db = tmp_path / "grad_link.sqlite3"
    svc = AutoWatchlistService(db)
    t_stage = datetime(2026, 12, 1, 11, 24, 15, tzinfo=UTC)
    t_grad = datetime(2026, 12, 1, 12, 1, 58, tzinfo=UTC)
    t_evict = datetime(2026, 12, 1, 13, 2, 0, tzinfo=UTC)

    chk5 = [
        {"title": t, "passed": True, "status": "passed", "detail": "ok"}
        for t in (
            "Trend Baseline",
            "Anti-Chasing Validated",
            "Value Acceptance",
            "Volatility Compression",
            "Smart Money Absorption",
        )
    ]

    # 1. T=11:24Z — RUNEUSDT staged in WATCHLIST_COIL with staging brackets (0.5699 / 0.5396 / 0.6119)
    staging_cand = {
        "symbol": "RUNEUSDT",
        "direction": "long",
        "setup_label": "COIL_SPRING_LONG",
        "execution_mode": "RETEST_ENTRY",
        "score": "96.9",
        "tick_size": "0.0001",
        "current_price": "0.5835",
        "suggested_entry": "0.5699",
        "breakout_trigger": "0.6032",
        "suggested_stop": "0.5396",
        "suggested_targets": ["0.6119", "0.6400", "0.6800"],
        "first_seen_at": t_stage.isoformat(),
        "kinetic_reason": "retest_wait_routed_to_watchlist(va6=1.02)",
        "screening_policy_version": "alfa-v3.8.1-core-kinetic-1",
        "checklist": chk5,
    }
    ep_staged = svc.enroll_pre_ignition_coil(staging_cand, published_at=t_stage, scan_id="scan-stage")
    assert ep_staged is not None
    assert ep_staged.status is AutoWatchStatus.WATCHLIST
    assert ep_staged.radar_episode_id is None
    assert ep_staged.radar_activation is None

    # 2. T=12:01Z — Graduates onto ON_RADAR with distinct Radar UUID & activation brackets (0.6032 / 0.5489 / 0.6646)
    radar_uuid = "6312dcc2-4b69-45e7-98d8-e8b3203dfd36"
    radar_cand: dict[str, Any] = {
        "symbol": "RUNEUSDT",
        "direction": "long",
        "setup_label": "COIL_SPRING_LONG",
        "execution_mode": "CEILING_BREAKOUT",
        "score": "100.0",
        "tick_size": "0.0001",
        "current_price": "0.5937",
        "suggested_entry": "0.6032",
        "breakout_trigger": "0.6032",
        "suggested_stop": "0.5489",
        "suggested_targets": ["0.6646", "0.7000", "0.7400"],
        "first_seen_at": t_grad.isoformat(),
        "radar_status_label": "AT ENTRY ZONE",
        "radar_signal": {
            "episode_id": radar_uuid,
            "first_seen_at": t_grad.isoformat(),
            "scan_id": "scan-grad",
        },
        "screening_policy_version": "alfa-v3.8.1-core-kinetic-1",
        "checklist": chk5,
    }
    svc.sync_from_scan(
        published_opportunities=[radar_cand],
        radar_events=[],
        now=t_grad,
        scan_id="scan-grad",
    )

    # Radar opportunity dict is annotated bidirectionally with staging/ledger episode ID
    assert radar_cand["staging_episode_id"] == ep_staged.episode_id
    assert radar_cand["ledger_episode_id"] == ep_staged.episode_id

    # Reload from SQLite and verify immutable staging plan + linked activation plan
    svc_reload = AutoWatchlistService(db)
    eps = svc_reload.list_episodes(days=2, now=t_grad)
    assert len(eps) == 1
    grad = eps[0]
    assert grad.episode_id == ep_staged.episode_id
    assert grad.status is AutoWatchStatus.ON_RADAR
    assert grad.graduation_count == 1
    assert grad.entry_price == D("0.5699")
    assert grad.stop_price == D("0.5396")
    assert grad.target_1 == D("0.6119")
    assert grad.radar_episode_id == radar_uuid
    assert grad.radar_activation is not None
    assert grad.radar_activation["radar_episode_id"] == radar_uuid
    assert grad.radar_activation["staging_episode_id"] == ep_staged.episode_id
    assert grad.radar_activation["entry_price"] == "0.6032"
    assert grad.radar_activation["stop_price"] == "0.5489"
    assert grad.radar_activation["target_1"] == "0.6646"

    # Wire serialization exposes both staging and activation returns side by side
    tracked = replace(grad, last_observed_price=D("0.6100"), has_observations=True)
    wire = tracked.as_dict(now=t_grad + timedelta(minutes=30))
    assert wire["radar_episode_id"] == radar_uuid
    assert wire["staging_episode_id"] == ep_staged.episode_id
    assert wire["radar_activation"]["entry_price"] == pytest.approx(0.6032)
    assert wire["radar_activation"]["stop_price"] == pytest.approx(0.5489)
    assert wire["radar_activation"]["target_1"] == pytest.approx(0.6646)
    expected_act_ret = (0.6100 - 0.5937) / 0.5937 * 100.0
    assert wire["radar_activation"]["activation_return_pct"] == pytest.approx(expected_act_ret, abs=0.05)

    # 2b. Self-heal backfill: a pre-fix graduated row with radar_episode_id=None gets linked on next scan
    legacy_grad = replace(grad, radar_episode_id=None, radar_activation=None)
    with svc_reload._lock, svc_reload._get_connection() as conn:
        conn.execute(
            "UPDATE radar_auto_watchlist SET radar_episode_id = NULL, radar_activation_json = NULL WHERE episode_id = ?",
            (legacy_grad.episode_id,),
        )
    healed = svc_reload.enroll_candidate(radar_cand, published_at=t_grad + timedelta(minutes=5), scan_id="scan-heal")
    assert healed is not None
    assert healed.episode_id == ep_staged.episode_id
    assert healed.radar_episode_id == radar_uuid
    assert healed.radar_activation is not None
    assert healed.radar_activation["entry_price"] == "0.6032"

    # 3. Explicit SUPERSEDED eviction keyed ONLY by Radar UUID matches and evicts graduated row
    new_radar_uuid = "99999999-aaaa-bbbb-cccc-111111111111"
    replacement_cand: dict[str, Any] = {
        **radar_cand,
        "setup_label": "VCP_COMPRESSION_LONG",
        "current_price": "0.6050",
        "first_seen_at": t_evict.isoformat(),
        "radar_signal": {
            "episode_id": new_radar_uuid,
            "first_seen_at": t_evict.isoformat(),
            "scan_id": "scan-evict",
        },
    }
    svc_reload.sync_from_scan(
        published_opportunities=[replacement_cand],
        radar_events=[
            {
                "symbol": "RUNEUSDT",
                "at": t_evict.isoformat(),
                "state": "SUPERSEDED",
                "retained": False,
                "reason": "replaced_by_new_thesis",
                "candidate": {
                    "symbol": "RUNEUSDT",
                    "direction": "long",
                    "setup_label": "COIL_SPRING_LONG",
                    "current_price": "0.6050",
                    "radar_signal": {"episode_id": radar_uuid},
                    "checklist": chk5,
                },
            }
        ],
        now=t_evict,
        scan_id="scan-evict",
    )
    all_after = {e.episode_id: e for e in svc_reload.list_episodes(days=2, now=t_evict)}
    assert all_after[ep_staged.episode_id].status is AutoWatchStatus.HARD_INVALIDATED
    assert all_after[ep_staged.episode_id].eviction_reason == "replaced_by_new_thesis"
    assert all_after[ep_staged.episode_id].radar_episode_id == radar_uuid
    assert all_after[new_radar_uuid].status is AutoWatchStatus.ON_RADAR
    assert all_after[new_radar_uuid].radar_episode_id == new_radar_uuid


def test_dead_coil_pruning_skips_watchlist_episodes_with_observed_triggers() -> None:
    """Issue 2: Dead-coil drawdown pruning applies ONLY to untriggered staging coils.
    Episodes with an observed breakout trigger (or observed retest entry in retest-eligible
    modes) must NOT be hard-invalidated by `watchlist_dead_coil_drawdown` before their stop.
    """
    c4h_bull = _flat_4h_bars(D("80.0"))  # Well below price so EMA50 baseline stays intact

    # A. CEILING_BREAKOUT episode whose breakout trigger (100.10, +0.1%) WAS observed,
    #    then pulls back to 95.80 (-4.2% at 5h, above stop 93.00 and above failed_breakout_rejection's
    #    peak*0.955 = 95.64 threshold) -> MUST NOT prune via watchlist_dead_coil_drawdown!
    ep_bo = _make_watch_episode(
        symbol="TRIGBOUSDT",
        setup_label="COIL_SPRING_LONG",
        signal_price=D("100.0"),
        stop_price=D("93.0"),
        target_1=D("112.0"),
        target_2=D("120.0"),
        published_at=T0 - timedelta(hours=5),
    )
    ep_bo = replace(ep_bo, execution_mode="CEILING_BREAKOUT", trigger_price=D("100.1"))
    bars_bo = [
        Candle(
            opened_at=T0 - timedelta(hours=5 - h),
            closed_at=T0 - timedelta(hours=4 - h),
            open=D("100.0") if h == 0 else D("97.0"),
            high=D("100.15") if h == 0 else D("97.5"),  # Touches trigger 100.10 (+0.15% < 1.0% MFE)
            low=D("96.5"),
            close=D("96.8"),
            volume=D("1000"),
            quote_volume=D("97000"),
            closed=True,
        )
        for h in range(5)
    ]
    res_bo = evaluate_auto_watch_episode(
        ep_bo,
        candles=bars_bo,
        candles_4h=c4h_bull,
        live_price=D("95.8"),  # -4.2% (would hit fast_dead_bleed if untriggered!)
        live_observed_at=T0,
        now=T0,
    )
    assert res_bo.breakout_touched is True
    assert res_bo.status is AutoWatchStatus.WATCHLIST
    assert res_bo.resolution_reason != "watchlist_dead_coil_drawdown"

    # Also verify graduated+demoted episode with observed trigger at -6.2% (7h, above stop 93.0) stays alive
    ep_bo_6h = replace(ep_bo, published_at=T0 - timedelta(hours=7), graduation_count=1, breakout_touched=True)
    reason_6h, _ = _check_watchlist_structural_invalidation(
        ep_bo_6h,
        all_closed_1h=(),
        post_bars=(),
        effective_price=D("93.8"),  # -6.2%
        breakout_touched=True,
        all_closed_4h=c4h_bull,
        now=T0,
        peak_mfe_pct=D("0.85"),
    )
    assert reason_6h is None

    # B. RETEST_PULLBACK episode whose retest entry (98.0) WAS observed -> MUST NOT prune!
    ep_ret = replace(
        ep_bo,
        symbol="TRIGRETUSDT",
        execution_mode="RETEST_PULLBACK",
        entry_price=D("98.0"),
        trigger_price=D("103.0"),
        stop_price=D("92.0"),
    )
    bars_ret = [
        Candle(
            opened_at=T0 - timedelta(hours=5 - h),
            closed_at=T0 - timedelta(hours=4 - h),
            open=D("99.5") if h == 0 else D("96.5"),
            high=D("100.2") if h == 0 else D("97.0"),
            low=D("97.8") if h == 0 else D("95.8"),  # Touches retest entry 98.0
            close=D("96.0"),
            volume=D("1000"),
            quote_volume=D("96000"),
            closed=True,
        )
        for h in range(5)
    ]
    res_ret = evaluate_auto_watch_episode(
        ep_ret,
        candles=bars_ret,
        candles_4h=c4h_bull,
        live_price=D("95.5"),  # -4.5%
        live_observed_at=T0,
        now=T0,
    )
    assert res_ret.retest_touched is True
    assert res_ret.status is AutoWatchStatus.WATCHLIST
    assert res_ret.resolution_reason != "watchlist_dead_coil_drawdown"

    # C. Control — strictly UN-TRIGGERED CEILING_BREAKOUT coil (-4.5% at 5h, trigger 102.0 never touched) IS pruned!
    ep_untrig = replace(ep_bo, symbol="UNTRIGUSDT", trigger_price=D("102.0"))
    bars_untrig = [
        Candle(
            opened_at=T0 - timedelta(hours=5 - h),
            closed_at=T0 - timedelta(hours=4 - h),
            open=D("99.5") if h == 0 else D("96.5"),
            high=D("100.3") if h == 0 else D("97.0"),  # Never touches 102.0 trigger
            low=D("96.0"),
            close=D("96.2"),
            volume=D("1000"),
            quote_volume=D("96000"),
            closed=True,
        )
        for h in range(5)
    ]
    res_untrig = evaluate_auto_watch_episode(
        ep_untrig,
        candles=bars_untrig,
        candles_4h=c4h_bull,
        live_price=D("95.5"),
        live_observed_at=T0,
        now=T0,
    )
    assert res_untrig.breakout_touched is False
    assert res_untrig.status is AutoWatchStatus.HARD_INVALIDATED
    assert res_untrig.resolution_reason == "watchlist_dead_coil_drawdown"


def test_range_bottom_coil_admitted_near_ema50_is_not_killed_at_unchanged_price() -> None:
    """Live CAPUSDT regression: RANGE_BOTTOM_ACCUMULATION_LONG admitted at 0.9826 * 4H EMA50
    (0.09079 vs EMA50 0.0924, entry 0.08942, VAL 0.0887) must survive Watchlist & Radar
    re-verification at -0.12% (0.090685) and down to its 0.08942 entry, while invalidating
    cleanly if price breaks below the 0.960 * 4H EMA50 base-consolidation floor (0.08870).
    """
    ema50 = D("0.0924")
    c4h = _flat_4h_bars(ema50)
    t_pub = T0 - timedelta(seconds=78)
    ep_cap = _make_watch_episode(
        symbol="CAPUSDT",
        setup_label="RANGE_BOTTOM_ACCUMULATION_LONG",
        signal_price=D("0.09079"),
        stop_price=D("0.08355"),
        target_1=D("0.09675"),
        target_2=D("0.10267"),
        val_price=D("0.08870"),
        published_at=t_pub,
        was_promoted=False,
    )
    ep_cap = replace(
        ep_cap,
        execution_mode="RETEST_ACCUMULATION",
        entry_price=D("0.08942"),
        trigger_price=D("0.09521"),
    )

    # 1. 78 seconds later at -0.12% (0.090685) -> MUST stay alive in WATCHLIST!
    res_same = evaluate_auto_watch_episode(
        ep_cap,
        candles=(),
        candles_4h=c4h,
        live_price=D("0.090685"),
        live_observed_at=T0,
        now=T0,
    )
    assert res_same.status is AutoWatchStatus.WATCHLIST

    # 2. Healthy pullback to its own suggested entry (0.08942, 0.9677 * EMA50) -> stays alive!
    res_entry = evaluate_auto_watch_episode(
        ep_cap,
        candles=(),
        candles_4h=c4h,
        live_price=D("0.08942"),
        live_observed_at=T0,
        now=T0,
    )
    assert res_entry.status is AutoWatchStatus.WATCHLIST
    assert res_entry.retest_touched is True

    # 3. Breakdown below 0.960 * EMA50 (0.088704) -> cleanly invalidated!
    c4h_lost = list(c4h)
    c4h_lost[-1] = replace(c4h_lost[-1], close=D("0.0880"), low=D("0.0875"))
    res_lost = evaluate_auto_watch_episode(
        ep_cap,
        candles=(),
        candles_4h=c4h_lost,
        live_price=D("0.0880"),
        live_observed_at=T0,
        now=T0,
    )
    assert res_lost.status is AutoWatchStatus.HARD_INVALIDATED
    assert res_lost.resolution_reason == "watchlist_trend_baseline_lost"
