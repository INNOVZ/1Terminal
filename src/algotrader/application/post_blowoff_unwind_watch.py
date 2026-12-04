"""Bounded Shadow 3-Track Post-Gainer -> PBU Watch Service (isolated from live radar/longs)."""

from __future__ import annotations

import asyncio
import threading
from collections import Counter
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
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
from algotrader.domain.ports import MarketDataPort
from algotrader.domain.post_blowoff_unwind_watch import (
    PBU_GRADUATION_MIN_PRIOR_PUMP_PCT,
    PbuEvaluation,
    PbuFunnelStage,
    PbuWatchEpisode,
    PbuWatchPolicy,
    PbuWatchState,
    advance_pbu_episode,
    build_pbu_episode_checklist,
    build_pbu_stage_checklist,
    compute_market_breadth_24h_pct,
    compute_pbu_htf_14d_context,
    create_pbu_episode,
    evaluate_pbu_candidate,
    evaluate_pbu_radar_graduation,
    is_actionable_pbu_watchlist_stage,
    select_pbu_stage0_instruments,
    summarize_pbu_episodes,
)
from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore
from algotrader.infrastructure.top_gainer_short_watch import TopGainerShortWatchStore

MAX_MINUTE_WINDOWS_PER_CYCLE = 8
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
        self.policy = policy or PbuWatchPolicy()
        self.top_gainer_store = top_gainer_store
        self._concurrency = max(1, int(concurrency))

    def _active_top_gainer_handoff_symbols(
        self, *, now: datetime | None = None
    ) -> tuple[tuple[str, ...], int]:
        """Return `(handoff_symbols, collapsed_count)` prioritizing recently collapsed top gainers first."""
        if self.top_gainer_store is None:
            return (), 0
        collapsed: list[str] = []
        active: list[str] = []
        try:
            recent_collapsed = getattr(self.top_gainer_store, "recent_collapsed_episodes", None)
            if callable(recent_collapsed):
                collapsed = [
                    ep.symbol
                    for ep in recent_collapsed(now=now, max_age_hours=72, limit=30)
                ]
        except Exception:
            collapsed = []
        try:
            active = [ep.symbol for ep in self.top_gainer_store.active_episodes()]
        except Exception:
            active = []
        merged = tuple(dict.fromkeys((*collapsed, *active)))
        return merged, len(set(collapsed))

    async def _load_outcome_minutes(
        self,
        market: MarketDataPort,
        now: datetime,
        active: Sequence[PbuWatchEpisode],
        instruments: dict[str, Instrument],
        hourly: dict[str, list[Candle]],
    ) -> tuple[dict[str, PbuOutcomeMinutes], dict[str, int]]:
        windows: list[tuple[PbuWatchEpisode, str, datetime, datetime]] = []
        for ep in sorted(active, key=lambda item: (item.expires_at, item.symbol, item.episode_id)):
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

    async def run_cycle(
        self,
        market: MarketDataPort,
        *,
        evaluated_at: datetime | None = None,
    ) -> dict[str, Any]:
        timestamp = evaluated_at or datetime.now(UTC)
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError("evaluated_at must be timezone-aware")
        now = timestamp.astimezone(UTC)
        cancel_event = threading.Event()
        try:
            return await self._run_cycle(
                market, now=now, replay=evaluated_at is not None, cancel_event=cancel_event,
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
            dict[str, datetime],
            tuple[str, ...],
            int,
            dict[str, dict[str, Any]],
            dict[str, dict[str, Any]],
        ]:
            handoffs, collapsed_count = self._active_top_gainer_handoff_symbols(now=now)
            return (
                self.store.active_episodes(),
                self.store.latest_enrolled_by_symbol(),
                handoffs,
                collapsed_count,
                self.store.recent_staging_records(now=now, max_age_hours=24),
                self.store.recent_staging_records(now=now, max_age_hours=6),
            )

        (
            active,
            latest_enrolled,
            handoff_symbols,
            collapsed_handoff_count,
            prior_staging,
            recent_6h_staging,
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
        combined_handoffs = tuple(dict.fromkeys((*handoff_symbols, *staged_exhaustion_symbols)))

        # Deduct active episodes that fell below Stage-0 liquidity from `max_candidates_per_cycle`
        # so active refreshes + Stage-0 selections stay strictly capped inside the cycle budget.
        illiquid_active_count = sum(
            1
            for sym in active_by_symbol
            if sym in inst_by_symbol
            and (
                sym not in quotes_by_symbol
                or quotes_by_symbol[sym].quote_volume_24h < self.policy.min_quote_volume_24h
            )
        )
        stage0_budget = max(0, self.policy.max_candidates_per_cycle - illiquid_active_count)
        stage0_policy = (
            replace(self.policy, max_candidates_per_cycle=stage0_budget)
            if illiquid_active_count > 0
            else self.policy
        )
        selected = select_pbu_stage0_instruments(
            instruments,
            quotes_by_symbol,
            stage0_policy,
            now=now,
            pinned_symbols=tuple(active_by_symbol.keys()),
            handoff_symbols=combined_handoffs,
        )

        # Ensure active episodes whose quote dipped below $20M still fetch 1H bars for resolution,
        # and fetch BTCUSDT (at most 1 extra call) when present to compute 6h BTC-relative weakness.
        to_fetch: dict[str, Instrument] = {inst.id.symbol: inst for inst in selected}
        for sym in active_by_symbol:
            if sym not in to_fetch and sym in inst_by_symbol:
                to_fetch[sym] = inst_by_symbol[sym]
        if "BTCUSDT" in inst_by_symbol and "BTCUSDT" not in to_fetch and selected:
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
            await self._load_outcome_minutes(market, now, active, inst_by_symbol, candles_by_symbol)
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
            updated_episodes.append(advanced)
            if advanced.state is PbuWatchState.WATCHING:
                active_after.append(advanced)
            else:
                resolved_this_cycle += 1

        active_symbols_after = {ep.symbol for ep in active_after}
        active_bases_after = {ep.base_asset for ep in active_after}
        cooldown_delta = timedelta(hours=self.policy.cooldown_hours)

        rejection_counts: Counter[str] = Counter()
        enrolled_by_track: Counter[str] = Counter()
        enrolled_by_tier: Counter[str] = Counter()
        enrolled_symbols: list[str] = []
        early_watch_candidates: list[dict[str, Any]] = []
        staging_candidates: list[dict[str, Any]] = []
        enrolled_this_cycle = 0
        evaluated_new = 0

        # 2. Evaluate Stage-0 selected symbols across the Watchlist -> Confirmed Short funnel.
        evaluated_records: list[tuple[Instrument, Quote | None, list[Candle], PbuEvaluation]] = []
        for inst in selected:
            sym = inst.id.symbol
            if sym in active_symbols_after or inst.base_asset in active_bases_after:
                continue
            prev_enrolled = latest_enrolled.get(sym)
            if prev_enrolled is not None and (now - prev_enrolled) < cooldown_delta:
                rejection_counts["cooldown_active"] += 1
                continue
            bars = candles_by_symbol.get(sym)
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
            )
            evaluated_records.append((inst, quote, bars, ev))

        # 2b. Selectively fetch 1D (limit=15, Binance weight=1) ONLY when a staged/confirmed symbol
        # (or active triggered episode) has 72h pump < 20% and needs 14d HTF top-gainer verification
        # (e.g. multi-day HTF gainers peaking 4-14 days ago vs 30d dead-low slow-bleeders).
        htf_targets: dict[str, Instrument] = {}
        for inst, _, _, ev in evaluated_records:
            if (ev.qualified or ev.stage is PbuFunnelStage.EXHAUSTION_STAGING) and (
                ev.pre_peak_pump_pct is None or ev.pre_peak_pump_pct < PBU_GRADUATION_MIN_PRIOR_PUMP_PCT
            ):
                htf_targets[inst.id.symbol] = inst
        for ep in active_after:
            if (
                ep.breakdown_trigger is not None
                and ep.htf_pump_14d_pct is None
                and ep.pre_peak_pump_pct < PBU_GRADUATION_MIN_PRIOR_PUMP_PCT
                and ep.symbol in inst_by_symbol
                and ep.symbol not in htf_targets
            ):
                htf_targets[ep.symbol] = inst_by_symbol[ep.symbol]

        daily_by_symbol: dict[str, list[Candle]] = {}
        if htf_targets:
            capped_htf = list(htf_targets.items())[:20]

            async def _fetch_1d(sym: str, inst: Instrument) -> None:
                async with sem:
                    try:
                        bars_1d = list(await asyncio.wait_for(market.candles(inst, "1d", 15), timeout=3))
                        daily_by_symbol[sym] = bars_1d
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        daily_by_symbol[sym] = []

            await asyncio.gather(*(_fetch_1d(sym, inst) for sym, inst in capped_htf))

        # Backfill 14d HTF context onto active triggered episodes missing it (e.g. across upgrades).
        if daily_by_symbol:
            for idx, ep in enumerate(updated_episodes):
                if (
                    ep.state is PbuWatchState.WATCHING
                    and ep.breakdown_trigger is not None
                    and ep.htf_pump_14d_pct is None
                    and ep.symbol in daily_by_symbol
                ):
                    p14, dd14, pos14 = compute_pbu_htf_14d_context(
                        daily_by_symbol[ep.symbol],
                        now=now,
                        peak_price_48h=ep.peak_price,
                        close_now=ep.entry_price,
                    )
                    if p14 is not None:
                        updated_episodes[idx] = replace(
                            ep, htf_pump_14d_pct=p14, htf_dd_14d_pct=dd14, htf_pos_14d=pos14
                        )

        for inst, quote, bars, ev in evaluated_records:
            sym = inst.id.symbol
            if sym in daily_by_symbol and quote is not None:
                p14, dd14, pos14 = compute_pbu_htf_14d_context(
                    daily_by_symbol[sym],
                    now=now,
                    peak_price_48h=ev.peak_price,
                    close_now=quote.last,
                )
                if p14 is not None:
                    ev = replace(ev, htf_pump_14d_pct=p14, htf_dd_14d_pct=dd14, htf_pos_14d=pos14)
            if not ev.qualified:
                rejection_counts[ev.reason] += 1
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

            if len(active_after) >= self.policy.max_active_watches:
                rejection_counts["capacity_full"] += 1
                continue
            prior_cycles = int(prior_staging.get(sym, {}).get("cycles_staged", 0))
            new_ep = create_pbu_episode(
                symbol=sym,
                base_asset=inst.base_asset,
                evaluation=ev,
                now=now,
                policy=self.policy,
                prior_staging_cycles=prior_cycles,
                evidence_observed_at=evidence_observed_at,
            )
            if rebound_capture:
                new_ep = replace(
                    new_ep, rebound_evidence=capture_rebound_evidence(
                        ev.rel_ret_6h_vs_btc, bars, btc_raw or (), now,
                    ),
                )
            updated_episodes.append(new_ep)
            active_after.append(new_ep)
            active_symbols_after.add(sym)
            active_bases_after.add(inst.base_asset)
            latest_enrolled[sym] = now
            enrolled_this_cycle += 1
            enrolled_symbols.append(sym)
            enrolled_by_track[new_ep.track.value] += 1
            enrolled_by_tier[new_ep.conviction_tier] += 1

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
            "universe_instruments": len(instruments),
            "fresh_quotes": len(quotes_by_symbol),
            "market_breadth_24h_pct": (
                float(market_breadth_24h_pct) if market_breadth_24h_pct is not None else None
            ),
            "btc_ret_6h_pct": (
                round(float(btc_ret_6h_pct), 2) if btc_ret_6h_pct is not None else None
            ),
            "handoff_symbols_count": len(handoff_symbols),
            "collapsed_handoff_count": collapsed_handoff_count,
            "persisted_staging_pinned_count": len(staged_exhaustion_symbols),
            "stage0_selected": len(selected),
            "evaluated_new": evaluated_new,
            "enrolled_count": enrolled_this_cycle,
            "enrolled_by_track": dict(sorted(enrolled_by_track.items())),
            "enrolled_by_tier": dict(sorted(enrolled_by_tier.items())),
            "resolved_count": resolved_this_cycle,
            "active_count": len(active_after),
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
        await asyncio.to_thread(
            self.store.save_cycle,
            cycle_summary,
            updated_episodes,
            staged_candidates=staging_candidates,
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

    def snapshot(self, *, limit: int = 100) -> dict[str, Any]:
        # Include active episodes independently of terminal-history pagination.
        active_eps = self.store.active_episodes()
        recent_eps = self.store.list_episodes(limit=limit)
        seen: set[str] = {ep.episode_id for ep in active_eps}
        combined: list[PbuWatchEpisode] = list(active_eps)
        for ep in recent_eps:
            if ep.episode_id not in seen:
                combined.append(ep)
                seen.add(ep.episode_id)
        now = datetime.now(UTC)
        active = [self._decorate_episode(ep, now) for ep in active_eps]
        resolved = [
            self._decorate_episode(ep, now)
            for ep in combined if ep.state is not PbuWatchState.WATCHING
        ]
        latest = self.store.latest_cycle()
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
        persisted_staging = list(self.store.recent_staging_records(max_age_hours=24).values())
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
