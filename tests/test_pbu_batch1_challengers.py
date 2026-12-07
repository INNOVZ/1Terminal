"""Tests for PBU Batch 1 shadow challengers:

1. Frozen 1H EMA20 rejection-close distance (`dist_below_1h_ema20_pct` & `<= 6.0%` shadow cap).
2. Independent-path `24h / 33%@0.75R + BE -> 2.5R` paired exit challenger (`advance_pbu_25r_runner`),
   preserving baseline episode state, `realized_r`, and M3a gates untouched.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from algotrader.application.post_blowoff_unwind_watch import PostBlowoffUnwindWatchService
from algotrader.config import Settings
from algotrader.domain.models import (
    AssetClass,
    Candle,
    Instrument,
    InstrumentId,
    MarketKind,
    Quote,
    Venue,
)
from algotrader.domain.post_blowoff_unwind_watch import (
    DEFAULT_PBU_POLICY,
    PBU_EMA20_DIST_CAP_SHADOW_PCT,
    PbuTrack,
    PbuWatchEpisode,
    PbuWatchState,
    advance_pbu_25r_runner,
    advance_pbu_episode,
    compute_pbu_rejection_ema20_distance_pct,
    has_complete_pbu_25r_outcome,
    passes_pbu_ema20_distance_cap,
    summarize_pbu_episodes,
)
from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore
from scripts.research_pbu_m3_scorecard import build_m3_scorecard


def _bar(opened_at: datetime, open_: str, high: str, low: str, close: str) -> Candle:
    return Candle(
        opened_at=opened_at,
        closed_at=opened_at + timedelta(hours=1),
        open=Decimal(open_),
        high=Decimal(high),
        low=Decimal(low),
        close=Decimal(close),
        volume=Decimal("1000"),
        quote_volume=Decimal("100000"),
        closed=True,
    )


def _quote(symbol: str, last: str, ts: datetime) -> Quote:
    px = Decimal(last)
    return Quote(
        instrument_id=InstrumentId(Venue.BINANCE_USDM, symbol),
        bid=px,
        ask=px * Decimal("1.0002"),
        last=px,
        quote_volume_24h=Decimal("50000000"),
        price_change_pct_24h=Decimal("-5.0"),
        observed_at=ts,
        received_at=ts,
        exchange_observed_at=ts,
        book_observed_at=ts,
        ticker_observed_at=ts,
    )


def _episode(
    *,
    symbol: str = "TESTUSDT",
    enrolled_at: datetime | None = None,
    entry: str = "100",
    risk_fraction: str = "0.10",
    dist_ema20: Decimal | None = Decimal("3.5000"),
) -> PbuWatchEpisode:
    t0 = enrolled_at or datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    entry_d = Decimal(entry)
    rf = Decimal(risk_fraction)
    return PbuWatchEpisode(
        episode_id=f"ep-{symbol}",
        symbol=symbol,
        base_asset=symbol.replace("USDT", ""),
        state=PbuWatchState.WATCHING,
        enrolled_at=t0,
        expires_at=t0 + timedelta(hours=24),
        updated_at=t0,
        entry_price=entry_d,
        stop_price=entry_d * (Decimal("1") + rf),
        target_price=entry_d * (Decimal("1") - Decimal("2") * rf),
        atr_1h=entry_d * Decimal("0.03"),
        risk_fraction=rf,
        range_48h_pct=Decimal("45"),
        drawdown_from_peak_pct=Decimal("-20"),
        pos_in_range_48h=Decimal("0.30"),
        quote_volume_24h=Decimal("40000000"),
        latest_price=entry_d,
        track=PbuTrack.HTF_DOWNTREND_FAILED_RETEST,
        peak_price=entry_d * Decimal("1.4"),
        hours_since_peak=10,
        pre_peak_pump_pct=Decimal("55"),
        rsi_1h=Decimal("42"),
        conviction_tier="tier_a",
        rel_ret_6h_vs_btc=Decimal("-5.0"),
        below_ema80=True,
        dist_below_1h_ema20_pct=dist_ema20,
        partial_t1_075r_t2_25r_state="pending",
    )


def test_ema20_distance_formula_and_shadow_cap_boundaries() -> None:
    dist = compute_pbu_rejection_ema20_distance_pct(Decimal("94"), Decimal("100"))
    assert dist == Decimal("6.0000")
    assert passes_pbu_ema20_distance_cap(dist) is True
    assert passes_pbu_ema20_distance_cap(Decimal("6.0001")) is False
    assert passes_pbu_ema20_distance_cap(Decimal("-1.5")) is True
    assert passes_pbu_ema20_distance_cap(None) is None
    assert Decimal("6.0") == PBU_EMA20_DIST_CAP_SHADOW_PCT


def test_25r_runner_stays_pending_on_baseline_2r_hit_then_hits_25r() -> None:
    t0 = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    ep = _episode(enrolled_at=t0, entry="100", risk_fraction="0.10")
    # Entry=100, Stop=110 (+10%), 0.75R=92.5, 2.0R=80, 2.5R=75, BE=99.8.
    b1 = _bar(t0, "100", "102", "90", "91")      # Arms 0.75R (low=90 <= 92.5)
    b2 = _bar(t0 + timedelta(hours=1), "91", "95", "79", "82")  # Hits 2.0R (low=79 <= 80), NOT 2.5R (75)

    res = advance_pbu_episode(
        ep,
        now=t0 + timedelta(hours=2),
        quote=None,
        closed_1h_bars=[b1, b2],
        policy=DEFAULT_PBU_POLICY,
    )
    # Baseline freezes at TARGET_REACHED (2.0R) cleanly.
    assert res.state is PbuWatchState.TARGET_REACHED
    assert res.resolved_at == t0 + timedelta(hours=2)
    assert res.realized_r == Decimal("1.980")
    assert res.partial_t1_075r_be_simulated_r is not None
    # Independent 2.5R arm MUST stay pending (never prematurely settled at 2.0R).
    assert res.partial_t1_075r_t2_25r_armed is True
    assert res.partial_t1_075r_t2_25r_state == "pending"
    assert res.partial_t1_075r_t2_25r_be_simulated_r is None
    assert res.partial_t1_075r_t2_25r_resolved_at is None
    assert not has_complete_pbu_25r_outcome(res)

    # Bar 3 drops to 74 (<= 75 -> hits 2.5R target!).
    b3 = _bar(t0 + timedelta(hours=2), "82", "84", "74", "76")
    finished = advance_pbu_25r_runner(
        res,
        now=t0 + timedelta(hours=3),
        quote=None,
        closed_1h_bars=[b1, b2, b3],
        policy=DEFAULT_PBU_POLICY,
    )
    # Baseline fields are 100% untouched.
    assert finished.state is PbuWatchState.TARGET_REACHED
    assert finished.resolved_at == res.resolved_at
    assert finished.realized_r == res.realized_r
    assert finished.partial_t1_075r_be_simulated_r == res.partial_t1_075r_be_simulated_r
    # 2.5R arm completes cleanly with higher R than 2.0R partial.
    assert finished.partial_t1_075r_t2_25r_state == "target_25r"
    assert finished.partial_t1_075r_t2_25r_resolved_at == t0 + timedelta(hours=3)
    assert finished.partial_t1_075r_t2_25r_be_simulated_r is not None
    assert finished.partial_t1_075r_t2_25r_be_simulated_r > res.partial_t1_075r_be_simulated_r
    assert has_complete_pbu_25r_outcome(finished)


def test_25r_runner_be_stop_and_incomplete_gap_after_baseline_2r_hit() -> None:
    t0 = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    ep = _episode(enrolled_at=t0, entry="100", risk_fraction="0.10")
    b1 = _bar(t0, "100", "102", "90", "91")
    b2 = _bar(t0 + timedelta(hours=1), "91", "95", "79", "82")
    res = advance_pbu_episode(
        ep, now=t0 + timedelta(hours=2), quote=None, closed_1h_bars=[b1, b2], policy=DEFAULT_PBU_POLICY
    )
    assert res.partial_t1_075r_t2_25r_state == "pending"

    # Path B: bounces back to BE (99.8) on bar 3 -> locks blended BE (~+0.241R) while baseline stays +1.980R.
    b3_be = _bar(t0 + timedelta(hours=2), "82", "100.5", "81", "100")
    be_done = advance_pbu_25r_runner(
        res,
        now=t0 + timedelta(hours=3),
        quote=None,
        closed_1h_bars=[b1, b2, b3_be],
        policy=DEFAULT_PBU_POLICY,
    )
    assert be_done.state is PbuWatchState.TARGET_REACHED
    assert be_done.realized_r == Decimal("1.980")
    assert be_done.partial_t1_075r_t2_25r_state == "be_stop"
    assert be_done.partial_t1_075r_t2_25r_be_simulated_r == Decimal("0.241")
    assert has_complete_pbu_25r_outcome(be_done)

    # Path D: missing bars at 24h expiry -> marks incomplete & None R (never miscounted).
    inc = advance_pbu_25r_runner(
        res,
        now=t0 + timedelta(hours=24),
        quote=None,
        closed_1h_bars=[b1, b2],  # missing hours 2..23
        policy=DEFAULT_PBU_POLICY,
    )
    assert inc.state is PbuWatchState.TARGET_REACHED
    assert inc.realized_r == Decimal("1.980")
    assert inc.partial_t1_075r_t2_25r_state == "incomplete"
    assert inc.partial_t1_075r_t2_25r_be_simulated_r is None
    assert not has_complete_pbu_25r_outcome(inc)


def test_store_roundtrip_and_pending_25r_query_with_legacy_compatibility(tmp_path: Path) -> None:
    store = PostBlowoffUnwindWatchStore(tmp_path / "pbu.sqlite")
    t0 = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    ep = _episode(symbol="RUNUSDT", enrolled_at=t0, dist_ema20=Decimal("4.2500"))
    b1 = _bar(t0, "100", "102", "90", "91")
    b2 = _bar(t0 + timedelta(hours=1), "91", "95", "79", "82")
    resolved_pending = advance_pbu_episode(
        ep, now=t0 + timedelta(hours=2), quote=None, closed_1h_bars=[b1, b2], policy=DEFAULT_PBU_POLICY
    )
    store.save_cycle(
        {"cycle_id": "c1", "evaluated_at": (t0 + timedelta(hours=2)).isoformat(), "status": "ok"},
        [resolved_pending],
    )
    loaded = store.get_episode(resolved_pending.episode_id)
    assert loaded is not None
    assert loaded.dist_below_1h_ema20_pct == Decimal("4.2500")
    assert loaded.partial_t1_075r_t2_25r_state == "pending"
    assert loaded.partial_t1_075r_t2_25r_be_simulated_r is None

    pending = store.pending_25r_runner_episodes()
    assert [p.episode_id for p in pending] == [resolved_pending.episode_id]

    # Backward compatibility: legacy JSON missing new keys deserializes cleanly as None.
    raw = json.loads(store._serialize_episode(loaded))
    for k in (
        "dist_below_1h_ema20_pct",
        "partial_t1_075r_t2_25r_armed",
        "partial_t1_075r_t2_25r_be_simulated_r",
        "partial_t1_075r_t2_25r_state",
        "partial_t1_075r_t2_25r_resolved_at",
    ):
        raw.pop(k, None)
    legacy = store._deserialize_episode(json.dumps(raw))
    assert legacy.dist_below_1h_ema20_pct is None
    assert legacy.partial_t1_075r_t2_25r_state is None
    assert legacy.partial_t1_075r_t2_25r_be_simulated_r is None


@pytest.mark.asyncio
async def test_service_continues_pending_25r_runner_without_taking_active_slot(tmp_path: Path) -> None:
    store = PostBlowoffUnwindWatchStore(tmp_path / "pbu_svc.sqlite")
    t0 = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    ep = _episode(symbol="RUNUSDT", enrolled_at=t0, entry="100", risk_fraction="0.10")
    b1 = _bar(t0, "100", "102", "90", "91")
    b2 = _bar(t0 + timedelta(hours=1), "91", "95", "79", "82")
    b3 = _bar(t0 + timedelta(hours=2), "82", "84", "74", "76")
    res = advance_pbu_episode(
        ep, now=t0 + timedelta(hours=2), quote=None, closed_1h_bars=[b1, b2], policy=DEFAULT_PBU_POLICY
    )
    store.save_cycle(
        {"cycle_id": "seed", "evaluated_at": (t0 + timedelta(hours=2)).isoformat(), "status": "ok"},
        [res],
    )

    inst = Instrument(
        id=InstrumentId(Venue.BINANCE_USDM, "RUNUSDT"),
        base_asset="RUN",
        quote_asset="USDT",
        asset_class=AssetClass.CRYPTO,
        market_kind=MarketKind.FUTURES,
        trading=True,
        price_tick=Decimal("0.01"),
        quantity_step=Decimal("1"),
        min_quantity=Decimal("1"),
        min_notional=Decimal("5"),
    )

    class _FakeMarket:
        async def instruments(self) -> list[Instrument]:
            return [inst]

        async def quotes(self, instruments: list[Instrument]) -> list[Quote]:
            return [_quote("RUNUSDT", "76", t0 + timedelta(hours=3))]

        async def candles(self, instrument: Instrument, timeframe: str, limit: int) -> list[Candle]:
            return [b1, b2, b3]

    settings = Settings(pbu_minute_outcomes_enabled=False)
    svc = PostBlowoffUnwindWatchService(store, settings)
    cycle = await svc.run_cycle(_FakeMarket(), evaluated_at=t0 + timedelta(hours=3))  # type: ignore[arg-type]

    assert cycle["active_count"] == 0
    assert cycle["pending_25r_runners_checked"] == 1
    assert cycle["pending_25r_runners_completed"] == 1
    assert store.pending_25r_runner_episodes() == []
    updated = store.get_episode(res.episode_id)
    assert updated is not None
    assert updated.state is PbuWatchState.TARGET_REACHED
    assert updated.partial_t1_075r_t2_25r_state == "target_25r"
    assert updated.partial_t1_075r_t2_25r_be_simulated_r is not None


@pytest.mark.asyncio
async def test_m3_scorecard_batch1_challenger_slices_and_complete_path_gating() -> None:
    t0 = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)

    def _row(
        idx: int,
        *,
        dist: float | None,
        r_base: float,
        r_20: float,
        r_25: float | None,
        state_25: str | None,
        resolved_25_offset_h: int | None = None,
    ) -> dict[str, Any]:
        enr = t0 + timedelta(hours=idx)
        res_t = enr + timedelta(hours=4)
        res_25 = (enr + timedelta(hours=resolved_25_offset_h)) if resolved_25_offset_h is not None else None
        return {
            "episode_id": f"b1-{idx}",
            "symbol": f"T{idx}USDT",
            "policy_version": DEFAULT_PBU_POLICY.version,
            "state": "target_reached" if r_base > 0 else "stop_breached",
            "enrolled_at": enr.isoformat(),
            "resolved_at": res_t.isoformat(),
            "conviction_tier": "tier_a",
            "pre_peak_pump_pct": 50.0,
            "rel_ret_6h_vs_btc": -4.0,
            "hours_since_peak": 8,
            "rsi_1h": 42.0,
            "risk_pct": 10.0,
            "dist_below_1h_ema20_pct": dist,
            "realized_r": r_base,
            "be_simulated_r": r_base,
            "partial_t1_be_simulated_r": r_20,
            "partial_t1_075r_be_simulated_r": r_20,
            "partial_t1_075r_t2_25r_be_simulated_r": r_25,
            "partial_t1_075r_t2_25r_state": state_25,
            "partial_t1_075r_t2_25r_resolved_at": res_25.isoformat() if res_25 else None,
        }

    rows = [
        _row(1, dist=3.2, r_base=1.98, r_20=1.56, r_25=1.89, state_25="target_25r", resolved_25_offset_h=8),
        _row(2, dist=8.5, r_base=-1.02, r_20=-1.02, r_25=-1.02, state_25="stop_breached", resolved_25_offset_h=4),
        # Pending runner after baseline 2.0R hit -> MUST NOT be counted in 2.5R paired stats yet!
        _row(3, dist=4.0, r_base=1.98, r_20=1.56, r_25=None, state_25="pending"),
        # Incomplete runner -> MUST NOT be counted in 2.5R paired stats!
        _row(4, dist=5.5, r_base=1.98, r_20=1.56, r_25=None, state_25="incomplete"),
        # Legacy episode (dist=None, state_25=None) -> MUST NOT pollute EMA20<=6 or 2.5R stats!
        _row(5, dist=None, r_base=1.50, r_20=1.20, r_25=None, state_25=None),
    ]

    report = await build_m3_scorecard(rows, archive_dir=None)
    m3a = report["m3a_exit_selection"]
    # Baseline 4-arm M3a counts all 5 resolved episodes untouched.
    assert m3a["primary"]["paired_measured_count"] == 5

    # 2.5R challenger counts ONLY the 2 complete-path episodes.
    c25 = m3a["challenger_25r_exit_read_only"]
    assert c25["complete_path_count"] == 2
    assert c25["paired_complete_count"] == 2
    assert c25["pending_runner_count"] == 1
    assert c25["incomplete_path_count"] == 1
    assert c25["untracked_legacy_count"] == 1
    assert c25["paired_arms"]["partial33_t1_075r_be_t2_25r"]["net_r"] == 0.87

    # EMA20 <= 6% slice has 3 episodes (rows 1, 3, 4); > 6% has 1 (row 2); legacy None excluded.
    assert m3a["ema20_dist_challenger_spec"]["recorded_tier_a_count"] == 4
    assert m3a["ema20_dist_challenger_spec"]["untracked_legacy_tier_a_count"] == 1
    assert m3a["parallel_challengers_read_only"]["tier_a_ema20_dist_le_6"]["resolved_count"] == 3
    assert m3a["parallel_challengers_read_only"]["tier_a_ema20_dist_gt_6"]["resolved_count"] == 1

    # Domain summary also exposes read-only slices cleanly.
    dom = summarize_pbu_episodes([_episode(symbol="A", dist_ema20=Decimal("4.0")), _episode(symbol="B", dist_ema20=Decimal("8.0"))])
    assert dom["by_quality"]["tier_a_ema20_dist_le_6"]["total_episodes"] == 1
    assert dom["by_quality"]["tier_a_ema20_dist_gt_6"]["total_episodes"] == 1


@pytest.mark.asyncio
async def test_deferred_or_unfetched_pending_25r_runner_stays_pending_during_grace(tmp_path: Path) -> None:
    store = PostBlowoffUnwindWatchStore(tmp_path / "pbu_defer.sqlite")
    t0 = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    ep = _episode(symbol="DEFERUSDT", enrolled_at=t0, entry="100", risk_fraction="0.10")
    b1 = _bar(t0, "100", "102", "90", "91")
    b2 = _bar(t0 + timedelta(hours=1), "91", "95", "79", "82")
    res = advance_pbu_episode(
        ep, now=t0 + timedelta(hours=2), quote=None, closed_1h_bars=[b1, b2], policy=DEFAULT_PBU_POLICY
    )
    store.save_cycle(
        {"cycle_id": "seed", "evaluated_at": (t0 + timedelta(hours=2)).isoformat(), "status": "ok"},
        [res],
    )

    inst = Instrument(
        id=InstrumentId(Venue.BINANCE_USDM, "DEFERUSDT"),
        base_asset="DEFER",
        quote_asset="USDT",
        asset_class=AssetClass.CRYPTO,
        market_kind=MarketKind.FUTURES,
        trading=True,
        price_tick=Decimal("0.01"),
        quantity_step=Decimal("1"),
        min_quantity=Decimal("1"),
        min_notional=Decimal("5"),
    )

    class _FailingCandleMarket:
        async def instruments(self) -> list[Instrument]:
            return [inst]

        async def quotes(self, instruments: list[Instrument]) -> list[Quote]:
            return [_quote("DEFERUSDT", "82", t0 + timedelta(hours=24))]

        async def candles(self, instrument: Instrument, timeframe: str, limit: int) -> list[Candle]:
            raise RuntimeError("transient_binance_timeout")

    svc = PostBlowoffUnwindWatchService(store, Settings(pbu_minute_outcomes_enabled=False))
    # Exactly at expiry (within MINUTE_REPAIR_GRACE): transient fetch failure MUST keep runner pending.
    await svc.run_cycle(_FailingCandleMarket(), evaluated_at=t0 + timedelta(hours=24))  # type: ignore[arg-type]
    after_transient = store.get_episode(res.episode_id)
    assert after_transient is not None
    assert after_transient.partial_t1_075r_t2_25r_state == "pending"

    # Past MINUTE_REPAIR_GRACE (expires_at + 4h): unrecoverable gap cleanly resolves to "incomplete".
    await svc.run_cycle(_FailingCandleMarket(), evaluated_at=t0 + timedelta(hours=28))  # type: ignore[arg-type]
    after_grace = store.get_episode(res.episode_id)
    assert after_grace is not None
    assert after_grace.partial_t1_075r_t2_25r_state == "incomplete"
    assert after_grace.partial_t1_075r_t2_25r_be_simulated_r is None
