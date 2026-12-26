"""Bounded Shadow 3-Track Post-Gainer -> PBU Watch Service (isolated from live radar/longs)."""

from __future__ import annotations

import asyncio
import threading
from collections import Counter
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

from algotrader.application.pbu_short_handoff import MAX_SIGNAL_AGE, PbuHandoffSignal, utc
from algotrader.config import Settings
from algotrader.domain.models import Candle, Instrument, Quote
from algotrader.domain.pbu_outcome_minutes import (
    HOUR,
    MINUTE,
    MINUTE_OUTCOME_VERSION,
    PbuOutcomeMinutes,
    closed_minute_window,
    hour_floor,
    minute_floor,
)
from algotrader.domain.pbu_rebound import capture_rebound_evidence
from algotrader.domain.ports import DerivativesDataPort, MarketDataPort
from algotrader.domain.post_blowoff_unwind_watch import (
    PBU_BREADTH_CHALLENGER_CAPS_PCT,
    PBU_BTC_1H_EMA20_FORMULA_SPEC,
    PBU_CLOSED_4H_EMA50_FORMULA_SPEC,
    PBU_EMA20_DIST_CAP_SHADOW_PCT,
    PBU_EMA20_DIST_FORMULA_SPEC,
    PBU_GRADUATION_MIN_PRIOR_PUMP_PCT,
    PBU_MTF_RSI_FORMULA_SPEC,
    PBU_PRIOR_PUMP_WINDOW_SPEC,
    PbuEnrollmentDerivatives,
    PbuEvaluation,
    PbuFunnelStage,
    PbuWatchEpisode,
    PbuWatchPolicy,
    PbuWatchState,
    advance_pbu_25r_runner,
    advance_pbu_episode,
    build_pbu_episode_checklist,
    build_pbu_stage_checklist,
    compute_market_breadth_24h_pct,
    compute_pbu_btc_closed_1h_ema20_state,
    compute_pbu_closed_4h_ema50_state,
    compute_pbu_mtf_rsi_gate_state,
    create_pbu_episode,
    evaluate_pbu_candidate,
    evaluate_pbu_radar_graduation,
    has_complete_pbu_25r_outcome,
    has_verified_pbu_prior_pump,
    is_actionable_pbu_watchlist_stage,
    is_pbu_priority_evaluation,
    is_pbu_unified_blowoff,
    passes_pbu_breadth_cap,
    passes_pbu_ema20_distance_cap,
    plan_pbu_stage0_instruments,
    summarize_pbu_episodes,
)
from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore
from algotrader.infrastructure.top_gainer_short_watch import TopGainerShortWatchStore

MAX_MINUTE_WINDOWS_PER_CYCLE = 8
MAX_PENDING_25R_EXTRA_FETCHES = 4
MAX_ENROLLMENT_DERIVATIVES_PER_CYCLE = 4
ENROLLMENT_DERIVATIVES_TIMEOUT_SECONDS = 3.0
ENROLLMENT_DERIVATIVES_SHARED_TIMEOUT_SECONDS = 3.5
MAX_ENROLLMENT_4H_EMA50_PER_CYCLE = 4
ENROLLMENT_4H_EMA50_TIMEOUT_SECONDS = 3.0
ENROLLMENT_4H_EMA50_SHARED_TIMEOUT_SECONDS = 3.5
MAX_ENROLLMENT_MTF_RSI_PER_CYCLE = 4
ENROLLMENT_MTF_RSI_TIMEOUT_SECONDS = 3.0
ENROLLMENT_MTF_RSI_SHARED_TIMEOUT_SECONDS = 3.5
MINUTE_REPAIR_GRACE = timedelta(hours=3)


class PostBlowoffUnwindWatchService:
    """Runs bounded shadow-only 3-track Post-Gainer -> Confirmed Short cycles."""

    def __init__(
        self,
        store: PostBlowoffUnwindWatchStore,
        settings: Settings,
        *,
        policy: PbuWatchPolicy | None = None,
        top_gainer_store: TopGainerShortWatchStore | None = None,
        concurrency: int = 8,
    ) -> None:
        self.store = store
        self.settings = settings
        v5_htf = bool(getattr(settings, "pbu_v5_high_conviction_htf_enabled", True))
        self.policy = policy or PbuWatchPolicy(
            enforce_prior_blowoff_pump_enrollment=bool(
                getattr(settings, "pbu_enforce_prior_pump_enrollment", True)
            ),
            enforce_rebound_veto_enrollment=bool(
                getattr(settings, "pbu_enforce_rebound_veto_enrollment", True)
            ),
            enforce_dead_cat_and_stale_peak_enrollment=v5_htf,
            require_btc_below_1h_ema20_htf=v5_htf,
            htf_max_volume_decay=Decimal("0.60") if v5_htf else None,
            htf_min_drawdown_pct=Decimal("-35.0") if v5_htf else None,
            require_mtf_macro_or_daily_ob_gate=v5_htf,
        )
        self.top_gainer_store = top_gainer_store
        self._concurrency = max(1, int(concurrency))

    def _active_top_gainer_handoff_symbols(self) -> tuple[str, ...]:
        if self.top_gainer_store is None:
            return ()
        try:
            ordered = sorted(
                self.top_gainer_store.active_episodes(),
                key=lambda ep: (-ep.peak_24h_pct, -ep.anchor_24h_pct, ep.symbol),
            )
            return tuple(ep.symbol for ep in ordered)
        except Exception:
            return ()

    async def _load_outcome_minutes(
        self,
        market: MarketDataPort,
        now: datetime,
        active: Sequence[PbuWatchEpisode],
        instruments: dict[str, Instrument],
        hourly: dict[str, list[Candle]],
        pending_25r: Sequence[PbuWatchEpisode] = (),
    ) -> tuple[dict[str, PbuOutcomeMinutes], dict[str, int]]:
        windows: list[tuple[PbuWatchEpisode, str, datetime, datetime]] = []
        ordered_candidates = (
            *sorted(active, key=lambda item: (item.expires_at, item.symbol, item.episode_id)),
            *sorted(pending_25r, key=lambda item: (item.expires_at, item.symbol, item.episode_id)),
        )
        seen_episode_ids: set[str] = set()
        for ep in ordered_candidates:
            if ep.episode_id in seen_episode_ids:
                continue
            seen_episode_ids.add(ep.episode_id)
            if ep.symbol not in instruments or now >= ep.expires_at + MINUTE_REPAIR_GRACE:
                continue
            entry_hour = hour_floor(ep.enrolled_at)
            if (
                not ep.entry_minute_bars and ep.enrolled_at > entry_hour and now >= entry_hour + HOUR
                and not any(
                    bar.closed and bar.opened_at == entry_hour and bar.closed_at <= now
                    and bar.high.is_finite() and bar.low.is_finite()
                    and ep.target_price < bar.low <= bar.high < ep.stop_price
                    for bar in hourly.get(ep.symbol, ())
                )
            ):
                windows.append((ep, "entry", minute_floor(ep.enrolled_at), entry_hour + HOUR))
            expiry_hour = hour_floor(ep.expires_at)
            if now >= ep.expires_at > expiry_hour:
                end = minute_floor(ep.expires_at)
                if end < ep.expires_at:
                    end += MINUTE
                if end <= now:
                    windows.append((ep, "expiry", expiry_hour, end))

        read = getattr(market, "minute_candles_between", None)
        if not callable(read):
            return {}, {
                "minute_windows_requested": 0,
                "minute_windows_deferred": len(windows),
                "minute_windows_failed": 0,
            }
        scheduled = windows[:MAX_MINUTE_WINDOWS_PER_CYCLE]

        async def fetch(
            window: tuple[PbuWatchEpisode, str, datetime, datetime],
        ) -> tuple[str, str, Sequence[Candle]]:
            ep, kind, start, end = window
            try:
                bars = await asyncio.wait_for(read(instruments[ep.symbol], start, end), timeout=3)
                return ep.episode_id, kind, closed_minute_window(bars, start, end, now)
            except Exception:
                return ep.episode_id, kind, ()

        completed = await asyncio.gather(*(fetch(window) for window in scheduled))
        result: dict[str, PbuOutcomeMinutes] = {}
        for episode_id, kind, bars in completed:
            minutes = result.get(episode_id, PbuOutcomeMinutes())
            result[episode_id] = replace(minutes, **{kind: bars})
        return result, {
            "minute_windows_requested": len(scheduled),
            "minute_windows_deferred": max(0, len(windows) - len(scheduled)),
            "minute_windows_failed": sum(not bars for _, _, bars in completed),
        }

    async def _capture_enrollment_derivatives(
        self,
        derivatives_port: DerivativesDataPort,
        instrument: Instrument,
        now: datetime,
    ) -> PbuEnrollmentDerivatives:
        try:
            snap = await asyncio.wait_for(
                derivatives_port.derivatives_snapshot(instrument),
                timeout=ENROLLMENT_DERIVATIVES_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            return PbuEnrollmentDerivatives(
                captured_at=now,
                missing_reason=f"fetch_error:{type(exc).__name__}",
            )
        missing_parts: list[str] = []
        if snap.degraded_telemetry:
            missing_parts.append("degraded_telemetry")
        if snap.funding_rate is None:
            missing_parts.append("funding_rate_missing")
        if snap.open_interest_change_4h is None:
            missing_parts.append("oi_change_4h_missing")
        if snap.taker_buy_sell_ratio is None:
            missing_parts.append("taker_ratio_1h_missing")
        return PbuEnrollmentDerivatives(
            captured_at=now,
            snapshot_observed_at=snap.observed_at,
            funding_rate=snap.funding_rate,
            basis_rate=snap.basis_rate,
            open_interest_change_1h=snap.open_interest_change_1h,
            open_interest_change_4h=snap.open_interest_change_4h,
            open_interest_change_24h=snap.open_interest_change_24h,
            taker_buy_sell_ratio_1h=snap.taker_buy_sell_ratio,
            taker_buy_sell_ratio_4h=snap.taker_buy_sell_ratio_4h,
            component_observed_at=(
                dict(snap.component_observed_at)
                if snap.component_observed_at is not None
                else None
            ),
            degraded_telemetry=bool(snap.degraded_telemetry),
            missing_reason=",".join(missing_parts) if missing_parts else None,
        )

    async def _capture_enrollment_4h_ema50(
        self,
        market: MarketDataPort,
        instrument: Instrument,
        entry_price: Decimal,
        now: datetime,
    ) -> tuple[Decimal | None, bool | None, str | None]:
        try:
            bars_4h = list(
                await asyncio.wait_for(
                    market.candles(instrument, "4h", 99),
                    timeout=ENROLLMENT_4H_EMA50_TIMEOUT_SECONDS,
                )
            )
        except Exception as exc:
            return None, None, f"fetch_error:{type(exc).__name__}"
        return compute_pbu_closed_4h_ema50_state(
            entry_price=entry_price,
            candles_4h=bars_4h,
            now=now,
        )

    async def _capture_enrollment_mtf_rsi(
        self,
        market: MarketDataPort,
        instrument: Instrument,
        now: datetime,
    ) -> tuple[Decimal | None, Decimal | None, Decimal | None, bool | None, str | None]:
        async def _fetch_both() -> tuple[list[Candle], list[Candle]]:
            bars_1d_raw, bars_1w_raw = await asyncio.gather(
                market.candles(instrument, "1d", 40),
                market.candles(instrument, "1w", 25),
            )
            return list(bars_1d_raw), list(bars_1w_raw)

        try:
            bars_1d, bars_1w = await asyncio.wait_for(
                _fetch_both(),
                timeout=ENROLLMENT_MTF_RSI_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            return None, None, None, None, f"fetch_error:{type(exc).__name__}"
        return compute_pbu_mtf_rsi_gate_state(
            candles_1d=bars_1d,
            candles_1w=bars_1w,
            now=now,
            weekly_rsi_max=self.policy.mtf_weekly_rsi_max,
            daily_7d_peak_rsi_min=self.policy.mtf_daily_7d_peak_rsi_min,
        )

    async def run_cycle(
        self,
        market: MarketDataPort,
        *,
        evaluated_at: datetime | None = None,
        derivatives_port: DerivativesDataPort | None = None,
        capture_4h_ema50: bool | None = None,
        capture_mtf_rsi: bool | None = None,
    ) -> dict[str, Any]:
        timestamp = evaluated_at or datetime.now(UTC)
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError("evaluated_at must be timezone-aware")
        now = timestamp.astimezone(UTC)
        cancel_event = threading.Event()
        effective_capture_4h = (
            derivatives_port is not None if capture_4h_ema50 is None else bool(capture_4h_ema50)
        )
        effective_capture_mtf = (
            derivatives_port is not None if capture_mtf_rsi is None else bool(capture_mtf_rsi)
        )
        try:
            return await self._run_cycle(
                market,
                now=now,
                replay=evaluated_at is not None,
                cancel_event=cancel_event,
                derivatives_port=derivatives_port,
                capture_4h_ema50=effective_capture_4h,
                capture_mtf_rsi=effective_capture_mtf,
            )
        except asyncio.CancelledError:
            cancel_event.set()
            raise
        except Exception as exc:
            with suppress(Exception):
                await asyncio.to_thread(
                    self.store.save_cycle,
                    {
                        "cycle_id": str(uuid4()),
                        "evaluated_at": now.isoformat(),
                        "status": "failed",
                        "error_type": type(exc).__name__,
                        "policy_version": self.policy.version,
                        "shadow_only": True,
                    },
                    (),
                    cancel_event=cancel_event,
                )
            raise

    async def _run_cycle(
        self,
        market: MarketDataPort,
        *,
        now: datetime,
        replay: bool,
        cancel_event: threading.Event,
        derivatives_port: DerivativesDataPort | None = None,
        capture_4h_ema50: bool = False,
        capture_mtf_rsi: bool = False,
    ) -> dict[str, Any]:
        instruments = list(await market.instruments())
        quotes_list = list(await market.quotes(instruments))
        quotes_by_symbol: dict[str, Quote] = {
            q.instrument_id.symbol: q
            for q in quotes_list
            if q.observed_at.tzinfo is not None
            and q.is_valid_book
            and q.is_fresh_at(
                now,
                max_age_seconds=self.policy.quote_max_age_seconds,
                max_future_seconds=self.policy.quote_max_future_seconds,
            )
        }
        inst_by_symbol: dict[str, Instrument] = {inst.id.symbol: inst for inst in instruments}
        market_breadth_24h_pct = compute_market_breadth_24h_pct(quotes_by_symbol)

        def _load_store_state() -> tuple[
            list[PbuWatchEpisode],
            list[PbuWatchEpisode],
            dict[str, tuple[datetime, PbuWatchState | None, Decimal | None]],
            tuple[str, ...],
            dict[str, dict[str, Any]],
            dict[str, dict[str, Any]],
            dict[str, dict[str, Any]],
        ]:
            cooldown_loader = getattr(self.store, "latest_cooldown_state_by_symbol", None)
            cooldown_state: dict[str, tuple[datetime, PbuWatchState | None, Decimal | None]]
            if callable(cooldown_loader):
                cooldown_state = {
                    sym: (enrolled_at, state, peak_price)
                    for sym, (enrolled_at, state, peak_price) in cooldown_loader().items()
                }
            else:
                cooldown_state = {
                    sym: (enrolled_at, None, None)
                    for sym, enrolled_at in self.store.latest_enrolled_by_symbol().items()
                }
            return (
                self.store.active_episodes(),
                self.store.pending_25r_runner_episodes(),
                cooldown_state,
                self._active_top_gainer_handoff_symbols(),
                self.store.recent_staging_records(now=now, max_age_hours=24),
                self.store.recent_staging_records(now=now, max_age_hours=6),
                self.store.recent_staging_records(now=now, max_age_hours=36),
            )

        (
            active,
            pending_25r_runners,
            latest_cooldown,
            handoff_symbols,
            prior_staging,
            recent_6h_staging,
            recent_36h_staging,
        ) = await asyncio.to_thread(_load_store_state)
        active_by_symbol = {ep.symbol: ep for ep in active}
        # Cap persisted staging pins to the 5 most recently staged symbols (<= 6h old) so stale
        # Watchlist rows never starve fresh top losers out of the 40-symbol Stage-0 budget.
        staged_exhaustion_symbols = tuple(
            sym
            for sym, rec in recent_6h_staging.items()
            if rec.get("stage") == PbuFunnelStage.EXHAUSTION_STAGING.value
            and sym not in active_by_symbol
        )[:5]
        # v5.0: Pin recent verified EARLY_WATCH blow-offs for up to 36h so cooling gainers
        # never vanish in the +10% -> -8% 24h-change blind zone before printing their retest.
        early_watch_pinned_symbols = tuple(
            sym
            for sym, rec in recent_36h_staging.items()
            if rec.get("stage") == PbuFunnelStage.EARLY_WATCH.value
            and sym not in active_by_symbol
            and sym not in staged_exhaustion_symbols
        )[:15]
        combined_handoffs = tuple(
            dict.fromkeys((*handoff_symbols, *staged_exhaustion_symbols, *early_watch_pinned_symbols))
        )

        active_refreshes = {
            sym: inst_by_symbol[sym] for sym in active_by_symbol if sym in inst_by_symbol
        }
        # Charge EVERY active refresh (including active episodes that fail fresh-admission
        # spread/liquidity checks) inside the planner so protected fresh gainers are never trimmed.
        stage0_plan = plan_pbu_stage0_instruments(
            instruments,
            quotes_by_symbol,
            self.policy,
            now=now,
            pinned_symbols=tuple(active_refreshes),
            handoff_symbols=combined_handoffs,
            active_refresh_symbols=tuple(active_refreshes),
        )
        fresh_budget = stage0_plan.fresh_budget
        fresh_selection = [
            inst for inst in stage0_plan.instruments if inst.id.symbol not in active_refreshes
        ][:fresh_budget]
        to_fetch = {**active_refreshes, **{inst.id.symbol: inst for inst in fresh_selection}}
        selected = tuple(inst for inst in stage0_plan.instruments if inst.id.symbol in to_fetch)
        # Fetch bounded 1H klines for resolved TARGET_REACHED episodes whose independent 2.5R runner
        # is still pending (strictly outside Stage-0 selection so fresh gainer slots are never displaced).
        extra_25r_fetches = 0
        for runner_ep in pending_25r_runners:
            if (
                runner_ep.symbol in inst_by_symbol
                and runner_ep.symbol not in to_fetch
                and extra_25r_fetches < MAX_PENDING_25R_EXTRA_FETCHES
            ):
                to_fetch[runner_ep.symbol] = inst_by_symbol[runner_ep.symbol]
                extra_25r_fetches += 1
        if "BTCUSDT" in inst_by_symbol and to_fetch:
            to_fetch["BTCUSDT"] = inst_by_symbol["BTCUSDT"]

        sem = asyncio.Semaphore(self._concurrency)
        candles_by_symbol: dict[str, list[Candle]] = {}
        fetch_failures: list[str] = []

        async def _fetch_one(sym: str, inst: Instrument) -> None:
            async with sem:
                try:
                    # 99 1H bars (98 closed, official Binance USD-M weight=1 for [1, 100)) enables
                    # EMA80 (4H EMA20 proxy) plus full 72h pre-peak lookback at half the weight of 100.
                    bars = list(await market.candles(inst, "1h", 99))
                    candles_by_symbol[sym] = bars
                except Exception:
                    fetch_failures.append(sym)

        await asyncio.gather(*(_fetch_one(sym, inst) for sym, inst in to_fetch.items()))
        minute_enabled = self.settings.pbu_minute_outcomes_enabled
        rebound_capture = minute_enabled and self.settings.pbu_rebound_research_enabled
        minute_inputs, minute_counts = (
            await self._load_outcome_minutes(
                market,
                now,
                active,
                inst_by_symbol,
                candles_by_symbol,
                pending_25r=pending_25r_runners,
            )
            if minute_enabled else ({}, {})
        )
        evidence_observed_at = now if replay else max(now, datetime.now(UTC))

        btc_ret_6h_pct = None
        btc_raw = candles_by_symbol.get("BTCUSDT")
        if btc_raw:
            btc_closed = sorted(
                (
                    c
                    for c in btc_raw
                    if c.closed
                    and c.opened_at.tzinfo is not None
                    and c.closed_at.tzinfo is not None
                    and c.closed_at.astimezone(UTC) <= now
                    and c.close.is_finite()
                    and c.close > 0
                    and abs((c.closed_at - c.opened_at).total_seconds() - 3600) <= 2
                ),
                key=lambda c: c.closed_at,
            )
            if len(btc_closed) >= 7:
                last7 = btc_closed[-7:]
                span_s = (
                    last7[-1].opened_at.astimezone(UTC) - last7[0].opened_at.astimezone(UTC)
                ).total_seconds()
                recency_ok = (
                    timedelta(0)
                    <= now - last7[-1].closed_at.astimezone(UTC)
                    <= timedelta(seconds=3900)
                )
                contiguous_6h = abs(span_s - 21600) <= 2 and all(
                    abs((b.opened_at - a.opened_at).total_seconds() - 3600) <= 2
                    for a, b in zip(last7, last7[1:], strict=False)
                )
                if recency_ok and contiguous_6h:
                    btc_ret_6h_pct = (last7[-1].close / last7[0].close - 1) * 100
        btc_ema20_1h, btc_below_1h_ema20, btc_1h_ema20_missing_reason = (
            compute_pbu_btc_closed_1h_ema20_state(btc_raw or (), now=now)
        )
        btc_1h_ema20_known = btc_below_1h_ema20 is not None

        updated_episodes: list[PbuWatchEpisode] = []
        active_after: list[PbuWatchEpisode] = []
        resolved_this_cycle = 0
        deferred_minute_expiries = 0

        # 1. Advance all active episodes first (never mutating frozen brackets).
        for ep in active:
            advanced = advance_pbu_episode(
                ep,
                now=now,
                quote=quotes_by_symbol.get(ep.symbol),
                closed_1h_bars=candles_by_symbol.get(ep.symbol, ()),
                policy=self.policy,
                evidence_observed_at=evidence_observed_at,
                outcome_minutes=minute_inputs.get(ep.episode_id, PbuOutcomeMinutes()) if minute_enabled else None,
            )
            if (
                minute_enabled and advanced.state is PbuWatchState.INVALIDATED
                and now < ep.expires_at + MINUTE_REPAIR_GRACE
                and advanced.coverage_gap_reason in (
                    "missing_expiry_minute_evidence", "missing_entry_spanning_1h_bar", "entry_hour_barrier_ambiguous",
                )
            ):
                # Retain any verified entry repair while the bounded expiry request retries.
                advanced = replace(ep, entry_minute_bars=advanced.entry_minute_bars, minute_expiry_pending=True)
                deferred_minute_expiries += 1
            if minute_enabled and ep.rebound_evidence is not None and advanced.state is not PbuWatchState.WATCHING:
                advanced = replace(advanced, outcome_measurement_version=MINUTE_OUTCOME_VERSION)
            if (
                advanced.state is PbuWatchState.TARGET_REACHED
                and advanced.partial_t1_075r_t2_25r_state == "pending"
                and advanced.partial_t1_075r_t2_25r_be_simulated_r is None
            ):
                advanced = advance_pbu_25r_runner(
                    advanced,
                    now=now,
                    quote=quotes_by_symbol.get(ep.symbol),
                    closed_1h_bars=candles_by_symbol.get(ep.symbol, ()),
                    policy=self.policy,
                    outcome_minutes=minute_inputs.get(ep.episode_id, PbuOutcomeMinutes()) if minute_enabled else None,
                )
                if (
                    minute_enabled
                    and advanced.partial_t1_075r_t2_25r_state == "incomplete"
                    and now < advanced.expires_at + MINUTE_REPAIR_GRACE
                ):
                    advanced = replace(advanced, partial_t1_075r_t2_25r_state="pending")
            updated_episodes.append(advanced)
            if advanced.state is PbuWatchState.WATCHING:
                active_after.append(advanced)
            else:
                resolved_this_cycle += 1

        # 1b. Continue independent 2.5R runner paths for already-resolved TARGET_REACHED episodes.
        pending_25r_checked = 0
        pending_25r_completed = 0
        for runner_ep in pending_25r_runners:
            # Never mark a deferred or transiently unfetched runner "incomplete" while still inside grace.
            if runner_ep.symbol not in candles_by_symbol and now < runner_ep.expires_at + MINUTE_REPAIR_GRACE:
                continue
            pending_25r_checked += 1
            progressed = advance_pbu_25r_runner(
                runner_ep,
                now=now,
                quote=quotes_by_symbol.get(runner_ep.symbol),
                closed_1h_bars=candles_by_symbol.get(runner_ep.symbol, ()),
                policy=self.policy,
                outcome_minutes=(
                    minute_inputs.get(runner_ep.episode_id, PbuOutcomeMinutes())
                    if minute_enabled
                    else None
                ),
            )
            if (
                minute_enabled
                and progressed.partial_t1_075r_t2_25r_state == "incomplete"
                and now < runner_ep.expires_at + MINUTE_REPAIR_GRACE
            ):
                progressed = replace(
                    runner_ep,
                    entry_minute_bars=progressed.entry_minute_bars,
                    partial_t1_075r_t2_25r_armed=progressed.partial_t1_075r_t2_25r_armed,
                    partial_t1_075r_t2_25r_state="pending",
                )
            if progressed != runner_ep:
                updated_episodes.append(progressed)
                if has_complete_pbu_25r_outcome(progressed):
                    pending_25r_completed += 1

        active_symbols_after = {ep.symbol for ep in active_after}
        active_bases_after = {ep.base_asset for ep in active_after}
        cooldown_delta = timedelta(hours=self.policy.cooldown_hours)

        rejection_counts: Counter[str] = Counter()
        enrolled_by_track: Counter[str] = Counter()
        enrolled_by_tier: Counter[str] = Counter()
        enrolled_by_priority: Counter[str] = Counter()
        enrolled_symbols: list[str] = []
        early_watch_candidates: list[dict[str, Any]] = []
        staging_candidates: list[dict[str, Any]] = []
        capacity_blocked_candidates: list[dict[str, Any]] = []
        f3_would_block_this_cycle: list[dict[str, Any]] = []
        f3_would_admit_this_cycle = 0
        ema20_dist_le_6_this_cycle = 0
        ema20_dist_gt_6_this_cycle = 0
        breadth_cf_would_qualify_above_65: list[dict[str, Any]] = []
        enrolled_breadth_le_50 = 0
        enrolled_breadth_50_to_55 = 0
        enrolled_breadth_55_to_65 = 0
        cf_no_breadth_policy = replace(self.policy, max_market_breadth_24h_pct=Decimal("100.0"))
        qualified_new: list[tuple[bool, Instrument, PbuEvaluation, Sequence[Candle]]] = []
        enrolled_this_cycle = 0
        evaluated_new = 0
        enrollment_derivatives_captured = 0
        enrollment_4h_ema50_captured = 0
        enrollment_4h_ema50_below = 0
        enrollment_4h_ema50_above_or_eq = 0
        enrollment_4h_ema50_missing = 0
        enrolled_btc_below_1h_ema20 = 0
        enrolled_btc_at_or_above_1h_ema20 = 0
        enrolled_btc_1h_ema20_missing = 0

        # 2. Evaluate Stage-0 selected symbols across the Watchlist -> Confirmed Short funnel.
        cooldown_reset_new_peak_symbols: list[str] = []
        for inst in selected:
            sym = inst.id.symbol
            if sym in active_symbols_after or inst.base_asset in active_bases_after:
                continue
            bars = candles_by_symbol.get(sym)
            cooldown_info = latest_cooldown.get(sym)
            if cooldown_info is not None:
                prev_enrolled, prev_state, prev_peak = cooldown_info
                if (now - prev_enrolled) < cooldown_delta:
                    # Reset cooldown if a previously STOP_BREACHED episode was blown away by a
                    # fresh parabolic peak >= 1.15x the prior episode's peak (e.g. POWERUSDT).
                    reset_cooldown = False
                    if (
                        prev_state is PbuWatchState.STOP_BREACHED
                        and prev_peak is not None
                        and prev_peak.is_finite()
                        and prev_peak > Decimal("0")
                        and bars
                    ):
                        closed_48h = [
                            c for c in bars if c.closed and c.closed_at.astimezone(UTC) <= now
                        ][-48:]
                        if closed_48h:
                            new_h48 = max(c.high for c in closed_48h)
                            if (
                                new_h48.is_finite()
                                and new_h48 >= prev_peak * self.policy.cooldown_reset_new_peak_multiplier
                            ):
                                reset_cooldown = True
                    if reset_cooldown:
                        cooldown_reset_new_peak_symbols.append(sym)
                    else:
                        rejection_counts["cooldown_active"] += 1
                        continue
            if not bars:
                rejection_counts["candles_unavailable"] += 1
                continue
            quote = quotes_by_symbol.get(sym)
            evaluated_new += 1
            ev = evaluate_pbu_candidate(
                sym,
                bars,
                now=now,
                quote=quote,
                tick_size=inst.price_tick,
                policy=self.policy,
                market_breadth_24h_pct=market_breadth_24h_pct,
                btc_ret_6h_pct=btc_ret_6h_pct,
                btc_below_1h_ema20=btc_below_1h_ema20,
                btc_1h_ema20_known=btc_1h_ema20_known,
            )
            if not ev.qualified:
                rejection_counts[ev.reason] += 1
                if ev.reason == "broad_market_rally_guard" and quote is not None:
                    cf_ev = evaluate_pbu_candidate(
                        sym,
                        bars,
                        now=now,
                        quote=quote,
                        tick_size=inst.price_tick,
                        policy=cf_no_breadth_policy,
                        market_breadth_24h_pct=market_breadth_24h_pct,
                        btc_ret_6h_pct=btc_ret_6h_pct,
                        btc_below_1h_ema20=btc_below_1h_ema20,
                        btc_1h_ema20_known=btc_1h_ema20_known,
                    )
                    if cf_ev.qualified and cf_ev.bracket is not None:
                        breadth_cf_would_qualify_above_65.append(
                            {
                                "symbol": sym,
                                "base_asset": inst.base_asset,
                                "track": cf_ev.track.value if cf_ev.track is not None else None,
                                "conviction_tier": cf_ev.conviction_tier,
                                "is_tier_a_blowoff": is_pbu_priority_evaluation(cf_ev),
                                "pre_peak_pump_pct": (
                                    round(float(cf_ev.pre_peak_pump_pct), 2)
                                    if cf_ev.pre_peak_pump_pct is not None
                                    else None
                                ),
                                "rel_ret_6h_vs_btc": (
                                    round(float(cf_ev.rel_ret_6h_vs_btc), 2)
                                    if cf_ev.rel_ret_6h_vs_btc is not None
                                    else None
                                ),
                                "dist_below_1h_ema20_pct": (
                                    round(float(cf_ev.dist_below_1h_ema20_pct), 2)
                                    if cf_ev.dist_below_1h_ema20_pct is not None
                                    else None
                                ),
                                "ema20_dist_le_6": passes_pbu_ema20_distance_cap(
                                    cf_ev.dist_below_1h_ema20_pct
                                ),
                                "market_breadth_24h_pct": (
                                    float(market_breadth_24h_pct)
                                    if market_breadth_24h_pct is not None
                                    else None
                                ),
                                "entry_price": float(cf_ev.bracket.entry_price),
                                "stop_price": float(cf_ev.bracket.stop_price),
                                "target_price": float(cf_ev.bracket.target_price),
                                "risk_pct": round(float(cf_ev.bracket.risk_fraction * 100), 2),
                            }
                        )
                if quote is not None:
                    if ev.stage is PbuFunnelStage.EXHAUSTION_STAGING:
                        staging_candidates.append(
                            ev.stage_summary_dict(base_asset=inst.base_asset, last_price=quote.last)
                        )
                    elif ev.stage is PbuFunnelStage.EARLY_WATCH:
                        early_watch_candidates.append(
                            ev.stage_summary_dict(base_asset=inst.base_asset, last_price=quote.last)
                        )
                continue
            qualified_new.append((is_pbu_priority_evaluation(ev), inst, ev, bars))

        # Admit verified TIER A Blow-Off candidates ahead of non-priority candidates while applying
        # the 8/20 non-priority cap strictly to new admissions (never evicting active audit rows).
        qualified_new.sort(key=lambda item: 0 if item[0] else 1)
        non_priority_cap = min(
            self.policy.non_priority_max_active_watches, self.policy.max_active_watches
        )
        non_priority_active = sum(1 for ep in active_after if not is_pbu_unified_blowoff(ep))

        # v5.0 Pre-enrollment bounded fail-closed MTF RSI gate (`1W RSI14 < 45 OR 1D 7d-Peak >= 65`).
        mtf_results: dict[
            str, tuple[Decimal | None, Decimal | None, Decimal | None, bool | None, str | None]
        ] = {}
        mtf_rsi_evaluated = 0
        mtf_rsi_passed_count = 0
        mtf_rsi_blocked_failed = 0
        mtf_rsi_blocked_missing = 0
        if capture_mtf_rsi and qualified_new:
            mtf_to_fetch: list[Instrument] = []
            sim_active_count = len(active_after)
            sim_non_priority = non_priority_active
            sim_syms = set(active_symbols_after)
            sim_bases = set(active_bases_after)
            for is_priority, inst, _ev, _cand_bars in qualified_new:
                sym = inst.id.symbol
                if sym in sim_syms or inst.base_asset in sim_bases:
                    continue
                if sim_active_count >= self.policy.max_active_watches:
                    continue
                if not is_priority and sim_non_priority >= non_priority_cap:
                    continue
                sim_syms.add(sym)
                sim_bases.add(inst.base_asset)
                sim_active_count += 1
                if not is_priority:
                    sim_non_priority += 1
                if len(mtf_to_fetch) < MAX_ENROLLMENT_MTF_RSI_PER_CYCLE:
                    mtf_to_fetch.append(inst)
                else:
                    mtf_results[sym] = (
                        None,
                        None,
                        None,
                        None,
                        "enrollment_mtf_rsi_budget_exhausted",
                    )
            if mtf_to_fetch:
                mtf_task_map: dict[
                    asyncio.Task[
                        tuple[
                            Decimal | None,
                            Decimal | None,
                            Decimal | None,
                            bool | None,
                            str | None,
                        ]
                    ],
                    str,
                ] = {
                    asyncio.create_task(self._capture_enrollment_mtf_rsi(market, m_inst, now)): m_inst.id.symbol
                    for m_inst in mtf_to_fetch
                }
                done_mtf, pending_mtf = await asyncio.wait(
                    set(mtf_task_map),
                    timeout=ENROLLMENT_MTF_RSI_SHARED_TIMEOUT_SECONDS,
                )
                for p_task in pending_mtf:
                    p_task.cancel()
                if pending_mtf:
                    await asyncio.gather(*pending_mtf, return_exceptions=True)
                for m_task, m_sym in mtf_task_map.items():
                    if m_task in done_mtf and not m_task.cancelled():
                        m_exc = m_task.exception()
                        if m_exc is not None:
                            mtf_results[m_sym] = (
                                None,
                                None,
                                None,
                                None,
                                f"fetch_error:{type(m_exc).__name__}",
                            )
                        else:
                            mtf_results[m_sym] = m_task.result()
                    else:
                        mtf_results[m_sym] = (
                            None,
                            None,
                            None,
                            None,
                            "shared_timeout_exceeded",
                        )

        deriv_fetches_used = 0
        pending_deriv_slots: list[tuple[int, int, Instrument]] = []
        ema50_4h_fetches_used = 0
        pending_4h_slots: list[tuple[int, int, Instrument, Decimal]] = []
        for is_priority, inst, ev, cand_bars in qualified_new:
            sym = inst.id.symbol
            if sym in active_symbols_after or inst.base_asset in active_bases_after:
                continue
            cohort_label = "tier_a_blowoff" if is_priority else "non_priority"
            if len(active_after) >= self.policy.max_active_watches:
                rejection_counts["capacity_full"] += 1
                capacity_blocked_candidates.append({
                    "symbol": sym,
                    "priority_cohort": cohort_label,
                    "conviction_tier": ev.conviction_tier,
                    "pre_peak_pump_pct": (
                        round(float(ev.pre_peak_pump_pct), 2)
                        if ev.pre_peak_pump_pct is not None
                        else None
                    ),
                    "rel_ret_6h_vs_btc": (
                        round(float(ev.rel_ret_6h_vs_btc), 2)
                        if ev.rel_ret_6h_vs_btc is not None
                        else None
                    ),
                    "reason": "capacity_full",
                })
                continue
            if not is_priority and non_priority_active >= non_priority_cap:
                rejection_counts["capacity_reserved_non_priority"] += 1
                capacity_blocked_candidates.append({
                    "symbol": sym,
                    "priority_cohort": cohort_label,
                    "conviction_tier": ev.conviction_tier,
                    "pre_peak_pump_pct": (
                        round(float(ev.pre_peak_pump_pct), 2)
                        if ev.pre_peak_pump_pct is not None
                        else None
                    ),
                    "rel_ret_6h_vs_btc": (
                        round(float(ev.rel_ret_6h_vs_btc), 2)
                        if ev.rel_ret_6h_vs_btc is not None
                        else None
                    ),
                    "reason": "capacity_reserved_non_priority",
                })
                continue
            rsi_1w, rsi_1d, rsi_1d_peak_7d, mtf_passed, mtf_missing_reason = mtf_results.get(
                sym, (None, None, None, None, None)
            )
            if capture_mtf_rsi:
                mtf_rsi_evaluated += 1
                if mtf_passed is True:
                    mtf_rsi_passed_count += 1
                elif self.policy.require_mtf_macro_or_daily_ob_gate:
                    block_reason = (
                        "mtf_rsi_gate_failed" if mtf_passed is False else "mtf_rsi_unavailable"
                    )
                    rejection_counts[block_reason] += 1
                    if mtf_passed is False:
                        mtf_rsi_blocked_failed += 1
                    else:
                        mtf_rsi_blocked_missing += 1
                    q_block = quotes_by_symbol.get(sym)
                    if q_block is not None:
                        staged_block = replace(
                            ev,
                            qualified=False,
                            stage=PbuFunnelStage.EXHAUSTION_STAGING,
                            reason=block_reason,
                        ).stage_summary_dict(base_asset=inst.base_asset, last_price=q_block.last)
                        staged_block["rsi_1w"] = (
                            round(float(rsi_1w), 2) if rsi_1w is not None else None
                        )
                        staged_block["rsi_1d"] = (
                            round(float(rsi_1d), 2) if rsi_1d is not None else None
                        )
                        staged_block["rsi_1d_peak_7d"] = (
                            round(float(rsi_1d_peak_7d), 2) if rsi_1d_peak_7d is not None else None
                        )
                        staged_block["mtf_rsi_gate_passed"] = mtf_passed
                        staged_block["mtf_rsi_missing_reason"] = mtf_missing_reason
                        staging_candidates.append(staged_block)
                    continue
            prior_rec = prior_staging.get(sym)
            prior_cycles = (
                int(prior_rec.get("cycles_staged", 0))
                if prior_rec is not None
                and prior_rec.get("stage") == PbuFunnelStage.EXHAUSTION_STAGING.value
                else 0
            )
            new_ep = create_pbu_episode(
                symbol=sym,
                base_asset=inst.base_asset,
                evaluation=ev,
                now=now,
                policy=self.policy,
                prior_staging_cycles=prior_cycles,
                evidence_observed_at=evidence_observed_at,
                entry_quote=quotes_by_symbol.get(sym),
                btc_ema20_1h=btc_ema20_1h,
                btc_below_1h_ema20=btc_below_1h_ema20,
                btc_1h_ema20_missing_reason=btc_1h_ema20_missing_reason,
                rsi_1w=rsi_1w,
                rsi_1d=rsi_1d,
                rsi_1d_peak_7d=rsi_1d_peak_7d,
                mtf_rsi_gate_passed=mtf_passed,
                mtf_rsi_missing_reason=mtf_missing_reason,
            )
            if rebound_capture:
                new_ep = replace(
                    new_ep, rebound_evidence=capture_rebound_evidence(
                        ev.rel_ret_6h_vs_btc, cand_bars, btc_raw or (), now,
                    ),
                )
            u_idx = len(updated_episodes)
            a_idx = len(active_after)
            if derivatives_port is not None:
                if deriv_fetches_used < MAX_ENROLLMENT_DERIVATIVES_PER_CYCLE:
                    deriv_fetches_used += 1
                    pending_deriv_slots.append((u_idx, a_idx, inst))
                else:
                    new_ep = replace(
                        new_ep,
                        enrollment_derivatives=PbuEnrollmentDerivatives(
                            captured_at=now,
                            missing_reason="enrollment_derivatives_budget_exhausted",
                        ),
                    )
            if capture_4h_ema50:
                if ema50_4h_fetches_used < MAX_ENROLLMENT_4H_EMA50_PER_CYCLE:
                    ema50_4h_fetches_used += 1
                    pending_4h_slots.append((u_idx, a_idx, inst, new_ep.entry_price))
                else:
                    new_ep = replace(
                        new_ep,
                        closed_4h_ema50_missing_reason="enrollment_4h_ema50_budget_exhausted",
                    )
                    enrollment_4h_ema50_missing += 1
            updated_episodes.append(new_ep)
            active_after.append(new_ep)
            if not is_priority:
                non_priority_active += 1
            active_symbols_after.add(sym)
            active_bases_after.add(inst.base_asset)
            latest_cooldown[sym] = (now, new_ep.state, new_ep.peak_price)
            enrolled_this_cycle += 1
            enrolled_symbols.append(sym)
            enrolled_by_track[new_ep.track.value] += 1
            enrolled_by_tier[new_ep.conviction_tier] += 1
            enrolled_by_priority[cohort_label] += 1
            if has_verified_pbu_prior_pump(new_ep.pre_peak_pump_pct):
                f3_would_admit_this_cycle += 1
            else:
                f3_would_block_this_cycle.append(
                    {
                        "symbol": new_ep.symbol,
                        "episode_id": new_ep.episode_id,
                        "conviction_tier": new_ep.conviction_tier,
                        "pre_peak_pump_pct": round(float(new_ep.pre_peak_pump_pct), 2),
                    }
                )
            ema20_cap_pass = passes_pbu_ema20_distance_cap(new_ep.dist_below_1h_ema20_pct)
            if ema20_cap_pass is True:
                ema20_dist_le_6_this_cycle += 1
            elif ema20_cap_pass is False:
                ema20_dist_gt_6_this_cycle += 1
            if new_ep.btc_below_1h_ema20 is True:
                enrolled_btc_below_1h_ema20 += 1
            elif new_ep.btc_below_1h_ema20 is False:
                enrolled_btc_at_or_above_1h_ema20 += 1
            else:
                enrolled_btc_1h_ema20_missing += 1
            b50 = passes_pbu_breadth_cap(
                new_ep.enrollment_market_breadth_24h_pct, max_pct=Decimal("50.0")
            )
            b55 = passes_pbu_breadth_cap(
                new_ep.enrollment_market_breadth_24h_pct, max_pct=Decimal("55.0")
            )
            if b50 is True:
                enrolled_breadth_le_50 += 1
            elif b55 is True:
                enrolled_breadth_50_to_55 += 1
            elif b55 is False:
                enrolled_breadth_55_to_65 += 1

        # Fetch bounded enrollment derivatives and closed 4H EMA50 concurrently under ONE shared
        # 3.5s wall-clock deadline so neither enrichment can compound latency inside the 25s /tick cap.
        task_deriv_map: dict[asyncio.Task[PbuEnrollmentDerivatives], tuple[int, int]] = (
            {
                asyncio.create_task(
                    self._capture_enrollment_derivatives(derivatives_port, slot_inst, now)
                ): (u_idx, a_idx)
                for u_idx, a_idx, slot_inst in pending_deriv_slots
            }
            if derivatives_port is not None and pending_deriv_slots
            else {}
        )
        task_4h_map: dict[
            asyncio.Task[tuple[Decimal | None, bool | None, str | None]],
            tuple[int, int],
        ] = (
            {
                asyncio.create_task(
                    self._capture_enrollment_4h_ema50(market, slot_inst, slot_entry, now)
                ): (u_idx, a_idx)
                for u_idx, a_idx, slot_inst, slot_entry in pending_4h_slots
            }
            if pending_4h_slots
            else {}
        )
        all_enrichment_tasks: set[asyncio.Task[Any]] = set(task_deriv_map) | set(task_4h_map)
        if all_enrichment_tasks:
            if task_deriv_map and task_4h_map:
                shared_timeout = min(
                    ENROLLMENT_DERIVATIVES_SHARED_TIMEOUT_SECONDS,
                    ENROLLMENT_4H_EMA50_SHARED_TIMEOUT_SECONDS,
                )
            elif task_deriv_map:
                shared_timeout = ENROLLMENT_DERIVATIVES_SHARED_TIMEOUT_SECONDS
            else:
                shared_timeout = ENROLLMENT_4H_EMA50_SHARED_TIMEOUT_SECONDS
            done_enrich, pending_enrich = await asyncio.wait(
                all_enrichment_tasks,
                timeout=shared_timeout,
            )
            for pending_task in pending_enrich:
                pending_task.cancel()
            if pending_enrich:
                await asyncio.gather(*pending_enrich, return_exceptions=True)

            for deriv_task, (u_idx, a_idx) in task_deriv_map.items():
                if deriv_task in done_enrich and not deriv_task.cancelled():
                    exc = deriv_task.exception()
                    deriv = (
                        PbuEnrollmentDerivatives(
                            captured_at=now,
                            missing_reason=f"fetch_error:{type(exc).__name__}",
                        )
                        if exc is not None
                        else deriv_task.result()
                    )
                else:
                    deriv = PbuEnrollmentDerivatives(
                        captured_at=now,
                        missing_reason="shared_timeout_exceeded",
                    )
                updated_episodes[u_idx] = replace(updated_episodes[u_idx], enrollment_derivatives=deriv)
                active_after[a_idx] = replace(active_after[a_idx], enrollment_derivatives=deriv)
                enrollment_derivatives_captured += 1

            for task_4h, (u_idx, a_idx) in task_4h_map.items():
                ema50_4h_val: Decimal | None
                below_4h: bool | None
                miss_reason: str | None
                if task_4h in done_enrich and not task_4h.cancelled():
                    exc_4h = task_4h.exception()
                    if exc_4h is not None:
                        ema50_4h_val, below_4h, miss_reason = None, None, f"fetch_error:{type(exc_4h).__name__}"
                    else:
                        ema50_4h_val, below_4h, miss_reason = task_4h.result()
                else:
                    ema50_4h_val, below_4h, miss_reason = None, None, "shared_timeout_exceeded"
                updated_episodes[u_idx] = replace(
                    updated_episodes[u_idx],
                    ema50_4h=ema50_4h_val,
                    below_closed_4h_ema50=below_4h,
                    closed_4h_ema50_missing_reason=miss_reason,
                )
                active_after[a_idx] = replace(
                    active_after[a_idx],
                    ema50_4h=ema50_4h_val,
                    below_closed_4h_ema50=below_4h,
                    closed_4h_ema50_missing_reason=miss_reason,
                )
                if below_4h is True:
                    enrollment_4h_ema50_captured += 1
                    enrollment_4h_ema50_below += 1
                elif below_4h is False:
                    enrollment_4h_ema50_captured += 1
                    enrollment_4h_ema50_above_or_eq += 1
                else:
                    enrollment_4h_ema50_missing += 1

        # Prioritize BTC-relative weak coins at the top of Watchlist views.
        def _rel_weak_key(item: dict[str, Any]) -> tuple[int, float, str]:
            rel = item.get("rel_ret_6h_vs_btc")
            return (0, float(rel), str(item.get("symbol", ""))) if rel is not None else (
                1,
                0.0,
                str(item.get("symbol", "")),
            )

        staging_candidates.sort(key=_rel_weak_key)
        early_watch_candidates.sort(key=_rel_weak_key)

        status = (
            "degraded"
            if (fetch_failures or not instruments or not quotes_by_symbol)
            else "ok"
        )
        cycle_summary: dict[str, Any] = {
            "cycle_id": str(uuid4()),
            "evaluated_at": now.isoformat(),
            "status": status,
            "shadow_only": True,
            "live_radar_unaffected": True,
            "policy_version": self.policy.version,
            "admission_policy_id": self.policy.admission_policy_id,
            "universe_instruments": len(instruments),
            "fresh_quotes": len(quotes_by_symbol),
            "market_breadth_24h_pct": (
                float(market_breadth_24h_pct) if market_breadth_24h_pct is not None else None
            ),
            "btc_ret_6h_pct": (
                round(float(btc_ret_6h_pct), 2) if btc_ret_6h_pct is not None else None
            ),
            "handoff_symbols_count": len(handoff_symbols),
            "persisted_staging_pinned_count": len(staged_exhaustion_symbols),
            "persisted_early_watch_pinned_count": len(early_watch_pinned_symbols),
            "stage0_selected": len(selected),
            "stage0_selection": stage0_plan.as_dict(total_1h_kline_calls=len(to_fetch)),
            "f3_prior_pump_challenger": {
                "admission_policy_id": self.policy.admission_policy_id,
                "threshold_pct": float(PBU_GRADUATION_MIN_PRIOR_PUMP_PCT),
                "pump_window_spec": PBU_PRIOR_PUMP_WINDOW_SPEC,
                "enforced": self.policy.enforce_prior_blowoff_pump_enrollment,
                "would_admit_this_cycle": f3_would_admit_this_cycle,
                "would_block_count_this_cycle": len(f3_would_block_this_cycle),
                "would_block_this_cycle": f3_would_block_this_cycle[:20],
            },
            "ema20_dist_challenger": {
                "formula_spec": PBU_EMA20_DIST_FORMULA_SPEC,
                "threshold_pct": float(PBU_EMA20_DIST_CAP_SHADOW_PCT),
                "shadow_only": True,
                "enrolled_le_6_this_cycle": ema20_dist_le_6_this_cycle,
                "enrolled_gt_6_this_cycle": ema20_dist_gt_6_this_cycle,
            },
            "breadth_counterfactual_challenger": {
                "shadow_only": True,
                "live_max_breadth_pct": float(self.policy.max_market_breadth_24h_pct),
                "challenger_caps_pct": [float(c) for c in PBU_BREADTH_CHALLENGER_CAPS_PCT],
                "enrolled_le_50_this_cycle": enrolled_breadth_le_50,
                "enrolled_50_to_55_this_cycle": enrolled_breadth_50_to_55,
                "enrolled_55_to_65_this_cycle": enrolled_breadth_55_to_65,
                "would_qualify_above_65_count_this_cycle": len(breadth_cf_would_qualify_above_65),
                "would_qualify_above_65_this_cycle": breadth_cf_would_qualify_above_65[:20],
            },
            "closed_4h_ema50_challenger": {
                "formula_spec": PBU_CLOSED_4H_EMA50_FORMULA_SPEC,
                "shadow_only": True,
                "captured_this_cycle": enrollment_4h_ema50_captured,
                "below_4h_ema50_this_cycle": enrollment_4h_ema50_below,
                "above_or_eq_4h_ema50_this_cycle": enrollment_4h_ema50_above_or_eq,
                "missing_this_cycle": enrollment_4h_ema50_missing,
            },
            "btc_1h_ema20_challenger": {
                "formula_spec": PBU_BTC_1H_EMA20_FORMULA_SPEC,
                "shadow_only": not self.policy.require_btc_below_1h_ema20_htf,
                "enforced_on_htf": self.policy.require_btc_below_1h_ema20_htf,
                "btc_ema20_1h": float(btc_ema20_1h) if btc_ema20_1h is not None else None,
                "btc_below_1h_ema20": btc_below_1h_ema20,
                "missing_reason": btc_1h_ema20_missing_reason,
                "enrolled_below_this_cycle": enrolled_btc_below_1h_ema20,
                "enrolled_at_or_above_this_cycle": enrolled_btc_at_or_above_1h_ema20,
                "enrolled_missing_this_cycle": enrolled_btc_1h_ema20_missing,
            },
            "mtf_rsi_challenger": {
                "formula_spec": PBU_MTF_RSI_FORMULA_SPEC,
                "enforced": bool(
                    self.policy.require_mtf_macro_or_daily_ob_gate and capture_mtf_rsi
                ),
                "weekly_rsi_max": float(self.policy.mtf_weekly_rsi_max),
                "daily_7d_peak_rsi_min": float(self.policy.mtf_daily_7d_peak_rsi_min),
                "evaluated_this_cycle": mtf_rsi_evaluated,
                "passed_this_cycle": mtf_rsi_passed_count,
                "blocked_failed_this_cycle": mtf_rsi_blocked_failed,
                "blocked_missing_this_cycle": mtf_rsi_blocked_missing,
            },
            "pending_25r_runners_checked": pending_25r_checked,
            "pending_25r_runners_completed": pending_25r_completed,
            "evaluated_new": evaluated_new,
            "enrolled_count": enrolled_this_cycle,
            "enrolled_by_track": dict(sorted(enrolled_by_track.items())),
            "enrolled_by_tier": dict(sorted(enrolled_by_tier.items())),
            "enrolled_by_priority": dict(sorted(enrolled_by_priority.items())),
            "resolved_count": resolved_this_cycle,
            "active_count": len(active_after),
            "active_priority_count": sum(1 for ep in active_after if is_pbu_unified_blowoff(ep)),
            "active_non_priority_count": non_priority_active,
            "cooldown_reset_new_peak_symbols": cooldown_reset_new_peak_symbols,
            "non_priority_cap": non_priority_cap,
            "capacity_blocked_count": len(capacity_blocked_candidates),
            "capacity_blocked_candidates": capacity_blocked_candidates[:20],
            "enrollment_derivatives_captured": enrollment_derivatives_captured,
            "early_watch_count": len(early_watch_candidates),
            "staging_count": len(staging_candidates),
            "early_watch_candidates": early_watch_candidates[:20],
            "staging_candidates": staging_candidates[:20],
            "fetch_failures": len(fetch_failures),
            "rejection_counts": dict(sorted(rejection_counts.items())),
        }
        if rebound_capture:
            cycle_summary["rebound_research_capture"] = True
        if minute_enabled:
            cycle_summary.update(minute_counts, minute_expiries_pending=deferred_minute_expiries)
        persisted_early_watch = [
            cand
            for cand in early_watch_candidates
            if (cand.get("pre_peak_pump_pct") or 0.0) >= 25.0
            and cand.get("net_pump_vs_72h_open_pct") is not None
            and float(cand["net_pump_vs_72h_open_pct"]) >= 15.0
            and cand.get("peak_vs_98h_high_ratio") is not None
            and float(cand["peak_vs_98h_high_ratio"]) >= 0.90
            and cand.get("drawdown_from_peak_pct") is not None
            and float(cand["drawdown_from_peak_pct"]) >= -38.0
        ][:15]
        await asyncio.to_thread(
            self.store.save_cycle,
            cycle_summary,
            updated_episodes,
            staged_candidates=[*staging_candidates, *persisted_early_watch],
            enrolled_symbols=enrolled_symbols,
            evaluated_at=now,
            cancel_event=cancel_event,
        )
        return cycle_summary

    def _watchlist_status(self, episode: PbuWatchEpisode, now: datetime) -> str:
        if episode.state is not PbuWatchState.WATCHING:
            return "resolved"
        if episode.minute_expiry_pending:
            return "outcome_pending"
        if now >= episode.expires_at:
            return "window_ended"
        if episode.policy_version != self.policy.version:
            return "prior_policy"
        if not episode.coverage_complete or episode.updated_at > now:
            return "evidence_unavailable"
        if now - episode.updated_at > self._watchlist_max_age:
            return "observation_stale"
        if episode.breakdown_trigger is None:
            return "no_recorded_trigger"
        if episode.breakdown_observation is None:
            return "awaiting_breakdown"
        signal = PbuHandoffSignal.from_episode(episode.as_dict())
        if signal is None or signal.observed_at > now:
            return "evidence_unavailable"
        if now - signal.observed_at > MAX_SIGNAL_AGE:
            return "handoff_window_ended"
        if self.settings.post_blowoff_unwind_watch_enabled and self.settings.pbu_handoff_capture_enabled:
            return "eligible_for_shadow_recheck"
        return "breakdown_observed"

    @property
    def _watchlist_max_age(self) -> timedelta:
        return timedelta(hours=self.settings.screener_interval_hours, minutes=15)

    def _decorate_episode(self, episode: PbuWatchEpisode, now: datetime) -> dict[str, Any]:
        checklist = build_pbu_episode_checklist(
            episode,
            current_policy_version=self.policy.version,
            now=now,
        )
        gates_passed = sum(1 for item in checklist if item.get("passed") is True)
        lane, grad_reason, rem_rr = evaluate_pbu_radar_graduation(
            episode,
            current_policy_version=self.policy.version,
            now=now,
        )
        return {
            **episode.as_dict(),
            "watchlist_status": self._watchlist_status(episode, now),
            "radar_lane": lane,
            "graduation_reason": grad_reason,
            "remaining_net_rr": float(rem_rr) if rem_rr is not None else None,
            "checklist": checklist,
            "gates_passed": gates_passed,
            "gates_total": len(checklist),
        }

    def episode_view(self, episode_id: str) -> dict[str, Any] | None:
        episode = self.store.get_episode(episode_id)
        if episode is None:
            return None
        return {
            "record_kind": "pbu_shadow_episode",
            "current_policy_version": self.policy.version,
            "episode": self._decorate_episode(episode, datetime.now(UTC)),
        }

    def snapshot(self, *, limit: int = 1000, resolved_limit: int = 150) -> dict[str, Any]:
        # Include active episodes independently of terminal-history pagination.
        # Compute summaries over full history (up to `limit`, default 1000) while keeping the
        # serialized `resolved` list bounded for fast HTTP snapshots.
        now = datetime.now(UTC)
        active_eps, recent_eps, latest, staging_records = self.store.read_snapshot_state(
            limit=limit,
            now=now,
            staging_max_age_hours=24,
        )
        seen: set[str] = {ep.episode_id for ep in active_eps}
        combined: list[PbuWatchEpisode] = list(active_eps)
        for ep in recent_eps:
            if ep.episode_id not in seen:
                combined.append(ep)
                seen.add(ep.episode_id)
        active = [self._decorate_episode(ep, now) for ep in active_eps]
        resolved_cap = max(1, min(limit, resolved_limit))
        resolved = [
            self._decorate_episode(ep, now)
            for ep in combined if ep.state is not PbuWatchState.WATCHING
        ][:resolved_cap]
        early_watch = (
            list(latest.get("early_watch_candidates") or ())
            if isinstance(latest, dict) and latest.get("status") != "failed"
            else []
        )
        staging = (
            list(latest.get("staging_candidates") or ())
            if isinstance(latest, dict) and latest.get("status") != "failed"
            else []
        )
        version_matched = [ep for ep in combined if ep.policy_version == self.policy.version]
        persisted_staging = [
            rec
            for rec in staging_records.values()
            if rec.get("stage") == PbuFunnelStage.EXHAUSTION_STAGING.value
        ]
        stages: list[dict[str, Any]] = []
        if (
            self.settings.post_blowoff_unwind_watch_enabled
            and latest is not None
            and latest.get("status") == "ok"
            and latest.get("policy_version") == self.policy.version
        ):
            observed_at = utc(latest["evaluated_at"])
            if timedelta(0) <= now - observed_at < self._watchlist_max_age:
                active_symbols = {ep.symbol for ep in active_eps}
                for row in [*staging, *early_watch]:
                    symbol = row["symbol"]
                    if symbol in active_symbols:
                        continue
                    active_symbols.add(symbol)
                    stage_checklist = build_pbu_stage_checklist(row)
                    is_wl_stage = is_actionable_pbu_watchlist_stage(row)
                    stages.append({
                        "symbol": symbol,
                        "stage": row["stage"],
                        "reason": row["reason"],
                        "track": row.get("track"),
                        "observed_at": observed_at.isoformat(),
                        "expires_at": (observed_at + self._watchlist_max_age).isoformat(),
                        "radar_lane": "WATCHLIST" if is_wl_stage else "SHADOW_ONLY",
                        "last_price": row.get("last_price"),
                        "tick_size": row.get("tick_size"),
                        "projected_entry": row.get("projected_entry"),
                        "projected_stop": row.get("projected_stop"),
                        "projected_trigger": row.get("projected_trigger"),
                        "projected_targets": row.get("projected_targets"),
                        "risk_pct": row.get("risk_pct"),
                        "risk_reward_ratio": row.get("risk_reward_ratio"),
                        "conviction_tier": row.get("conviction_tier"),
                        "pre_peak_pump_pct": row.get("pre_peak_pump_pct"),
                        "net_pump_vs_72h_open_pct": row.get("net_pump_vs_72h_open_pct"),
                        "peak_vs_98h_high_ratio": row.get("peak_vs_98h_high_ratio"),
                        "true_net_pump_ge_15": row.get("true_net_pump_ge_15"),
                        "htf_pump_14d_pct": row.get("htf_pump_14d_pct"),
                        "htf_dd_14d_pct": row.get("htf_dd_14d_pct"),
                        "htf_pos_14d": row.get("htf_pos_14d"),
                        "drawdown_from_peak_pct": row.get("drawdown_from_peak_pct"),
                        "range_48h_pct": row.get("range_48h_pct"),
                        "rsi_1h": row.get("rsi_1h"),
                        "rel_ret_6h_vs_btc": row.get("rel_ret_6h_vs_btc"),
                        "volume_decay_ratio": row.get("volume_decay_ratio"),
                        "below_ema80": row.get("below_ema80"),
                        "ema20_1h": row.get("ema20_1h"),
                        "ema50_1h": row.get("ema50_1h"),
                        "vwap_24h": row.get("vwap_24h"),
                        "checklist": stage_checklist,
                        "gates_passed": sum(1 for item in stage_checklist if item.get("passed") is True),
                        "gates_total": len(stage_checklist),
                    })

                def _stage_sort_key(item: dict[str, Any]) -> tuple[int, float, str]:
                    lane_rank = 0 if item.get("radar_lane") == "WATCHLIST" else 1
                    px = item.get("last_price")
                    e20 = item.get("ema20_1h")
                    if isinstance(px, (int, float)) and isinstance(e20, (int, float)) and px > 0 and e20 > 0:
                        dist_e20 = abs((e20 - px) / e20)
                    else:
                        dist_e20 = 9.99
                    return (lane_rank, dist_e20, str(item.get("symbol", "")))

                stages.sort(key=_stage_sort_key)
        return {
            "enabled": bool(self.settings.post_blowoff_unwind_watch_enabled),
            "shadow_only": True,
            "live_radar_unaffected": True,
            "policy_version": self.policy.version,
            "latest_cycle": latest,
            "summary": summarize_pbu_episodes(version_matched),
            "summary_all_versions": summarize_pbu_episodes(combined),
            "early_watch": early_watch,
            "staging": staging,
            "persisted_staging": persisted_staging[:30],
            "active": active,
            "resolved": resolved,
            "watchlist_stages": stages,
            "funnel": {
                "early_watch": early_watch,
                "exhaustion_staging": staging,
                "confirmed_active": active,
                "resolved": resolved,
            },
        }
