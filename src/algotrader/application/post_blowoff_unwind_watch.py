"""Bounded Shadow 3-Track Post-Gainer -> PBU Watch Service (isolated from live radar/longs)."""

from __future__ import annotations

import asyncio
import threading
from collections import Counter
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from algotrader.config import Settings
from algotrader.domain.models import Candle, Instrument, Quote
from algotrader.domain.ports import MarketDataPort
from algotrader.domain.post_blowoff_unwind_watch import (
    PbuFunnelStage,
    PbuWatchEpisode,
    PbuWatchPolicy,
    PbuWatchState,
    advance_pbu_episode,
    compute_market_breadth_24h_pct,
    create_pbu_episode,
    evaluate_pbu_candidate,
    select_pbu_stage0_instruments,
    summarize_pbu_episodes,
)
from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore
from algotrader.infrastructure.top_gainer_short_watch import TopGainerShortWatchStore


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

    def _active_top_gainer_handoff_symbols(self) -> tuple[str, ...]:
        if self.top_gainer_store is None:
            return ()
        try:
            return tuple(ep.symbol for ep in self.top_gainer_store.active_episodes())
        except Exception:
            return ()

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
            return await self._run_cycle(market, now=now, cancel_event=cancel_event)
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
            dict[str, dict[str, Any]],
            dict[str, dict[str, Any]],
        ]:
            return (
                self.store.active_episodes(),
                self.store.latest_enrolled_by_symbol(),
                self._active_top_gainer_handoff_symbols(),
                self.store.recent_staging_records(now=now, max_age_hours=24),
                self.store.recent_staging_records(now=now, max_age_hours=6),
            )

        (
            active,
            latest_enrolled,
            handoff_symbols,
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

        # 1. Advance all active episodes first (never mutating frozen brackets).
        for ep in active:
            advanced = advance_pbu_episode(
                ep,
                now=now,
                quote=quotes_by_symbol.get(ep.symbol),
                closed_1h_bars=candles_by_symbol.get(ep.symbol, ()),
                policy=self.policy,
            )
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
        active = [ep.as_dict() for ep in active_eps]
        resolved = [ep.as_dict() for ep in combined if ep.state is not PbuWatchState.WATCHING]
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
            "funnel": {
                "early_watch": early_watch,
                "exhaustion_staging": staging,
                "confirmed_active": active,
                "resolved": resolved,
            },
        }
