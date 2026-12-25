"""Regression & adversarial tests for Core + G2 Architectural Hardening (Fixes V1, V2, V3)."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from algotrader.adapters.external.models import MacroSentimentContext
from algotrader.application import kinetic_scout_service as scout_mod
from algotrader.application.auto_watchlist_service import AutoWatchlistService
from algotrader.application.crypto_screener import CryptoOpportunityScreener
from algotrader.application.kinetic_scout_service import KineticScoutService
from algotrader.config import Settings
from algotrader.domain.auto_watchlist import AutoWatchStatus
from algotrader.domain.coil_graduation import (
    MIN_G2_TRIGGER_TO_T1_ROOM_PCT,
    MIN_G2_TRIGGER_TO_T2_ROOM_PCT,
    has_graduatable_trigger_room,
)
from algotrader.domain.crypto_screener_models import (
    ChecklistVerification,
    CryptoMarketRegime,
    CryptoOpportunity,
    CryptoScreenerScoreBreakdown,
    SetupLabel,
)
from algotrader.domain.kinetic_readiness import is_actionable_watchlist_coil
from algotrader.domain.models import (
    AssetClass,
    Candle,
    DerivativesSnapshot,
    Direction,
    Instrument,
    InstrumentId,
    MarketKind,
    Quote,
    Venue,
)
from algotrader.domain.screener_policy import publication_rejection_reasons
from tests.test_coil_graduation_challenger import _deriv, _staged_episode
from tests.test_kinetic_scout_service import _series_15m

D = Decimal
NOW = datetime(2026, 12, 25, 3, 6, tzinfo=UTC)


def _inst(symbol: str, tick: str = "0.0001") -> Instrument:
    return Instrument(
        id=InstrumentId(Venue.BINANCE_USDM, symbol),
        base_asset=symbol.removesuffix("USDT"),
        quote_asset="USDT",
        asset_class=AssetClass.CRYPTO,
        market_kind=MarketKind.FUTURES,
        price_tick=D(tick),
        quantity_step=D("1"),
        min_quantity=D("1"),
        min_notional=D("5"),
        trading=True,
    )


def _opp(
    symbol: str,
    *,
    setup_label: SetupLabel = SetupLabel.COIL_SPRING_LONG,
    publication_lane: str = "ON_RADAR",
    kinetic_reason: str | None = "dip_coil_igniting(va6=1.88)",
    current_price: str = "0.04021",
    suggested_entry: str = "0.03873",
    breakout_trigger: str | None = "0.04050",
    suggested_stop: str = "0.03505",
    targets: tuple[str, ...] = ("0.04250", "0.04756", "0.05271"),
    is_discovery_tier: bool = False,
    passed_consensus: int = 5,
    derivatives_ok: bool = True,
) -> CryptoOpportunity:
    score = D("89.6")
    chk_ver = ChecklistVerification(
        value_acceptance=True,
        volatility_structure=True,
        momentum_alignment=(passed_consensus >= 5),
        volume_microstructure=True,
        derivatives_positioning=derivatives_ok,
    )
    return CryptoOpportunity(
        evaluated_at=NOW,
        instrument=_inst(symbol, tick="0.00001"),
        direction=Direction.LONG,
        regime=CryptoMarketRegime.VOLATILITY_SQUEEZE,
        setup_label=setup_label,
        score=score,
        score_breakdown=CryptoScreenerScoreBreakdown(
            score, score, score, score, score, score, D("1.0"), score
        ),
        current_price=D(current_price),
        atr14=D("0.0015"),
        suggested_entry=D(suggested_entry),
        breakout_trigger=D(breakout_trigger) if breakout_trigger is not None else None,
        suggested_stop=D(suggested_stop),
        retest_stop=D(suggested_stop),
        breakout_stop=D(suggested_stop),
        suggested_targets=tuple(D(t) for t in targets),
        risk_reward_ratio=D("2.40"),
        risk_reward_target_index=2,
        btc_beta=D("1.10"),
        residual_return_24h=D("0.06"),
        funding_rate=D("0.0001"),
        oi_change_1h=D("0.02"),
        oi_change_4h=D("0.04"),
        oi_change_7d=D("0.08"),
        taker_ratio=D("1.15"),
        taker_ratio_1h=D("1.20"),
        taker_ratio_4h=D("1.15"),
        poc_price=D("0.03430"),
        vah_price=D("0.03730"),
        val_price=D("0.03200"),
        rationale=("Core test fixture",),
        macro_narrative="Neutral",
        checklist=(
            ("Trend Baseline", True, "ok"),
            ("Anti-Chasing Validated", True, "ok"),
            ("Value Acceptance", True, "ok"),
            ("Volatility Compression", True, "ok"),
            ("Smart Money Absorption", True, "ok"),
        ),
        checklist_verification=chk_ver,
        conviction=D("81.0"),
        expected_value_r=D("0.65"),
        grade="A",
        execution_mode="RETEST_ACCUMULATION",
        breakout_readiness_status="BREAKOUT_CONFIRMED",
        is_discovery_tier=is_discovery_tier,
        publication_lane=publication_lane,
        kinetic_reason=kinetic_reason,
    )


def test_fix_v1_blocks_ctrusdt_brick_wall_ceiling_while_preserving_uma() -> None:
    assert D("0.024") == MIN_G2_TRIGGER_TO_T1_ROOM_PCT
    assert D("0.035") == MIN_G2_TRIGGER_TO_T2_ROOM_PCT

    # Live Dec 25 CTRUSDT geometry: trigger=0.017186, t1=0.017547 (+2.10% < 2.40%) -> MUST reject!
    ctr = _opp(
        "CTRUSDT",
        setup_label=SetupLabel.MOMENTUM_EMERGING_LONG,
        kinetic_reason=None,
        current_price="0.016644",
        suggested_entry="0.016383",
        breakout_trigger="0.017186",
        suggested_stop="0.015256",
        targets=("0.017547", "0.019500", "0.021000"),
    )
    ctr_reasons = publication_rejection_reasons(ctr)
    assert "insufficient_trigger_to_t1_room" in ctr_reasons
    assert is_actionable_watchlist_coil(ctr.as_dict()) is False

    # UMAUSDT early Top-10 winner geometry: trigger=1.00, t1=1.0823 (+8.23% >= 2.40%) -> MUST pass!
    uma = _opp(
        "UMAUSDT",
        setup_label=SetupLabel.MOMENTUM_EMERGING_LONG,
        kinetic_reason=None,
        current_price="0.9900",
        suggested_entry="0.9900",
        breakout_trigger="1.0000",
        suggested_stop="0.9200",
        targets=("1.0823", "1.1600", "1.2400"),
    )
    assert "insufficient_trigger_to_t1_room" not in publication_rejection_reasons(uma)
    assert is_actionable_watchlist_coil(uma.as_dict()) is True


def test_fix_v2_reclassifies_impossible_and_overextended_coils_and_frees_scout_slots(
    tmp_path: Path,
) -> None:
    # 1. Impossible G2 geometry (DOGEUSDT-like: trigger=1.00, t1=1.0131 => 1.31% < 2.40%) -> MONITORING_ONLY
    impossible_ep = _staged_episode(
        symbol="DOGEUSDT",
        now=NOW,
        trigger=D("1.0000"),
        stop=D("0.9200"),
        t1=D("1.0131"),
        t2=D("1.0450"),
    )
    wr_imp = impossible_ep.watchlist_readiness(now=NOW)
    assert wr_imp["watch_stage"] == "MONITORING_ONLY"
    assert wr_imp["readiness_blocker"] == "insufficient_trigger_to_target_room"
    assert has_graduatable_trigger_room(D("1.0000"), D("1.0131"), D("1.0450")) is False

    # 2. Over-extended above trigger without graduating (FLOCKUSDT-like: last=1.038 > 1.00*1.025) -> MONITORING_ONLY
    extended_ep = replace(
        _staged_episode(
            symbol="FLOCKUSDT",
            now=NOW,
            trigger=D("1.0000"),
            stop=D("0.9200"),
            t1=D("1.0600"),
            t2=D("1.1200"),
        ),
        last_price=D("1.0380"),
    )
    wr_ext = extended_ep.watchlist_readiness(now=NOW)
    assert wr_ext["watch_stage"] == "MONITORING_ONLY"
    assert wr_ext["readiness_blocker"] == "extended_above_trigger_without_hold"

    # 3. Thin-staging-payoff BUT mathematically graduatable coil (HYPEUSDT-like: wide staging stop 0.88 => 0.35:1,
    #    yet trigger->T1 is +4.8% >= 2.40% and trigger->T2 is +7.5% >= 3.50%) -> MUST stay ARMED_G2_CONFIRMATION!
    graduatable_thin_ep = replace(
        _staged_episode(
            symbol="HYPEUSDT",
            now=NOW,
            trigger=D("1.0000"),
            stop=D("0.8800"),
            t1=D("1.0480"),
            t2=D("1.0750"),
        ),
        last_price=D("0.9950"),
    )
    wr_ok = graduatable_thin_ep.watchlist_readiness(now=NOW)
    assert wr_ok["watch_stage"] == "ARMED_G2_CONFIRMATION"
    assert wr_ok["low_post_trigger_payoff"] is True

    # 4. KineticScoutService skips impossible & >2.5%-extended coils from its priority coil queue!
    ledger = AutoWatchlistService(tmp_path / "scout.sqlite3")
    with ledger._lock, ledger._get_connection() as conn:
        ledger._upsert_episode_locked(conn, replace(impossible_ep, episode_id="ep-imp"))
        ledger._upsert_episode_locked(conn, replace(extended_ep, episode_id="ep-ext"))
        ledger._upsert_episode_locked(conn, replace(graduatable_thin_ep, episode_id="ep-ok"))

    insts = [_inst("BTCUSDT", "0.1"), _inst("DOGEUSDT"), _inst("FLOCKUSDT"), _inst("HYPEUSDT")]
    quotes = [
        Quote(insts[0].id, D("90000"), D("90001"), D("90000.5"), D("500000000"), observed_at=NOW),
        Quote(insts[1].id, D("0.995"), D("0.996"), D("0.9955"), D("5000000"), observed_at=NOW),
        Quote(insts[2].id, D("1.037"), D("1.039"), D("1.0380"), D("5000000"), observed_at=NOW),
        Quote(insts[3].id, D("0.994"), D("0.996"), D("0.9950"), D("5000000"), observed_at=NOW),
    ]
    fetched: list[str] = []

    class _Mkt:
        async def instruments(self) -> list[Instrument]:
            return insts

        async def quotes(self, _insts: Any) -> list[Quote]:
            return quotes

        async def candles(self, inst: Instrument, _iv: str, _lim: int) -> list[Candle]:
            fetched.append(inst.id.symbol)
            return _series_15m(NOW)

    svc = KineticScoutService(
        settings=Settings(
            _env_file=None,
            kinetic_ignition_v33_enabled=True,
            kinetic_scout_15m_enabled=True,
            coil_trigger_15m_futures_hold_enabled=True,
            scout_h1_evidence_capture_enabled=True,
        ),
        market=_Mkt(),  # type: ignore[arg-type]
        derivatives=None,
        macro_provider=None,
        auto_watchlist=ledger,
        scan_lock=asyncio.Lock(),
        clock=lambda: NOW,
    )
    res = asyncio.run(svc.run_scheduled_tick(scheduled_at=NOW))
    assert res["status"] == "ok"
    # Only HYPEUSDT counted as a priority staged coil (DOGEUSDT & FLOCKUSDT skipped)!
    assert set(res["_h1_evidence"]["staged"].keys()) == {"HYPEUSDT"}
    assert "HYPEUSDT" in fetched


def test_fix_v3_rescues_catiusdt_pre_trigger_coil_and_rejects_chased_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Exact CATIUSDT Dec 24 11:06 UTC geometry (99m before Top-10):
    # COIL_SPRING_LONG, 5/5 Core gates, discovery tier 4/5 consensus (derivatives_positioning=True),
    # price 0.04021 is 3.82% above pullback suggested_entry 0.03873 (triggers kinetic_live_entry_extension),
    # yet still BELOW breakout_trigger 0.04050 with +4.94% T1 room and +17.43% T2 room!
    cati = _opp(
        "CATIUSDT",
        setup_label=SetupLabel.COIL_SPRING_LONG,
        publication_lane="ON_RADAR",
        kinetic_reason="dip_coil_igniting(va6=1.88)",
        current_price="0.04021",
        suggested_entry="0.03873",
        breakout_trigger="0.04050",
        suggested_stop="0.03505",
        targets=("0.04250", "0.04756", "0.05271"),
        is_discovery_tier=True,
        passed_consensus=4,
        derivatives_ok=True,
    )
    q_pre = Quote(
        cati.instrument.id, D("0.04020"), D("0.04022"), D("0.04021"), D("1537993"),
        price_change_pct_24h=D("6.5"), observed_at=NOW,
    )
    # Direct ON_RADAR still rejects it (no Direct Radar loosening!)
    direct_rejs = publication_rejection_reasons(cati, quote=q_pre, reference_at=NOW)
    assert "kinetic_live_entry_extension" in direct_rejs
    assert "checklist_consensus_below_5_of_5" in direct_rejs

    # Staged WATCHLIST_COIL passes cleanly (staged_coil_override + no ON_RADAR kinetic entry extension)
    staged_cati = replace(cati, publication_lane="WATCHLIST_COIL")
    assert publication_rejection_reasons(staged_cati, quote=q_pre, reference_at=NOW) == ()

    # End-to-end inside CryptoOpportunityScreener.screen: pre-trigger CATIUSDT is rescued to WATCHLIST_COIL,
    # whereas a +20% chased quote (0.04860 > 0.04050 * 1.005) is STILL rejected completely!
    btc = _inst("BTCUSDT", "0.1")

    def _run_screen(quote_cati: Quote) -> list[CryptoOpportunity]:
        class _DummyMarket:
            async def instruments(self) -> list[Instrument]:
                return [btc, cati.instrument]

            async def quotes(self, _insts: Any) -> list[Quote]:
                return [
                    Quote(btc.id, D("90000"), D("90001"), D("90000.5"), D("500000000"), price_change_pct_24h=D("0.5"), observed_at=NOW),
                    quote_cati,
                ]

            async def candles(self, _inst: Instrument, _iv: str, _lim: int) -> list[Candle]:
                return []

        class _DummyDeriv:
            async def derivatives_snapshot(self, _inst: Instrument) -> DerivativesSnapshot:
                return _deriv(NOW)

        class _DummyMacro:
            async def get_context(self) -> MacroSentimentContext:
                return MacroSentimentContext(observed_at=NOW)

        settings = Settings(
            _env_file=None,
            kinetic_ignition_v33_enabled=True,
            kinetic_scout_15m_enabled=True,
            coil_trigger_15m_futures_hold_enabled=True,
        )
        screener = CryptoOpportunityScreener(
            settings,
            macro_provider=_DummyMacro(),  # type: ignore[arg-type]
            evaluated_at=NOW,
            feature_contract="discovery_v2",
        )

        async def _fake_eval(
            self: Any,
            market: Any,
            inst: Instrument,
            *args: Any,
            candle_cache: dict[str, Any] | None = None,
            **kwargs: Any,
        ) -> list[CryptoOpportunity]:
            if inst.id.symbol == "CATIUSDT":
                if candle_cache is not None:
                    candle_cache.setdefault(inst.id.symbol, ((), (), ()))
                return [cati]
            return []

        monkeypatch.setattr(CryptoOpportunityScreener, "_evaluate_single", _fake_eval)
        return asyncio.run(screener.screen(_DummyMarket(), derivatives_port=_DummyDeriv()))  # type: ignore[arg-type]

    rescued = _run_screen(q_pre)
    assert len(rescued) == 1
    assert rescued[0].instrument.id.symbol == "CATIUSDT"
    assert rescued[0].publication_lane == "WATCHLIST_COIL"
    assert str(rescued[0].kinetic_reason).startswith("kinetic_extension_staged_for_g2(")

    q_chased = Quote(
        cati.instrument.id, D("0.04859"), D("0.04861"), D("0.04860"), D("1537993"),
        price_change_pct_24h=D("22.0"), observed_at=NOW,
    )
    assert _run_screen(q_chased) == []


@pytest.mark.asyncio
async def test_fix_v3_scout_stages_new_mid_hour_5of5_coil_without_extra_calls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    cati = _opp(
        "CATIUSDT",
        setup_label=SetupLabel.COIL_SPRING_LONG,
        publication_lane="WATCHLIST_COIL",
        kinetic_reason="kinetic_extension_staged_for_g2(dip_coil_igniting(va6=1.88))",
        current_price="0.04021",
        suggested_entry="0.03873",
        breakout_trigger="0.04050",
        suggested_stop="0.03505",
        targets=("0.04250", "0.04756", "0.05271"),
        is_discovery_tier=True,
        passed_consensus=4,
        derivatives_ok=True,
    )
    btc = _inst("BTCUSDT", "0.1")

    class _ScoutMkt:
        def __init__(self, *, degraded: bool = False) -> None:
            self.degraded = degraded
            self.candle_calls = 0

        async def instruments(self) -> list[Instrument]:
            return [btc, cati.instrument]

        async def quotes(self, _insts: Any) -> list[Quote]:
            return [
                Quote(btc.id, D("90000"), D("90001"), D("90000.5"), D("500000000"), high_24h=D("91000"), low_24h=D("89000"), price_change_pct_24h=D("0.2"), observed_at=NOW),
                Quote(cati.instrument.id, D("0.04020"), D("0.04022"), D("0.04021"), D("1537993"), high_24h=D("0.04060"), low_24h=D("0.03750"), price_change_pct_24h=D("6.5"), observed_at=NOW),
            ]

        async def candles(self, inst: Instrument, _iv: str, _lim: int) -> list[Candle]:
            self.candle_calls += 1
            if inst.id.symbol == "BTCUSDT":
                return _series_15m(NOW, accel_mult=D("1.0"), gain_pct=D("0.1"))
            return _series_15m(NOW, accel_mult=D("2.2"), gain_pct=D("4.0"))

        async def derivatives_snapshot(self, _inst: Instrument) -> DerivativesSnapshot:
            return _deriv(NOW, degraded_telemetry=self.degraded)

    class _ScreenBoundary:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.scan_counts = {"stage2_derivatives_attempted": 1}

        async def screen(self, _market: Any, *, derivatives_port: Any, **kwargs: Any) -> list[CryptoOpportunity]:
            await derivatives_port.derivatives_snapshot(cati.instrument)
            return [cati]

    monkeypatch.setattr(scout_mod, "CryptoOpportunityScreener", _ScreenBoundary)
    settings = Settings(
        _env_file=None,
        kinetic_ignition_v33_enabled=True,
        kinetic_scout_15m_enabled=True,
        coil_trigger_15m_futures_hold_enabled=True,
        coil_trigger_15m_shelf_stop_enabled=True,
    )

    # 1. Degraded derivatives MUST NOT enroll a brand-new mid-hour coil
    ledger_deg = AutoWatchlistService(tmp_path / "deg.sqlite3")
    mkt_deg = _ScoutMkt(degraded=True)
    svc_deg = KineticScoutService(
        settings=settings, market=mkt_deg, derivatives=mkt_deg, macro_provider=None,  # type: ignore[arg-type]
        auto_watchlist=ledger_deg, scan_lock=asyncio.Lock(), clock=lambda: NOW,
    )
    await svc_deg.run_scheduled_tick(scheduled_at=NOW)
    assert ledger_deg.list_episodes(now=NOW) == []

    # 2. Healthy fresh derivatives enroll CATIUSDT cleanly into Armed G2 Watchlist with zero extra candle calls!
    ledger_ok = AutoWatchlistService(tmp_path / "ok.sqlite3")
    mkt_ok = _ScoutMkt(degraded=False)
    svc_ok = KineticScoutService(
        settings=settings, market=mkt_ok, derivatives=mkt_ok, macro_provider=None,  # type: ignore[arg-type]
        auto_watchlist=ledger_ok, scan_lock=asyncio.Lock(), clock=lambda: NOW,
    )
    res = await svc_ok.run_scheduled_tick(scheduled_at=NOW)
    assert res["status"] == "ok"
    assert res["promoted_count"] == 0
    assert mkt_ok.candle_calls == 2  # Strictly BTC 15m + CATI 15m (zero extra calls!)
    eps = ledger_ok.list_episodes(now=NOW)
    assert len(eps) == 1
    assert eps[0].symbol == "CATIUSDT"
    assert eps[0].status is AutoWatchStatus.WATCHLIST
    assert eps[0].watchlist_readiness(now=NOW)["watch_stage"] == "ARMED_G2_CONFIRMATION"
