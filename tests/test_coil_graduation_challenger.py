"""Adversarial unit tests for the default-off 15m breakout-shelf coil graduation challenger."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from algotrader.config import Settings
from algotrader.domain.auto_watchlist import (
    AutoWatchEpisode,
    AutoWatchStatus,
    update_post_t1_continuation,
)
from algotrader.domain.coil_graduation import (
    graduate_coil_futures,
    graduate_staged_episode_futures,
    has_verified_coil_graduation,
    resolve_breakout_shelf_stop,
)
from algotrader.domain.crypto_screener_models import SetupLabel
from algotrader.domain.models import (
    AssetClass,
    Candle,
    DerivativesSnapshot,
    Instrument,
    InstrumentId,
    MarketKind,
    Quote,
    Venue,
)
from algotrader.domain.screener_policy import (
    publication_rejection_reasons,
    screening_policy_version_for,
)
from tests.test_kinetic_readiness import _make_opp

D = Decimal
NOW = datetime(2026, 12, 2, 13, 1, tzinfo=UTC)
DEFAULT_END = datetime(2026, 12, 2, 13, 0, tzinfo=UTC)


def _inst(symbol: str = "SENTUSDT", tick: Decimal | None = None) -> Instrument:
    tick_val = tick if tick is not None else D("0.00001")
    return Instrument(
        id=InstrumentId(venue=Venue.BINANCE_USDM, symbol=symbol),
        asset_class=AssetClass.CRYPTO,
        market_kind=MarketKind.FUTURES,
        base_asset=symbol.removesuffix("USDT"),
        quote_asset="USDT",
        price_tick=tick_val,
        quantity_step=D("1"),
        min_quantity=D("1"),
        min_notional=D("5"),
        trading=True,
    )


def _make_hold_bars(
    *,
    trigger: Decimal | None = None,
    prev_low: Decimal | None = None,
    cross_low: Decimal | None = None,
    cross_close: Decimal | None = None,
    hold_close: Decimal | None = None,
    pre_high: Decimal | None = None,
    pre_low: Decimal | None = None,
    end_at: datetime = DEFAULT_END,
) -> list[Candle]:
    trigger_v = trigger if trigger is not None else D("1.0000")
    prev_low_v = prev_low if prev_low is not None else D("0.9800")
    cross_low_v = cross_low if cross_low is not None else D("0.9850")
    cross_close_v = cross_close if cross_close is not None else D("1.0080")
    hold_close_v = hold_close if hold_close is not None else D("1.0090")
    pre_high_v = pre_high if pre_high is not None else D("0.9990")
    pre_low_v = pre_low if pre_low is not None else D("0.9750")
    bars: list[Candle] = []
    # 12 bars: 9 quiet pre-bars + prev + cross + hold
    for i in range(12):
        closed_at = end_at - timedelta(minutes=15 * (11 - i))
        opened_at = closed_at - timedelta(minutes=15)
        if i < 9:
            bars.append(
                Candle(
                    opened_at,
                    closed_at,
                    D("0.9850"),
                    pre_high_v,
                    pre_low_v,
                    D("0.9900"),
                    D("1000"),
                    D("1000"),
                    taker_buy_volume=D("550"),
                    taker_buy_quote_volume=D("550"),
                )
            )
        elif i == 9:  # prev bar (< trigger)
            bars.append(
                Candle(
                    opened_at,
                    closed_at,
                    D("0.9900"),
                    D("0.9980"),
                    prev_low_v,
                    D("0.9950"),
                    D("1200"),
                    D("1200"),
                    taker_buy_volume=D("650"),
                    taker_buy_quote_volume=D("650"),
                )
            )
        elif i == 10:  # cross bar (>= trigger, strong close pos >= 0.65, uwick <= 0.25, taker >= 1.12)
            bars.append(
                Candle(
                    opened_at,
                    closed_at,
                    D("0.9950"),
                    cross_close_v + D("0.0020"),
                    cross_low_v,
                    cross_close_v,
                    D("2500"),
                    D("2500"),
                    taker_buy_volume=D("1500"),
                    taker_buy_quote_volume=D("1500"),
                )
            )
        else:  # hold bar (holds >= trigger <= 1.025*trigger)
            bars.append(
                Candle(
                    opened_at,
                    closed_at,
                    cross_close_v,
                    hold_close_v + D("0.0020"),
                    trigger_v,
                    hold_close_v,
                    D("1800"),
                    D("1800"),
                    taker_buy_volume=D("1000"),
                    taker_buy_quote_volume=D("1000"),
                )
            )
    return bars


def _deriv(now: datetime = NOW, **overrides) -> DerivativesSnapshot:
    base = dict(
        funding_rate=D("0.00005"),
        basis_rate=D("0"),
        open_interest=D("1000000"),
        open_interest_change_1h=D("0.01"),
        open_interest_change_4h=D("0.02"),
        open_interest_change_7d=D("0.05"),
        taker_buy_sell_ratio=D("1.15"),
        taker_buy_sell_ratio_4h=D("1.12"),
        bid_depth_notional=D("50000"),
        ask_depth_notional=D("50000"),
        observed_at=now - timedelta(seconds=10),
    )
    base.update(overrides)
    return DerivativesSnapshot(**base)


def _staged_episode(
    *,
    symbol: str = "SENTUSDT",
    setup_label: str = "VCP_COMPRESSION_LONG",
    now: datetime = NOW,
    published_at: datetime | None = None,
    trigger: Decimal | None = None,
    stop: Decimal | None = None,
    t1: Decimal | None = None,
    t2: Decimal | None = None,
    t3: Decimal | None = None,
    expires_at: datetime | None = None,
    gates_passed: int = 5,
) -> AutoWatchEpisode:
    pub = published_at or (now - timedelta(hours=2, minutes=30))
    return AutoWatchEpisode(
        episode_id="ep-staged-001",
        symbol=symbol,
        direction="long",
        setup_label=setup_label,
        execution_mode="RETEST_ACCUMULATION",
        published_at=pub,
        expires_at=expires_at or (pub + timedelta(hours=48)),
        status=AutoWatchStatus.WATCHLIST,
        signal_price=D("0.9800"),
        entry_price=D("0.9700"),
        trigger_price=trigger if trigger is not None else D("1.0000"),
        stop_price=stop if stop is not None else D("0.9100"),
        target_1=t1 if t1 is not None else D("1.0480"),
        target_2=t2 if t2 is not None else D("1.0750"),
        target_3=t3 if t3 is not None else D("1.1400"),
        poc_price=D("0.9600"),
        vah_price=D("1.0000"),
        val_price=D("0.9300"),
        score=D("90.0"),
        tick_size=D("0.0001"),
        checklist=tuple(
            {
                "title": t,
                "passed": idx < gates_passed,
                "status": "passed" if idx < gates_passed else "failed",
                "detail": "ok" if idx < gates_passed else "failed",
            }
            for idx, t in enumerate(
                (
                    "Trend Baseline",
                    "Anti-Chasing Validated",
                    "Value Acceptance",
                    "Volatility Compression",
                    "Smart Money Absorption",
                )
            )
        ),
        graduation_count=0,
    )


def test_shelf_stop_never_clamps_through_wide_real_shelf() -> None:
    # Real shelf low at 0.9400 -> buffered stop ~0.9353 -> 7.3% risk > 5.5% max band
    # Must WITHHOLD (None) rather than clamp stop above 0.9400!
    wide_bars = _make_hold_bars(prev_low=D("0.9400"), cross_low=D("0.9450"))
    assert (
        resolve_breakout_shelf_stop(
            wide_bars,
            entry=D("1.0090"),
            tick_size=D("0.0001"),
            fallback_stop=D("0.9100"),
        )
        is None
    )

    # Real shelf low at 0.9800 -> buffered stop 0.9751 -> 3.36% risk inside [1.5%, 5.5%]
    clean_bars = _make_hold_bars(prev_low=D("0.9800"), cross_low=D("0.9850"))
    resolved = resolve_breakout_shelf_stop(
        clean_bars,
        entry=D("1.0090"),
        tick_size=D("0.0001"),
        fallback_stop=D("0.9100"),
    )
    assert resolved is not None
    stop_px, anchor, shelf_low = resolved
    assert anchor == "15m_breakout_shelf"
    assert shelf_low == D("0.9800")
    assert stop_px < shelf_low  # strictly beyond real shelf!


def test_typed_graduation_evidence_blocks_string_prefix_spoofing() -> None:
    # Standard Long with RR=1.75 and spoofed kinetic_reason string MUST still be rejected (< 2.00)
    base_opp = replace(
        _make_opp(wait_dip=False),
        publication_lane="ON_RADAR",
        risk_reward_ratio=D("1.75"),
        kinetic_reason="confirmed_15m_hold_futures",
        coil_graduation_evidence=None,
    )
    assert not has_verified_coil_graduation(base_opp)
    rejs = publication_rejection_reasons(base_opp)
    assert "reward_risk_floor" in rejs

    # Genuinely graduated Long with typed CoilGraduationEvidence (net_rr_t2=1.72, gross_rr_t2=1.84 < 2.00) passes!
    bars = _make_hold_bars(prev_low=D("0.9800"), cross_low=D("0.9850"))
    trigger = D("1.0000")
    opp = replace(
        _make_opp(wait_dip=True),
        breakout_trigger=trigger,
        suggested_stop=D("0.9100"),
        breakout_stop=D("0.9100"),
        suggested_targets=(D("1.0480"), D("1.0720"), D("1.1200")),
        taker_ratio_4h=D("1.12"),
        oi_change_7d=D("0.05"),
    )
    quote = Quote(opp.instrument.id, D("1.0089"), D("1.0091"), D("1.0090"), D("5000000"), observed_at=NOW)
    promoted = graduate_coil_futures(
        opp,
        quote,
        bars,
        frozen_trigger=trigger,
        now=NOW,
        use_breakout_shelf_stop=True,
    )
    assert promoted is not None
    assert has_verified_coil_graduation(promoted)
    assert promoted.risk_reward_ratio < D("2.00")
    assert promoted.coil_graduation_evidence is not None
    assert promoted.coil_graduation_evidence.net_rr_t2 >= D("1.50")
    assert "reward_risk_floor" not in publication_rejection_reasons(promoted, quote=quote, reference_at=NOW)

    # Tampering stop after graduation invalidates typed proof
    tampered = replace(promoted, suggested_stop=D("0.9000"))
    assert not has_verified_coil_graduation(tampered)
    assert "reward_risk_floor" in publication_rejection_reasons(tampered, quote=quote, reference_at=NOW)


def test_recovery_family_eligibility_is_strictly_separated_from_shelf_stop() -> None:
    bars = _make_hold_bars(prev_low=D("0.9800"), cross_low=D("0.9850"))
    trigger = D("1.0000")
    opp = replace(
        _make_opp(wait_dip=True),
        setup_label=SetupLabel.RECOVERY_RECLAIM_LONG,
        breakout_trigger=trigger,
        suggested_stop=D("0.9100"),
        breakout_stop=D("0.9100"),
        suggested_targets=(D("1.0480"), D("1.0800"), D("1.1400")),
    )
    quote = Quote(opp.instrument.id, D("1.0089"), D("1.0091"), D("1.0090"), D("5000000"), observed_at=NOW)

    # With shelf_stop=True ONLY (include_recovery_family=False), RECOVERY_RECLAIM_LONG must NOT graduate
    assert (
        graduate_coil_futures(
            opp,
            quote,
            bars,
            frozen_trigger=trigger,
            now=NOW,
            use_breakout_shelf_stop=True,
            include_recovery_family=False,
        )
        is None
    )
    # With include_recovery_family=True explicitly enabled, it graduates cleanly
    promoted = graduate_coil_futures(
        opp,
        quote,
        bars,
        frozen_trigger=trigger,
        now=NOW,
        use_breakout_shelf_stop=True,
        include_recovery_family=True,
    )
    assert promoted is not None and has_verified_coil_graduation(promoted)


def test_staged_episode_graduation_is_fail_closed_and_preserves_original_bracket() -> None:
    inst = _inst("SENTUSDT", tick=D("0.0001"))
    ep = _staged_episode()
    bars = _make_hold_bars()
    quote = Quote(inst.id, D("1.0089"), D("1.0091"), D("1.0090"), D("5000000"), observed_at=NOW)
    deriv = _deriv(NOW)

    current = replace(
        _make_opp(wait_dip=False), instrument=inst, evaluated_at=NOW, publication_lane="WATCHLIST_COIL"
    )

    # Happy path: fresh qualification succeeds AND original staged episode is completely untouched
    promoted = graduate_staged_episode_futures(ep, current, quote, bars, deriv, now=NOW)
    assert promoted is not None
    assert promoted.publication_lane == "ON_RADAR"
    assert has_verified_coil_graduation(promoted)
    assert promoted.coil_graduation_evidence is not None
    assert promoted.coil_graduation_evidence.staging_episode_id == ep.episode_id
    assert ep.entry_price == D("0.9700") and ep.stop_price == D("0.9100") and ep.target_1 == D("1.0480")

    # Reject expired episode
    expired_ep = _staged_episode(expires_at=NOW - timedelta(seconds=1))
    assert graduate_staged_episode_futures(expired_ep, current, quote, bars, deriv, now=NOW) is None

    # Reject if T1 was already touched on an earlier post-publication 15m bar
    t1_touched_bars = _make_hold_bars(pre_high=D("1.0500"))
    assert graduate_staged_episode_futures(ep, current, quote, t1_touched_bars, deriv, now=NOW) is None

    # Reject if stop was already breached on an earlier post-publication 15m bar
    stop_hit_bars = _make_hold_bars(pre_low=D("0.9050"))
    assert graduate_staged_episode_futures(ep, current, quote, stop_hit_bars, deriv, now=NOW) is None

    # Reject degraded/stale derivatives, acute OI flush, crowded funding, and live Top-10 exhaustion
    assert graduate_staged_episode_futures(ep, current, quote, bars, _deriv(NOW, degraded_telemetry=True), now=NOW) is None
    assert graduate_staged_episode_futures(ep, current, quote, bars, _deriv(NOW, open_interest_change_1h=D("-0.03")), now=NOW) is None
    assert graduate_staged_episode_futures(ep, current, quote, bars, _deriv(NOW, funding_rate=D("0.0003")), now=NOW) is None
    assert graduate_staged_episode_futures(ep, current, quote, bars, deriv, now=NOW, top_gainer_symbols=frozenset({"SENTUSDT"})) is None

    # Reject non-5/5 staged episode
    four_of_five = _staged_episode(gates_passed=4)
    assert graduate_staged_episode_futures(four_of_five, current, quote, bars, deriv, now=NOW) is None

    # Release-blocker regressions:
    # 1. Reject stale 20-minute-old derivatives component even when observed_at is fresh
    stale_comp_deriv = _deriv(
        NOW,
        component_observed_at={
            "premium": NOW - timedelta(seconds=10),
            "open_interest": NOW - timedelta(minutes=20),
        },
    )
    assert graduate_staged_episode_futures(ep, current, quote, bars, stale_comp_deriv, now=NOW) is None

    # 2. Reject unknown (None) 1h OI or funding rate (fail-closed!)
    assert graduate_staged_episode_futures(ep, current, quote, bars, _deriv(NOW, open_interest_change_1h=None), now=NOW) is None
    assert graduate_staged_episode_futures(ep, current, quote, bars, _deriv(NOW, funding_rate=None), now=NOW) is None

    # 3. Reject cross-and-hold that already started before episode.published_at
    staged_too_late = _staged_episode(published_at=NOW - timedelta(minutes=20))
    assert graduate_staged_episode_futures(staged_too_late, current, quote, bars, deriv, now=NOW) is None

    # 4. Reject missing post-staging barrier history (episode 10h old, bars cover only 3h)
    old_ep_missing_bars = _staged_episode(published_at=NOW - timedelta(hours=10))
    assert graduate_staged_episode_futures(old_ep_missing_bars, current, quote, bars, deriv, now=NOW) is None

    # 5. Reject internal gap in post-staging 15m bars
    gapped_bars = [b for idx, b in enumerate(bars) if idx != 5]
    assert graduate_staged_episode_futures(ep, current, quote, gapped_bars, deriv, now=NOW) is None


def test_default_off_challenger_flags_and_policy_versions() -> None:
    s_default = Settings(_env_file=None)
    assert s_default.coil_trigger_15m_futures_hold_enabled is False
    assert s_default.coil_trigger_15m_shelf_stop_enabled is False
    assert s_default.coil_trigger_15m_recovery_graduation_enabled is False

    with pytest.raises(ValueError, match="breakout-shelf stop"):
        Settings(_env_file=None, coil_trigger_15m_shelf_stop_enabled=True)
    with pytest.raises(ValueError, match="recovery-family"):
        Settings(_env_file=None, coil_trigger_15m_recovery_graduation_enabled=True)

    s_hold = Settings(
        _env_file=None,
        kinetic_ignition_v33_enabled=True,
        kinetic_scout_15m_enabled=True,
        coil_trigger_15m_futures_hold_enabled=True,
    )
    assert screening_policy_version_for(s_hold) == "alfa-v3.8.1-futures-hold-coil-1"

    s_shelf = s_hold.model_copy(update={"coil_trigger_15m_shelf_stop_enabled": True})
    assert screening_policy_version_for(s_shelf) == "alfa-v3.8.1-futures-hold-coil-1-shelf-stop"

    s_both = s_shelf.model_copy(update={"coil_trigger_15m_recovery_graduation_enabled": True})
    assert screening_policy_version_for(s_both) == "alfa-v3.8.1-futures-hold-coil-1-shelf-stop-recovery-grad"


def test_post_t1_continuation_is_read_only_and_preserves_early_capture_metrics() -> None:
    resolved_at = NOW - timedelta(hours=2)
    ep = replace(
        _staged_episode(symbol="CTRUSDT", now=NOW),
        status=AutoWatchStatus.TARGET_REACHED,
        resolved_at=resolved_at,
        resolved_price=D("1.0310"),
        resolved_return_pct=D("5.20"),
        peak_mfe_pct=D("5.20"),
        graduation_count=0,
    )
    # Spanning bar (opened BEFORE resolved_at, closed AFTER resolved_at) MUST NOT credit T2/T3!
    spanning_bar = Candle(
        opened_at=resolved_at - timedelta(minutes=30),
        closed_at=resolved_at + timedelta(minutes=30),
        open=D("1.0100"),
        high=D("1.2000"),
        low=D("1.0000"),
        close=D("1.0400"),
        volume=D("5000"),
        quote_volume=D("5500"),
        closed=True,
    )
    after_spanning = update_post_t1_continuation(ep, candles=[spanning_bar], live_price=None, now=NOW)
    assert after_spanning.post_t1_continuation is not None
    assert after_spanning.post_t1_continuation["coverage_status"] == "missing_post_t1_observations"
    assert after_spanning.post_t1_continuation["t2_reached"] is False
    assert after_spanning.post_t1_continuation["t3_reached"] is False

    # Strictly post-T1 bar (`opened_at >= resolved_at`) cleanly credits T2/T3 without mutating early-capture metrics!
    post_bar = Candle(
        opened_at=NOW - timedelta(hours=1),
        closed_at=NOW,
        open=D("1.0310"),
        high=D("1.1500"),
        low=D("1.0300"),
        close=D("1.1450"),
        volume=D("5000"),
        quote_volume=D("5500"),
        closed=True,
    )
    updated = update_post_t1_continuation(ep, candles=[spanning_bar, post_bar], live_price=D("1.1450"), now=NOW)
    # Resolution & early-capture metrics remain strictly immutable!
    assert updated.status is AutoWatchStatus.TARGET_REACHED
    assert updated.resolved_price == D("1.0310")
    assert updated.resolved_return_pct == D("5.20")
    assert updated.peak_mfe_pct == D("5.20")
    assert updated.graduation_count == 0
    assert updated.post_t1_continuation is not None
    assert updated.post_t1_continuation["coverage_status"] == "observed"
    assert updated.post_t1_continuation["t2_reached"] is True
    assert updated.post_t1_continuation["t3_reached"] is True
    assert updated.post_t1_continuation["max_price"] == "1.1500"

    # Active WATCHLIST episode is untouched by post-T1 continuation
    active_ep = _staged_episode(symbol="CTRUSDT", now=NOW)
    assert update_post_t1_continuation(active_ep, candles=[post_bar], live_price=D("1.1450"), now=NOW) == active_ep


def test_kinetic_scout_schedule_includes_06_post_hourly_tick() -> None:
    from algotrader.api.portal import _next_kinetic_scout_tick_epoch

    # After :45:08, next scout tick must be :06:00 of the next hour so :45->:00 breakouts are not missed.
    t_after_45 = datetime(2026, 11, 24, 22, 47, 0, tzinfo=UTC)
    nxt = datetime.fromtimestamp(_next_kinetic_scout_tick_epoch(t_after_45.timestamp()), tz=UTC)
    assert (nxt.hour, nxt.minute, nxt.second) == (23, 6, 0)

    # During :00..:05 hourly sweep window, next tick is :06:00 of the same hour.
    t_hourly = datetime(2026, 11, 24, 23, 1, 30, tzinfo=UTC)
    nxt2 = datetime.fromtimestamp(_next_kinetic_scout_tick_epoch(t_hourly.timestamp()), tz=UTC)
    assert (nxt2.hour, nxt2.minute, nxt2.second) == (23, 6, 0)

    # Normal intra-hour cadence wakes 8s after each 15m candle close (:15:08 -> :30:08 -> :45:08).
    t_06 = datetime(2026, 11, 24, 23, 6, 5, tzinfo=UTC)
    nxt3 = datetime.fromtimestamp(_next_kinetic_scout_tick_epoch(t_06.timestamp()), tz=UTC)
    assert (nxt3.hour, nxt3.minute, nxt3.second) == (23, 15, 8)

    t_15 = datetime(2026, 11, 24, 23, 15, 10, tzinfo=UTC)
    nxt4 = datetime.fromtimestamp(_next_kinetic_scout_tick_epoch(t_15.timestamp()), tz=UTC)
    assert (nxt4.hour, nxt4.minute, nxt4.second) == (23, 30, 8)

    t_30 = datetime(2026, 11, 24, 23, 30, 10, tzinfo=UTC)
    nxt5 = datetime.fromtimestamp(_next_kinetic_scout_tick_epoch(t_30.timestamp()), tz=UTC)
    assert (nxt5.hour, nxt5.minute, nxt5.second) == (23, 45, 8)
