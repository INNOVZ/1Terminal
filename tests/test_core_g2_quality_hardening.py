"""Regression & adversarial tests for Core + G2 Architectural Hardening (Fixes V1–V7)."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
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
    graduate_staged_episode_futures,
    has_graduatable_trigger_room,
    resolve_breakout_shelf_stop,
)
from algotrader.domain.crypto_screener_models import (
    ChecklistVerification,
    CryptoMarketRegime,
    CryptoOpportunity,
    CryptoScreenerScoreBreakdown,
    SetupLabel,
)
from algotrader.domain.kinetic_readiness import (
    assess_kinetic_readiness,
    is_actionable_watchlist_coil,
)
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

    # 2a. Moderate breakout above trigger (+2.5% < +3.8% <= +6.0%, XMR/BAT/AIGENSYN class) stays ARMED_G2_CONFIRMATION
    #     and stays in Scout's priority queue for pullback-into-hold-band graduation!
    moderate_ext_ep = replace(
        _staged_episode(
            symbol="XMRUSDT",
            now=NOW,
            trigger=D("1.0000"),
            stop=D("0.9200"),
            t1=D("1.0600"),
            t2=D("1.1200"),
        ),
        last_price=D("1.0380"),
    )
    wr_mod = moderate_ext_ep.watchlist_readiness(now=NOW)
    assert wr_mod["watch_stage"] == "ARMED_G2_CONFIRMATION"
    assert wr_mod["readiness_blocker"] == "awaiting_pullback_into_hold_band"

    # 2b. Runaway extension > +6.0% above trigger without graduating (1.068 > 1.060) -> MONITORING_ONLY
    extended_ep = replace(
        _staged_episode(
            symbol="FLOCKUSDT",
            now=NOW,
            trigger=D("1.0000"),
            stop=D("0.9200"),
            t1=D("1.0600"),
            t2=D("1.1200"),
        ),
        last_price=D("1.0680"),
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

    # 4. KineticScoutService skips impossible & >6.0%-extended coils, while preserving +3.8% XMRUSDT & HYPEUSDT!
    ledger = AutoWatchlistService(tmp_path / "scout.sqlite3")
    with ledger._lock, ledger._get_connection() as conn:
        ledger._upsert_episode_locked(conn, replace(impossible_ep, episode_id="ep-imp"))
        ledger._upsert_episode_locked(conn, replace(moderate_ext_ep, episode_id="ep-mod"))
        ledger._upsert_episode_locked(conn, replace(extended_ep, episode_id="ep-ext"))
        ledger._upsert_episode_locked(conn, replace(graduatable_thin_ep, episode_id="ep-ok"))

    insts = [
        _inst("BTCUSDT", "0.1"),
        _inst("DOGEUSDT"),
        _inst("XMRUSDT"),
        _inst("FLOCKUSDT"),
        _inst("HYPEUSDT"),
    ]
    quotes = [
        Quote(insts[0].id, D("90000"), D("90001"), D("90000.5"), D("500000000"), observed_at=NOW),
        Quote(insts[1].id, D("0.995"), D("0.996"), D("0.9955"), D("5000000"), observed_at=NOW),
        Quote(insts[2].id, D("1.037"), D("1.039"), D("1.0380"), D("5000000"), observed_at=NOW),
        Quote(insts[3].id, D("1.067"), D("1.069"), D("1.0680"), D("5000000"), observed_at=NOW),
        Quote(insts[4].id, D("0.994"), D("0.996"), D("0.9950"), D("5000000"), observed_at=NOW),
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
    # HYPEUSDT + XMRUSDT (+3.8%) stay in priority staged queue; DOGEUSDT (impossible) & FLOCKUSDT (>+6%) skipped!
    assert set(res["_h1_evidence"]["staged"].keys()) == {"HYPEUSDT", "XMRUSDT"}
    assert "HYPEUSDT" in fetched and "XMRUSDT" in fetched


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


def _make_1h_bars(*, recent_vol_mult: Decimal | None = None) -> list[Candle]:
    vol_mult = recent_vol_mult if recent_vol_mult is not None else D("1.65")
    base_t = NOW - timedelta(hours=30)
    bars: list[Candle] = []
    for i in range(30):
        opened = base_t + timedelta(hours=i)
        closed = opened + timedelta(hours=1)
        qvol = D("100000") * (vol_mult if i >= 24 else D("1.0"))
        bars.append(
            Candle(
                opened_at=opened,
                closed_at=closed,
                open=D("0.990"),
                high=D("1.005"),
                low=D("0.985"),
                close=D("0.990"),
                volume=qvol,
                quote_volume=qvol,
                closed=True,
            )
        )
    return bars


def test_v4_premature_ceiling_breakout_below_trigger_stages_to_watchlist_while_recovery_and_broken_ceiling_stay_on_radar() -> None:
    bars = _make_1h_bars(recent_vol_mult=D("1.65"))
    deriv = DerivativesSnapshot(
        funding_rate=D("0.00005"),
        basis_rate=D("0.0001"),
        open_interest=D("5000000"),
        open_interest_change_1h=D("0.010"),
        open_interest_change_4h=D("0.025"),
        open_interest_change_7d=D("0.200"),
        taker_buy_sell_ratio=D("1.12"),
        taker_buy_sell_ratio_4h=D("1.15"),
        bid_depth_notional=D("100000"),
        ask_depth_notional=D("100000"),
        observed_at=NOW,
    )

    # 1. Standard coil CEILING_BREAKOUT below unbroken trigger -> MUST stage to WATCHLIST_COIL for G2
    for label in (
        SetupLabel.COIL_SPRING_LONG,
        SetupLabel.VCP_COMPRESSION_LONG,
        SetupLabel.OI_ACCUMULATION_LONG,
    ):
        opp_below = replace(
            _opp(
                "SCRUSDT",
                setup_label=label,
                current_price="0.9900",
                suggested_entry="1.0000",
                breakout_trigger="1.0000",
                suggested_stop="0.9400",
                targets=("1.0800", "1.1400", "1.2000"),
            ),
            execution_mode="CEILING_BREAKOUT",
            breakout_readiness_status="RETEST_ONLY_WAIT_FOR_DIP",
            taker_ratio_1h=D("1.12"),
            taker_ratio_4h=D("1.15"),
            oi_change_7d=D("0.20"),
        )
        res_below = assess_kinetic_readiness(opp_below, bars, deriv)
        assert res_below.is_radar_ignited is False
        assert res_below.target_lane == "WATCHLIST_COIL"
        assert res_below.reason.startswith("ceiling_breakout_staged_for_g2(")

    # 2. Same coil once current_price >= breakout_trigger -> qualifies for ON_RADAR
    opp_broken = replace(
        _opp(
            "SCRUSDT",
            setup_label=SetupLabel.COIL_SPRING_LONG,
            current_price="1.0020",
            suggested_entry="1.0000",
            breakout_trigger="1.0000",
            suggested_stop="0.9400",
            targets=("1.0800", "1.1400", "1.2000"),
        ),
        execution_mode="CEILING_BREAKOUT",
        breakout_readiness_status="RETEST_ONLY_WAIT_FOR_DIP",
        taker_ratio_1h=D("1.12"),
        taker_ratio_4h=D("1.15"),
        oi_change_7d=D("0.20"),
    )
    res_broken = assess_kinetic_readiness(opp_broken, bars, deriv)
    assert res_broken.is_radar_ignited is True
    assert res_broken.target_lane == "ON_RADAR"

    # 3. RECOVERY_RECLAIM_LONG stays untouched (preserves PHAUSDT +11.50% & early-recovery contract)
    opp_recovery = replace(
        opp_broken,
        setup_label=SetupLabel.RECOVERY_RECLAIM_LONG,
        current_price=D("0.9900"),
        breakout_trigger=D("1.0000"),
    )
    res_recovery = assess_kinetic_readiness(opp_recovery, bars, deriv)
    assert res_recovery.is_radar_ignited is True
    assert res_recovery.target_lane == "ON_RADAR"


def test_v5a_screener_watchlist_ordering_prioritizes_imminent_positive_rs_armed_g2_over_dormant_laggards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    btc = _inst("BTCUSDT", "0.1")
    slow_opp = replace(
        _opp(
            "SLOWUSDT",
            setup_label=SetupLabel.COIL_SPRING_LONG,
            publication_lane="WATCHLIST_COIL",
            kinetic_reason="retest_wait_routed_to_watchlist(va6=0.65)",
            current_price="1.0000",
            suggested_entry="0.9900",
            breakout_trigger="1.0750",
            suggested_stop="0.9400",
            targets=("1.1400", "1.2000", "1.2800"),
        ),
        residual_return_24h=D("-0.030"),
        conviction=D("86.0"),
    )
    fast_opp = replace(
        _opp(
            "FASTUSDT",
            setup_label=SetupLabel.VCP_COMPRESSION_LONG,
            publication_lane="WATCHLIST_COIL",
            kinetic_reason="retest_wait_routed_to_watchlist(va6=1.35)",
            current_price="1.0000",
            suggested_entry="0.9950",
            breakout_trigger="1.0080",
            suggested_stop="0.9500",
            targets=("1.0700", "1.1400", "1.2200"),
        ),
        residual_return_24h=D("0.045"),
        conviction=D("79.0"),
    )

    class _DummyMarket:
        async def instruments(self) -> list[Instrument]:
            return [btc, slow_opp.instrument, fast_opp.instrument]

        async def quotes(self, _insts: Any) -> list[Quote]:
            return [
                Quote(btc.id, D("90000"), D("90001"), D("90000.5"), D("500000000"), price_change_pct_24h=D("0.5"), observed_at=NOW),
                Quote(slow_opp.instrument.id, D("0.999"), D("1.001"), D("1.000"), D("50000000"), price_change_pct_24h=D("-1.2"), observed_at=NOW),
                Quote(fast_opp.instrument.id, D("0.999"), D("1.001"), D("1.000"), D("15000000"), price_change_pct_24h=D("4.0"), observed_at=NOW),
            ]

        async def candles(self, _inst: Instrument, _iv: str, _lim: int) -> list[Candle]:
            return []

    class _DummyDeriv:
        async def derivatives_snapshot(self, _inst: Instrument) -> DerivativesSnapshot:
            return _deriv(NOW)

    class _DummyMacro:
        async def get_context(self) -> MacroSentimentContext:
            return MacroSentimentContext(observed_at=NOW)

    screener = CryptoOpportunityScreener(
        Settings(
            _env_file=None,
            kinetic_ignition_v33_enabled=True,
            kinetic_scout_15m_enabled=True,
            coil_trigger_15m_futures_hold_enabled=True,
        ),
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
        if candle_cache is not None:
            candle_cache.setdefault(inst.id.symbol, ((), (), ()))
        if inst.id.symbol == "SLOWUSDT":
            return [slow_opp]
        if inst.id.symbol == "FASTUSDT":
            return [fast_opp]
        return []

    monkeypatch.setattr(CryptoOpportunityScreener, "_evaluate_single", _fake_eval)
    result = asyncio.run(screener.screen(_DummyMarket(), derivatives_port=_DummyDeriv()))  # type: ignore[arg-type]
    # Imminent positive-RS Armed G2 leader ranks first while quiet supply-exhaustion coil is preserved (never deleted!)
    assert [o.instrument.id.symbol for o in result] == ["FASTUSDT", "SLOWUSDT"]


def test_v5b_auto_watchlist_build_response_orders_imminent_armed_g2_above_slow_laggards_and_monitoring(
    tmp_path: Path,
) -> None:
    ledger = AutoWatchlistService(tmp_path / "order.sqlite3")
    # 1. Older imminent Armed G2 coil (+0.7% to trigger, +1.8% current return)
    near_ep = replace(
        _staged_episode(
            symbol="NEARUSDT",
            now=NOW - timedelta(hours=4),
            trigger=D("1.0250"),
            stop=D("0.9850"),
            t1=D("1.1000"),
            t2=D("1.1800"),
        ),
        episode_id="ep-near",
        signal_price=D("1.0000"),
        last_price=D("1.0180"),
        last_observed_price=D("1.0180"),
        current_return_pct=D("1.80"),
        score=D("82.0"),
    )
    # 2. Newer dormant mega-cap Armed G2 coil (+8.5% to trigger, -1.4% current return)
    avax_ep = replace(
        _staged_episode(
            symbol="AVAXUSDT",
            now=NOW - timedelta(minutes=20),
            trigger=D("1.0700"),
            stop=D("1.0200"),
            t1=D("1.1500"),
            t2=D("1.2400"),
        ),
        episode_id="ep-avax",
        signal_price=D("1.0000"),
        last_price=D("0.9860"),
        last_observed_price=D("0.9860"),
        current_return_pct=D("-1.40"),
        score=D("89.0"),
    )
    # 3. Newest Monitoring-Only non-G2 setup (even if right at trigger)
    mon_ep = replace(
        _staged_episode(
            symbol="MOMUSDT",
            now=NOW - timedelta(minutes=5),
            trigger=D("1.0050"),
            stop=D("0.9600"),
            t1=D("1.0800"),
            t2=D("1.1500"),
        ),
        episode_id="ep-mom",
        setup_label="MOMENTUM_EMERGING_LONG",
        signal_price=D("1.0000"),
        last_price=D("1.0020"),
        last_observed_price=D("1.0020"),
        current_return_pct=D("0.20"),
        score=D("91.0"),
    )
    with ledger._lock, ledger._get_connection() as conn:
        ledger._upsert_episode_locked(conn, near_ep)
        ledger._upsert_episode_locked(conn, avax_ep)
        ledger._upsert_episode_locked(conn, mon_ep)

    resp = ledger.build_response(days=7, live_radar_symbols=(), now=NOW)
    assert [item["symbol"] for item in resp["watchlist"]] == ["NEARUSDT", "AVAXUSDT", "MOMUSDT"]
    assert [item["symbol"] for item in resp["active"]] == ["NEARUSDT", "AVAXUSDT", "MOMUSDT"]


def test_v6_three_part_watchlist_anti_selection_and_ceiling_breakout_fix(tmp_path: Path) -> None:
    # 1. RETEST_ACCUMULATION with >= 6.0% signal->T1 room (MORPHOUSDT class) but < 2.40% trigger->T1 room
    #    MUST align with Scout's trigger geometry (MONITORING_ONLY with explicit retest_plan_only_trigger_near_t1 label),
    #    never claiming ARMED_G2_CONFIRMATION when Scout will skip its frozen trigger.
    morpho_ep = replace(
        _staged_episode(
            symbol="MORPHOUSDT",
            now=NOW,
            trigger=D("1.6102"),
            stop=D("1.4226"),
            t1=D("1.6346"),
            t2=D("1.7200"),
        ),
        execution_mode="RETEST_ACCUMULATION",
        signal_price=D("1.5338"),
        entry_price=D("1.4837"),
        last_price=D("1.5623"),
        last_observed_price=D("1.5623"),
    )
    wr_morpho = morpho_ep.watchlist_readiness(now=NOW)
    assert wr_morpho["watch_stage"] == "MONITORING_ONLY"
    assert wr_morpho["readiness_blocker"] == "retest_plan_only_trigger_near_t1"

    # 2. is_actionable_watchlist_coil blocks stalled/low-velocity CEILING_BREAKOUT (HMSTR, BCH)
    #    while preserving tight-ceiling (TUSDT td=1.2%, va6=0.43) and active-velocity (XMR td=2.3%, va6=1.33).
    hmstr_cb = replace(
        _opp(
            "HMSTRUSDT",
            publication_lane="WATCHLIST_COIL",
            kinetic_reason="ceiling_breakout_staged_for_g2(va6=0.31)",
            current_price="1.0000",
            suggested_entry="1.0420",
            breakout_trigger="1.0420",
            suggested_stop="0.9600",
            targets=("1.1200", "1.1800", "1.2400"),
        ),
        execution_mode="CEILING_BREAKOUT",
    )
    bch_cb = replace(hmstr_cb, instrument=_inst("BCHUSDT"), breakout_trigger=D("1.0230"), kinetic_reason="ceiling_breakout_staged_for_g2(va6=0.41)")
    tusdt_cb = replace(hmstr_cb, instrument=_inst("TUSDT"), breakout_trigger=D("1.0120"), kinetic_reason="ceiling_breakout_staged_for_g2(va6=0.43)")
    xmr_cb = replace(hmstr_cb, instrument=_inst("XMRUSDT"), breakout_trigger=D("1.0230"), kinetic_reason="ceiling_breakout_staged_for_g2(va6=1.33)")

    assert is_actionable_watchlist_coil(hmstr_cb.as_dict()) is False
    assert is_actionable_watchlist_coil(bch_cb.as_dict()) is False
    assert is_actionable_watchlist_coil(tusdt_cb.as_dict()) is True
    assert is_actionable_watchlist_coil(xmr_cb.as_dict()) is True

    # 3. Already-enrolled ungraduated CEILING_BREAKOUT drifted > 3.0% below trigger -> MONITORING_ONLY (stalled_below_ceiling_breakout)
    stalled_jup = replace(
        _staged_episode(
            symbol="JUPUSDT",
            now=NOW,
            trigger=D("1.0440"),
            stop=D("0.9400"),
            t1=D("1.1400"),
            t2=D("1.2200"),
        ),
        episode_id="ep-jup",
        execution_mode="CEILING_BREAKOUT",
        origin_lane="WATCHLIST_COIL",
        signal_price=D("1.0300"),
        entry_price=D("1.0440"),
        last_price=D("0.9980"),
        last_observed_price=D("0.9980"),
        current_return_pct=D("-3.11"),
        soft_gate_summary="ceiling_breakout_staged_for_g2(va6=0.98)",
    )
    wr_jup = stalled_jup.watchlist_readiness(now=NOW)
    assert wr_jup["watch_stage"] == "MONITORING_ONLY"
    assert wr_jup["readiness_blocker"] == "stalled_below_ceiling_breakout"

    # 4. Card ordering ranks green trigger-crossing coil (even with low_post_trigger_payoff=True)
    #    AHEAD of red CEILING_BREAKOUT coil (low_post_trigger_payoff=False) and MONITORING_ONLY!
    ledger = AutoWatchlistService(tmp_path / "v6_order.sqlite3")
    flock_green = replace(
        _staged_episode(
            symbol="FLOCKUSDT",
            now=NOW - timedelta(hours=3),
            trigger=D("1.0000"),
            stop=D("0.8800"),  # wide staging stop -> low_post_trigger_payoff=True
            t1=D("1.0800"),
            t2=D("1.1600"),
        ),
        episode_id="ep-flock",
        signal_price=D("0.9870"),
        last_price=D("1.0215"),
        last_observed_price=D("1.0215"),
        current_return_pct=D("3.50"),
        score=D("84.0"),
    )
    cake_red = replace(
        _staged_episode(
            symbol="CAKEUSDT",
            now=NOW - timedelta(minutes=15),
            trigger=D("1.0247"),
            stop=D("0.9950"),  # tight handle stop -> low_post_trigger_payoff=False
            t1=D("1.1200"),
            t2=D("1.2000"),
        ),
        episode_id="ep-cake",
        execution_mode="CEILING_BREAKOUT",
        origin_lane="WATCHLIST_COIL",
        signal_price=D("1.0160"),
        entry_price=D("1.0247"),
        last_price=D("1.0000"),
        last_observed_price=D("1.0000"),
        current_return_pct=D("-1.57"),
        soft_gate_summary="ceiling_breakout_staged_for_g2(va6=1.19)",
        score=D("92.0"),
    )
    with ledger._lock, ledger._get_connection() as conn:
        ledger._upsert_episode_locked(conn, cake_red)
        ledger._upsert_episode_locked(conn, flock_green)
        ledger._upsert_episode_locked(conn, stalled_jup)

    resp = ledger.build_response(days=7, live_radar_symbols=(), now=NOW)
    assert [item["symbol"] for item in resp["watchlist"]] == ["FLOCKUSDT", "CAKEUSDT", "JUPUSDT"]
    assert resp["watchlist"][0]["watchlist_readiness"]["low_post_trigger_payoff"] is True
    assert resp["watchlist"][1]["watchlist_readiness"]["low_post_trigger_payoff"] is False
    assert resp["watchlist"][2]["watchlist_readiness"]["watch_stage"] == "MONITORING_ONLY"


def test_v7_g2_1_confirmed_trigger_handoff_recovers_id_and_zbt_while_preserving_oi_and_chase_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    btc = _inst("BTCUSDT", "0.1")

    def _screen_with_ctx(
        opp: CryptoOpportunity,
        quote: Quote,
        frozen_trigger: Decimal | None,
    ) -> list[CryptoOpportunity]:
        class _DummyMarket:
            async def instruments(self) -> list[Instrument]:
                return [btc, opp.instrument]

            async def quotes(self, _insts: Any) -> list[Quote]:
                return [
                    Quote(
                        btc.id,
                        D("90000"),
                        D("90001"),
                        D("90000.5"),
                        D("500000000"),
                        price_change_pct_24h=D("0.5"),
                        observed_at=NOW,
                    ),
                    quote,
                ]

            async def candles(self, _inst: Instrument, _iv: str, _lim: int) -> list[Candle]:
                return []

        class _DummyDeriv:
            async def derivatives_snapshot(self, _inst: Instrument) -> DerivativesSnapshot:
                return _deriv(NOW)

        class _DummyMacro:
            async def get_context(self) -> MacroSentimentContext:
                return MacroSentimentContext(observed_at=NOW)

        ctx = (
            {opp.instrument.id.symbol: (_series_15m(NOW), None, frozen_trigger)}
            if frozen_trigger is not None
            else None
        )
        screener = CryptoOpportunityScreener(
            Settings(
                _env_file=None,
                kinetic_ignition_v33_enabled=True,
                kinetic_scout_15m_enabled=True,
                coil_trigger_15m_futures_hold_enabled=True,
                coil_trigger_15m_shelf_stop_enabled=True,
            ),
            macro_provider=_DummyMacro(),  # type: ignore[arg-type]
            evaluated_at=NOW,
            feature_contract="discovery_v2",
            coil_trigger_context=ctx,
        )

        async def _fake_eval(
            self: Any,
            market: Any,
            inst: Instrument,
            *args: Any,
            candle_cache: dict[str, Any] | None = None,
            **kwargs: Any,
        ) -> list[CryptoOpportunity]:
            if inst.id.symbol == opp.instrument.id.symbol:
                if candle_cache is not None:
                    candle_cache.setdefault(inst.id.symbol, ((), (), ()))
                return [opp]
            return []

        monkeypatch.setattr(CryptoOpportunityScreener, "_evaluate_single", _fake_eval)
        return asyncio.run(screener.screen(_DummyMarket(), derivatives_port=_DummyDeriv()))  # type: ignore[arg-type]

    # 1. IDUSDT case: broke into G2 [1.005, 1.025] hold band (ask=0.01882 = +1.24% above frozen trig 0.01859),
    #    failing Direct ON_RADAR kinetic_live_entry_extension against lower pullback suggested_entry 0.01780.
    id_opp = _opp(
        "IDUSDT",
        setup_label=SetupLabel.VCP_COMPRESSION_LONG,
        publication_lane="ON_RADAR",
        current_price="0.01880",
        suggested_entry="0.01780",
        breakout_trigger="0.01859",
        suggested_stop="0.01709",
        targets=("0.01950", "0.02050", "0.02180"),
    )
    q_id = Quote(
        id_opp.instrument.id,
        D("0.01880"),
        D("0.01882"),
        D("0.01881"),
        D("5000000"),
        price_change_pct_24h=D("5.5"),
        observed_at=NOW,
    )
    assert "kinetic_live_entry_extension" in publication_rejection_reasons(
        id_opp, quote=q_id, reference_at=NOW
    )
    # Without confirmed trigger context -> still rejected (zero Direct Radar loosening!)
    assert _screen_with_ctx(id_opp, q_id, frozen_trigger=None) == []
    # With confirmed 15m trigger context -> handed off to G2 as WATCHLIST_COIL!
    rescued_id = _screen_with_ctx(id_opp, q_id, frozen_trigger=D("0.01859"))
    assert len(rescued_id) == 1
    assert rescued_id[0].publication_lane == "WATCHLIST_COIL"
    assert str(rescued_id[0].kinetic_reason).startswith("confirmed_trigger_handoff_for_g2(")

    # 2. ZBTUSDT case: fresh 5/5 passed, but execution_mode=WAIT_FOR_RETEST_ONLY -> handed off strictly under confirmed_trigger_context
    zbt_opp = replace(
        _opp(
            "ZBTUSDT",
            setup_label=SetupLabel.COIL_SPRING_LONG,
            publication_lane="WATCHLIST_COIL",
            current_price="0.05400",
            suggested_entry="0.05250",
            breakout_trigger="0.05359",
            suggested_stop="0.04953",
            targets=("0.05627", "0.05900", "0.06200"),
        ),
        execution_mode="WAIT_FOR_RETEST_ONLY",
    )
    q_zbt = Quote(
        zbt_opp.instrument.id,
        D("0.05398"),
        D("0.05402"),
        D("0.05400"),
        D("5000000"),
        price_change_pct_24h=D("4.0"),
        observed_at=NOW,
    )
    assert _screen_with_ctx(zbt_opp, q_zbt, frozen_trigger=None) == []
    rescued_zbt = _screen_with_ctx(zbt_opp, q_zbt, frozen_trigger=D("0.05359"))
    assert len(rescued_zbt) == 1
    assert rescued_zbt[0].publication_lane == "WATCHLIST_COIL"

    # 3. Safety guards stay strictly enforced even WITH confirmed_trigger_context:
    #    (a) Bleeding 7d OI without fresh inflow (XMRUSDT guard) -> MUST remain blocked!
    xmr_bleed = replace(id_opp, instrument=_inst("XMRUSDT"), oi_change_7d=D("-0.040"), oi_change_1h=D("-0.005"))
    q_xmr = Quote(
        xmr_bleed.instrument.id,
        D("0.01880"),
        D("0.01882"),
        D("0.01881"),
        D("5000000"),
        price_change_pct_24h=D("5.5"),
        observed_at=NOW,
    )
    assert _screen_with_ctx(xmr_bleed, q_xmr, frozen_trigger=D("0.01859")) == []

    #    (b) Chased > +2.5% above frozen trigger -> MUST remain blocked!
    q_chased = Quote(
        id_opp.instrument.id,
        D("0.01918"),
        D("0.01920"),  # +3.28% > 2.5% above 0.01859
        D("0.01919"),
        D("5000000"),
        price_change_pct_24h=D("8.5"),
        observed_at=NOW,
    )
    assert _screen_with_ctx(id_opp, q_chased, frozen_trigger=D("0.01859")) == []


def test_v7_g2_2_ultra_tight_15m_coil_resolves_12bar_shelf_for_aigensyn_while_blocking_floki_and_wide_shelves() -> None:
    # Exact live Dec 25 21:06 UTC AIGENSYNUSDT 15m lows (bar -7 is 0.01180 -> 2.33% honest shelf;
    # bars -6..-1 had min 0.01184 -> 1.9967%, rejected by 1 tick under old 6-bar lookback!).
    lows = [
        D("0.01182"), D("0.01183"), D("0.01184"), D("0.01184"),
        D("0.01184"), D("0.01180"), D("0.01184"), D("0.01185"),
        D("0.01185"), D("0.01190"), D("0.01190"), D("0.01190"),
    ]
    closes = [
        D("0.01185"), D("0.01186"), D("0.01186"), D("0.01185"),
        D("0.01185"), D("0.01186"), D("0.01186"), D("0.01186"),
        D("0.01192"), D("0.01192"), D("0.01193"), D("0.01195"),
    ]
    bars: list[Candle] = []
    for idx, (lo, cl) in enumerate(zip(lows, closes, strict=True)):
        closed_at = NOW - timedelta(minutes=15 * (len(lows) - 1 - idx))
        opened_at = closed_at - timedelta(minutes=15)
        is_cross = idx == len(lows) - 2
        op = D("0.01190") if is_cross else lo
        hi = D("0.01193") if is_cross else (cl + D("0.00002"))
        tbqv = D("1500") if is_cross else D("600")
        qv = D("2400") if is_cross else D("1000")
        bars.append(
            Candle(
                opened_at=opened_at,
                closed_at=closed_at,
                open=op,
                high=hi,
                low=lo,
                close=cl,
                volume=qv,
                quote_volume=qv,
                taker_buy_volume=tbqv,
                taker_buy_quote_volume=tbqv,
                closed=True,
            )
        )

    # 1. AIGENSYNUSDT resolves honest 12-bar shelf stop at 0.01174 (2.33% risk inside [2.0%, 6.5%]) without clamping!
    resolved = resolve_breakout_shelf_stop(
        bars,
        entry=D("0.01202"),
        tick_size=D("0.00001"),
        fallback_stop=D("0.01091"),  # 9.23% > 6.5%
    )
    assert resolved is not None
    stop_px, anchor, shelf_low = resolved
    assert anchor == "15m_breakout_shelf"
    assert shelf_low == D("0.01180")
    assert stop_px == D("0.01174")

    # End-to-end graduation succeeds on AIGENSYNUSDT!
    staged_ai = replace(
        _staged_episode(
            symbol="AIGENSYNUSDT",
            setup_label="RANGE_BOTTOM_ACCUMULATION_LONG",
            now=NOW,
            trigger=D("0.01193"),
            stop=D("0.01091"),
            t1=D("0.01331"),
            t2=D("0.01478"),
            t3=D("0.01692"),
        ),
        tick_size=D("0.00001"),
    )
    cur_ai = _opp(
        "AIGENSYNUSDT",
        setup_label=SetupLabel.MOMENTUM_EMERGING_LONG,
        publication_lane="WATCHLIST_COIL",
        current_price="0.01201",
        suggested_entry="0.01155",
        breakout_trigger="0.01193",
        suggested_stop="0.01088",
        targets=("0.01250", "0.01316", "0.01478"),
    )
    q_ai = Quote(
        cur_ai.instrument.id, D("0.01201"), D("0.01202"), D("0.012015"), D("751100"), observed_at=NOW
    )
    grad_ai = graduate_staged_episode_futures(
        staged_ai,
        cur_ai,
        q_ai,
        bars,
        _deriv(NOW),
        now=NOW,
        use_breakout_shelf_stop=True,
    )
    assert grad_ai is not None
    assert grad_ai.publication_lane == "ON_RADAR"
    assert grad_ai.suggested_stop == D("0.01174")

    # 2. 1000FLOKIUSDT loser (T1 only +2.20% above trigger -> fails G2 net R:R >= 1.0R T1) STILL stays rejected!
    staged_floki = replace(
        staged_ai,
        symbol="1000FLOKIUSDT",
        target_1=D("0.01219"),  # only +1.41% above ask 0.01202 < 2.33% risk
        target_2=D("0.01245"),
    )
    cur_floki = replace(cur_ai, instrument=_inst("1000FLOKIUSDT", "0.00001"))
    q_floki = Quote(
        cur_floki.instrument.id, D("0.01201"), D("0.01202"), D("0.012015"), D("5000000"), observed_at=NOW
    )
    assert (
        graduate_staged_episode_futures(
            staged_floki,
            cur_floki,
            q_floki,
            bars,
            _deriv(NOW),
            now=NOW,
            use_breakout_shelf_stop=True,
        )
        is None
    )

    # 3. Wide immediate shelf (> 6.5% risk) MUST still return None immediately (zero stop clamping!)
    wide_bars = list(bars)
    wide_bars[-2] = replace(wide_bars[-2], low=D("0.01110"))  # ~8.1% risk > 6.5%
    assert (
        resolve_breakout_shelf_stop(
            wide_bars,
            entry=D("0.01202"),
            tick_size=D("0.00001"),
            fallback_stop=D("0.01091"),
        )
        is None
    )

    # 4. Strictly additive V7.1 guarantee: an already-valid frozen fallback_stop (97.50 @ entry 100.00)
    #    MUST be preserved rather than widened to a deeper 12-bar wick (96.00 -> 95.52)!
    tight_lows = [
        D("96.00"), D("96.00"), D("96.00"), D("96.00"),
        D("96.00"), D("96.00"), D("99.00"), D("99.00"),
        D("99.00"), D("99.10"), D("99.20"), D("99.50"),
    ]
    tight_bars = [
        Candle(
            opened_at=NOW - timedelta(minutes=15 * (len(tight_lows) - idx)),
            closed_at=NOW - timedelta(minutes=15 * (len(tight_lows) - 1 - idx)),
            open=D("99.50"),
            high=D("100.50"),
            low=lo,
            close=D("100.00"),
            volume=D("1000"),
            quote_volume=D("100000"),
            taker_buy_volume=D("600"),
            taker_buy_quote_volume=D("60000"),
            closed=True,
        )
        for idx, lo in enumerate(tight_lows)
    ]
    preserved = resolve_breakout_shelf_stop(
        tight_bars,
        entry=D("100.00"),
        tick_size=D("0.01"),
        fallback_stop=D("97.50"),
    )
    assert preserved == (D("97.50"), "frozen_breakout_stop", D("97.50"))
