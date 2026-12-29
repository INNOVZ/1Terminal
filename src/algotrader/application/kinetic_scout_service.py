"""Rate-bounded :06/:16/:31/:46 15-minute Kinetic Scout Service for ALFA v3.3.

Design & Binance Rate-Limit Guarantees:
1. Never overlaps the top-of-hour (:00..:05 and :58..:59) full 320-symbol sweep and never runs
   concurrently with `_scan_execution_lock`.
2. Scouts up to `48` symbols (`15m` klines `limit=96`, weight `1` per symbol) prioritizing
   staged `WATCHLIST` pre-ignition coils plus `scout_selection` `$500k+` activity movers.
3. Caps full Stage-1 + Stage-2 derivatives enrichment at `MAX_IGNITION_ENRICHMENTS = 6` symbols
   per quarter-hour tick. Base-path weight plus bounded stale-quote refreshes are
   metered separately; the existing client pacing still applies.
4. Fail-closed: degraded or timed-out derivatives leave `WATCHLIST` coils untouched (neither
   promoted to `ON_RADAR` nor falsely invalidated).
"""
from __future__ import annotations

import asyncio
import contextlib
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

from algotrader.application.auto_watchlist_service import AutoWatchlistService
from algotrader.application.crypto_screener import CryptoOpportunityScreener
from algotrader.application.scan_recording import (
    CallTape,
    MacroContextSource,
    RecordingMacroProvider,
    screening_configuration,
)
from algotrader.application.shadow_experiments_service import (
    T2_ENROLLMENT_KEY,
    ShadowExperimentsService,
)
from algotrader.config import Settings
from algotrader.domain.auto_watchlist import (
    AutoWatchEpisode,
    AutoWatchStatus,
    has_verified_g2_graduation,
)
from algotrader.domain.coil_graduation import (
    COIL_FAMILIES,
    EXTENDED_COIL_FAMILIES,
    MAX_ARMED_WATCH_EXTENSION_RATIO,
    RECOVERY_GRADUATION_FAMILIES,
    confirmed_coil_cross,
    confirmed_coil_cross_and_hold,
    graduate_staged_episode_futures,
    has_graduatable_trigger_room,
    is_graduation_label_compatible,
)
from algotrader.domain.crypto_screener_models import CryptoOpportunity, ScreenerMode, SetupLabel
from algotrader.domain.discovery_selection import scout_features, scout_selection
from algotrader.domain.g2_watchlist_attention import first_cross_probe_room
from algotrader.domain.kinetic_readiness import is_actionable_watchlist_coil
from algotrader.domain.models import (
    Candle,
    DerivativesSnapshot,
    Direction,
    Instrument,
    InstrumentId,
    Quote,
    Venue,
)
from algotrader.domain.ports import DerivativesDataPort, MarketDataPort
from algotrader.domain.radar_insights import radar_quote_snapshot, record_radar_publication
from algotrader.domain.scan_observations import ScanDecisionJournal
from algotrader.domain.scout_shadow_ranking import rank_staged_coils, relative_strength_persistence
from algotrader.domain.screener_policy import (
    publication_rejection_reasons,
    screening_policy_version_for,
)
from algotrader.domain.shadow_experiments import evaluate_momentum_emerging_g2_shadow
from algotrader.domain.spot_lead import SpotLeadEvidence, assess_spot_lead
from algotrader.infrastructure.scout_evidence import CAPTURE_KEY

SCOUT_MAX_SYMBOLS = 48
MAX_IGNITION_ENRICHMENTS = 6
SCOUT_LOCK_RETRY_SECONDS = 10
SCOUT_MAX_LOCK_RETRIES = 2
SCOUT_EARLY_WAKE_TOLERANCE_SECONDS = 0.1


def _closed_15m_btc_6h_return(
    btc_15m: Sequence[Candle],
    reference_at: datetime,
) -> Decimal | None:
    """Strictly closed-bar 6h BTC return (%) from 15m candles (zero lookahead)."""
    closed = sorted(
        (c for c in btc_15m if c.closed and c.closed_at <= reference_at),
        key=lambda c: c.opened_at,
    )
    if len(closed) < 25:
        return None
    c_now = closed[-1].close
    c_prev = closed[-25].close
    if not (c_now.is_finite() and c_prev.is_finite() and c_prev > Decimal("0")):
        return None
    return ((c_now - c_prev) / c_prev * Decimal("100")).quantize(Decimal("0.01"))


class _SubsetScoutMarket:
    """MarketDataPort wrapper restricting Stage-1/Stage-2 evaluation to `<= 6` ignited symbols + BTC."""

    def __init__(
        self,
        inner: MarketDataPort,
        selected: Sequence[Instrument],
        quotes_by_symbol: dict[str, Quote],
        candle_evidence: list[dict[str, Any]] | None = None,
        spot_market: MarketDataPort | None = None,
    ) -> None:
        self._inner = inner
        self._selected = tuple(selected)
        self._quotes_by_symbol = quotes_by_symbol
        self._candle_evidence = candle_evidence
        self._spot_market = spot_market
        self.venue: Venue = getattr(inner, "venue", Venue.BINANCE_USDM)

    async def instruments(self) -> Sequence[Instrument]:
        return self._selected

    async def quotes(self, instruments: Sequence[Instrument]) -> Sequence[Quote]:
        return [
            self._quotes_by_symbol[inst.id.symbol]
            for inst in instruments
            if inst.id.symbol in self._quotes_by_symbol
        ]

    async def candles(self, instrument: Instrument, interval: str, limit: int) -> Sequence[Candle]:
        bars = await self._inner.candles(instrument, interval, limit)
        if self._candle_evidence is not None:
            self._candle_evidence.append({
                "symbol": instrument.id.symbol, "interval": interval, "limit": limit, "bars": bars,
            })
        return bars

    async def spot_candles(self, instrument: Instrument, interval: str, limit: int) -> Sequence[Candle]:
        if self._spot_market is not None:
            try:
                bars = await asyncio.wait_for(
                    self._spot_market.candles(instrument, interval, limit), timeout=3.5
                )
                return tuple(b for b in bars if isinstance(b, Candle)) if isinstance(bars, Sequence) else ()
            except Exception:
                return ()
        fn = getattr(self._inner, "spot_candles", None)
        if not callable(fn):
            return ()
        try:
            bars = await fn(instrument, interval, limit)
            return tuple(b for b in bars if isinstance(b, Candle)) if isinstance(bars, Sequence) else ()
        except Exception:
            return ()


class _ScoutDerivatives:
    """Retain the same Stage-2 snapshots for the frozen-bracket check."""

    def __init__(self, source: DerivativesDataPort) -> None:
        self._source = source
        self.snapshots: dict[InstrumentId, DerivativesSnapshot] = {}

    async def derivatives_snapshot(self, instrument: Instrument) -> DerivativesSnapshot:
        snapshot = await self._source.derivatives_snapshot(instrument)
        self.snapshots[instrument.id] = snapshot
        return snapshot

    async def smart_money_positioning(self, instrument: Instrument) -> Any:
        fn = getattr(self._source, "smart_money_positioning", None)
        if not callable(fn):
            return None
        try:
            return await fn(instrument)
        except Exception:
            return None


class KineticScoutService:
    """Quarter-hour kinetic breakout promoter for Watchlist coils and emerging movers."""

    def __init__(
        self,
        *,
        settings: Settings,
        market: MarketDataPort,
        derivatives: DerivativesDataPort | None,
        macro_provider: MacroContextSource | None,
        auto_watchlist: AutoWatchlistService,
        scan_lock: asyncio.Lock,
        on_promoted: Callable[[list[dict[str, Any]], datetime, str], Awaitable[None]] | None = None,
        publish: Callable[
            [list[dict[str, Any]], datetime, str], Awaitable[tuple[list[dict[str, Any]], dict[str, int]]]
        ] | None = None,
        spot_market: MarketDataPort | None = None,
        clock: Callable[[], datetime] | None = None,
        shadow_experiments: ShadowExperimentsService | None = None,
    ) -> None:
        self._settings = settings
        self._market = market
        self._derivatives = derivatives
        self._macro_provider = macro_provider
        self._auto_watchlist = auto_watchlist
        self._scan_lock = scan_lock
        self._on_promoted = on_promoted
        self._publish = publish
        self._seen_at: dict[str, datetime] = {}
        self._spot_market = spot_market
        self._spot_instruments: dict[str, Instrument] = {}
        self._spot_registry_at: datetime | None = None
        self._clock = clock
        self._last_started_slot: datetime | None = None
        self._shadow_experiments = shadow_experiments
        self.watchlist_quotes: dict[str, Quote] = {}

    def _live_now(self) -> datetime:
        return self._clock().astimezone(UTC) if self._clock is not None else datetime.now(UTC)

    async def run_scheduled_tick(self, *, scheduled_at: datetime) -> dict[str, Any]:
        """Retry a busy scan lock without running a different candle or repeating market requests."""
        scheduled_at = scheduled_at.astimezone(UTC)
        hour = scheduled_at.replace(minute=0, second=0, microsecond=0)
        next_close = hour + timedelta(minutes=15 * (scheduled_at.minute // 15 + 1))
        cutoff = min(next_close, hour + timedelta(minutes=58))
        lead = (scheduled_at - self._live_now()).total_seconds()
        if 0 < lead <= SCOUT_EARLY_WAKE_TOLERANCE_SECONDS:
            await asyncio.sleep(max(0.001, lead))
        for attempt in range(SCOUT_MAX_LOCK_RETRIES + 1):
            now = self._live_now()
            outside_window = not scheduled_at <= now < cutoff
            already_started = self._last_started_slot is not None and scheduled_at <= self._last_started_slot
            if outside_window or already_started:
                return {
                    "status": (
                        "skipped_scheduled_candle_window" if outside_window else "skipped_duplicate_scheduled_slot"
                    ),
                    "at": now.isoformat(),
                    "scheduled_at": scheduled_at.isoformat(),
                    "lock_retries": attempt,
                    "estimated_fapi_weight": 0,
                    "futures_data_calls": 0,
                    "promoted_count": 0,
                }
            if not self._scan_lock.locked():
                # No await between claiming this slot and entering the scan lock.
                self._last_started_slot = scheduled_at
            result = await self.run_quarter_hour_tick(now=now)
            if (
                result["status"] != "skipped_scan_lock_busy"
                or attempt == SCOUT_MAX_LOCK_RETRIES
                or now + timedelta(seconds=SCOUT_LOCK_RETRY_SECONDS) >= cutoff
            ):
                return {**result, "scheduled_at": scheduled_at.isoformat(), "lock_retries": attempt}
            await asyncio.sleep(SCOUT_LOCK_RETRY_SECONDS)
        raise AssertionError("scheduled scout retry loop must return a receipt")

    async def _evaluate_first_cross_shadow(
        self, instrument: Instrument, btc: Instrument, episode: AutoWatchEpisode,
        bars: Sequence[Candle], quotes: dict[str, Quote], top10: frozenset[str],
    ) -> dict[str, Any]:
        assert self._derivatives is not None
        local_quotes = dict(quotes)
        with contextlib.suppress(Exception):
            fresh_books = await asyncio.wait_for(
                self._market.quotes([btc, instrument]), timeout=1.5
            )
            for q in fresh_books:
                if q.is_valid_book:
                    local_quotes[q.instrument_id.symbol] = q
        at = self._live_now()
        snapshots = _ScoutDerivatives(self._derivatives)
        journal = ScanDecisionJournal(defer_serialization=True)
        settings = self._settings.model_copy(update={
            "kinetic_ignition_v33_enabled": True,
            "excluded_base_assets": tuple(sorted(set(self._settings.excluded_base_assets) | {"BTC"})),
        })
        async def decision_clock(_instrument: Instrument | None) -> datetime:
            return self._live_now()

        screener = CryptoOpportunityScreener(
            settings, self._macro_provider, evaluated_at=at, feature_contract="discovery_v2",
            recovery_clock=decision_clock, journal=journal,
            coil_trigger_context={instrument.id.symbol: (bars, None, episode.trigger_price)}
            if episode.trigger_price is not None else {},
        )
        opportunities = await screener.screen(
            _SubsetScoutMarket(
                self._market,
                [btc, instrument],
                local_quotes,
                spot_market=self._spot_market,
            ),
            derivatives_port=snapshots, mode=ScreenerMode.ALL, target_direction=Direction.LONG,
            max_symbols=2, enforce_quality=True, top_gainer_symbols=top10,
        )
        current = next((o for o in opportunities if o.instrument.id == instrument.id
                        and o.publication_lane == "WATCHLIST_COIL"), None)
        quote = local_quotes[instrument.id.symbol]
        derivatives = snapshots.snapshots.get(instrument.id)
        observed = self._live_now()
        payload: dict[str, Any] = {
            "publication_enabled": False,
            "zero_live_admission_impact": True,
            "source_path": "spare_slot_probe",
            "in_top_ignited": False,
            "status": "no_fresh_staged_setup",
            "ask": str(quote.ask), "bid": str(quote.bid),
            "book_observed_at": (quote.book_observed_at or quote.observed_at).isoformat(),
            "decision_at": observed.isoformat(), "trigger": str(episode.trigger_price),
            "stage2_derivatives_attempted": len(snapshots.snapshots),
            "stage2_quote_refresh_requests": screener.scan_counts.get("stage2_quote_refresh_requests", 0),
            "target_1": str(episode.target_1), "target_2": str(episode.target_2),
            "derivatives_observed_at": derivatives.observed_at.isoformat() if derivatives else None,
            "decision_reasons": [(r["stage"], r["reason"]) for r in journal.events
                                 if r["symbol"] == instrument.id.symbol],
        }
        if current is None or current.evaluated_at < at:
            return payload
        payload["fresh_checklist"] = [[label, passed] for label, passed, _ in current.checklist]
        opportunity = graduate_staged_episode_futures(
            episode, current, quote, bars, derivatives, now=observed, top_gainer_symbols=top10,
            include_recovery_family=self._settings.coil_trigger_15m_recovery_graduation_enabled,
            require_hold=False, use_ask=True,
        )
        payload["status"] = "graduation_rejected"
        if opportunity is not None:
            reasons = publication_rejection_reasons(
                opportunity, quote=quote, reference_at=observed, top_gainer_symbols=top10,
            )
            payload.update(
                status="publication_rejected" if reasons else "qualified",
                publication_rejections=list(reasons),
                stop=str(opportunity.suggested_stop),
                graduation=(opportunity.coil_graduation_evidence.as_dict()
                            if opportunity.coil_graduation_evidence else None),
            )
        return payload

    def _evaluate_reused_first_cross_shadow(
        self,
        *,
        episode: AutoWatchEpisode,
        current: CryptoOpportunity | None,
        quote: Quote | None,
        bars: Sequence[Candle],
        derivatives: DerivativesSnapshot | None,
        decision_at: datetime,
        observed_at: datetime,
        top10: frozenset[str],
        decision_reasons: Sequence[tuple[str, str]] = (),
    ) -> dict[str, Any]:
        """Pure in-memory 1-bar G2 shadow evaluation reusing already-enriched top_ignited evidence."""
        payload: dict[str, Any] = {
            "publication_enabled": False,
            "zero_live_admission_impact": True,
            "source_path": "reused_top_ignited",
            "in_top_ignited": True,
            "status": "missing_quote" if quote is None else "no_fresh_staged_setup",
            "ask": str(quote.ask) if quote is not None else None,
            "bid": str(quote.bid) if quote is not None else None,
            "book_observed_at": (
                (quote.book_observed_at or quote.observed_at).isoformat()
                if quote is not None
                else None
            ),
            "decision_at": observed_at.isoformat(),
            "trigger": str(episode.trigger_price),
            "stage2_derivatives_attempted": 0,
            "stage2_quote_refresh_requests": 0,
            "target_1": str(episode.target_1),
            "target_2": str(episode.target_2),
            "derivatives_observed_at": (
                derivatives.observed_at.isoformat() if derivatives is not None else None
            ),
            "decision_reasons": list(decision_reasons),
        }
        if quote is None or current is None or current.evaluated_at < decision_at:
            return payload
        payload["fresh_checklist"] = [[label, passed] for label, passed, _ in current.checklist]
        opportunity = graduate_staged_episode_futures(
            episode,
            current,
            quote,
            bars,
            derivatives,
            now=observed_at,
            top_gainer_symbols=top10,
            include_recovery_family=self._settings.coil_trigger_15m_recovery_graduation_enabled,
            require_hold=False,
            use_ask=True,
        )
        payload["status"] = "graduation_rejected"
        if opportunity is not None:
            reasons = publication_rejection_reasons(
                opportunity,
                quote=quote,
                reference_at=observed_at,
                top_gainer_symbols=top10,
            )
            payload.update(
                status="publication_rejected" if reasons else "qualified",
                publication_rejections=list(reasons),
                stop=str(opportunity.suggested_stop),
                graduation=(
                    opportunity.coil_graduation_evidence.as_dict()
                    if opportunity.coil_graduation_evidence
                    else None
                ),
            )
        return payload

    async def run_quarter_hour_tick(self, *, now: datetime | None = None) -> dict[str, Any]:
        ref_now = (now or self._live_now()).astimezone(UTC)
        if ref_now.minute < 6 or ref_now.minute >= 58:
            return {
                "status": "skipped_hourly_window",
                "at": ref_now.isoformat(),
                "estimated_fapi_weight": 0,
                "futures_data_calls": 0,
                "promoted_count": 0,
            }
        if self._scan_lock.locked():
            return {
                "status": "skipped_scan_lock_busy",
                "at": ref_now.isoformat(),
                "estimated_fapi_weight": 0,
                "futures_data_calls": 0,
                "promoted_count": 0,
            }

        deadline = asyncio.get_running_loop().time() + 20.0
        shadow_ret24: dict[str, Decimal] = {}
        pending_shadow_receipts: list[dict[str, Any]] = []
        captured_bars_for_t2_grading: dict[str, Sequence[Candle]] = {}
        capture_h1 = self._settings.scout_h1_evidence_capture_enabled
        prefilter_books: dict[str, Quote] = {}
        scout_features_by_symbol: dict[str, Any] = {}
        deep_candles: list[dict[str, Any]] = []
        deep_evidence: dict[str, Any] | None = None
        graduation_checks: dict[str, Any] = {}
        reused_first_cross_inputs: list[
            tuple[
                AutoWatchEpisode,
                CryptoOpportunity | None,
                Quote | None,
                Sequence[Candle],
                DerivativesSnapshot | None,
                datetime,
                datetime,
                frozenset[str],
                list[tuple[str, str]],
                str,
            ]
        ] = []
        tick_result: dict[str, Any]
        async with self._scan_lock:
            all_insts = await asyncio.wait_for(self._market.instruments(), timeout=6.0)
            trading_insts = [i for i in all_insts if i.trading]
            if not trading_insts:
                return {
                    "status": "no_instruments",
                    "at": ref_now.isoformat(),
                    "estimated_fapi_weight": 1,
                    "futures_data_calls": 0,
                    "promoted_count": 0,
                }

            inst_by_sym = {i.id.symbol: i for i in trading_insts}
            btc_inst = inst_by_sym.get("BTCUSDT") or next(
                (i for i in trading_insts if i.base_asset == "BTC"),
                None,
            )

            quotes_raw = await asyncio.wait_for(self._market.quotes(trading_insts), timeout=6.0)
            quotes_by_sym = {q.instrument_id.symbol: q for q in quotes_raw}
            est_weight = 56  # exchangeInfo (1) + bulk quotes (55)
            futures_data_calls = 0

            if btc_inst is None:
                return {
                    "status": "missing_btc_benchmark",
                    "at": ref_now.isoformat(),
                    "estimated_fapi_weight": est_weight,
                    "futures_data_calls": 0,
                    "promoted_count": 0,
                }

            btc_raw = await asyncio.wait_for(self._market.candles(btc_inst, "15m", 97), timeout=6.0)
            btc_15m = [c for c in btc_raw if c.closed and c.closed_at <= ref_now][-96:]
            est_weight += 1

            # 1. Reserve priority for eligible, unique long episodes before filling with movers.
            blocked = self._auto_watchlist.blocked_from_radar_symbols(now=ref_now, cooldown_hours=12.0)
            episodes = self._auto_watchlist.list_episodes(days=3, now=ref_now)
            families = COIL_FAMILIES
            if self._settings.coil_trigger_15m_futures_hold_enabled:
                families = (
                    RECOVERY_GRADUATION_FAMILIES
                    if self._settings.coil_trigger_15m_recovery_graduation_enabled
                    else EXTENDED_COIL_FAMILIES
                )
            family_names = {family.value for family in families}
            coil_triggers: dict[str, Decimal] = {}
            coil_episodes: dict[str, AutoWatchEpisode] = {}
            shadow_me_episodes: dict[str, AutoWatchEpisode] = {}
            for ep in episodes:
                if (
                    ep.status is AutoWatchStatus.WATCHLIST
                    and ep.direction == "long"
                    and ep.setup_label == SetupLabel.MOMENTUM_EMERGING_LONG.value
                    and ep.published_at <= ref_now < ep.expires_at
                    and ep.graduation_count == 0
                    and ep.symbol in inst_by_sym
                    and ep.symbol != btc_inst.id.symbol
                    and ep.symbol not in shadow_me_episodes
                    and ep.trigger_price is not None
                    and ep.trigger_price.is_finite()
                    and ep.trigger_price > 0
                ):
                    shadow_me_episodes[ep.symbol] = ep
                if (
                    ep.status is not AutoWatchStatus.WATCHLIST
                    or ep.direction != "long"
                    or not ep.published_at <= ref_now < ep.expires_at
                    or ep.graduation_count >= 1
                    or ep.setup_label not in family_names
                    or ep.symbol not in inst_by_sym
                    or ep.symbol == btc_inst.id.symbol
                    or ep.symbol in coil_episodes
                    or ep.trigger_price is None
                    or not ep.trigger_price.is_finite()
                    or ep.trigger_price <= 0
                ):
                    continue
                if not has_graduatable_trigger_room(
                    ep.trigger_price,
                    ep.target_1,
                    ep.target_2,
                    require_target_2=ep.target_2 is not None,
                ):
                    continue
                q_sym = quotes_by_sym.get(ep.symbol)
                if q_sym is not None and q_sym.last > ep.trigger_price * MAX_ARMED_WATCH_EXTENSION_RATIO:
                    continue
                if (
                    ep.execution_mode == "CEILING_BREAKOUT"
                    and not ep.was_promoted_to_watchlist
                    and not ep.breakout_touched
                    and q_sym is not None
                    and q_sym.last > Decimal("0")
                    and (ep.trigger_price - q_sym.last) / q_sym.last > Decimal("0.030")
                ):
                    continue
                if ep.was_promoted_to_watchlist:
                    if q_sym is None or q_sym.last < ep.trigger_price * Decimal("0.990"):
                        continue
                elif (ep.symbol, ep.direction) in blocked:
                    continue
                coil_triggers[ep.symbol] = ep.trigger_price
                coil_episodes[ep.symbol] = ep
            self.watchlist_quotes = {
                ep.episode_id: quotes_by_sym[sym]
                for sym, ep in coil_episodes.items() if sym in quotes_by_sym
            }
            unseen = datetime.min.replace(tzinfo=UTC)
            coil_symbols = sorted(coil_episodes, key=lambda symbol: (self._seen_at.get(symbol, unseen), symbol))
            chosen_insts = [inst_by_sym[sym] for sym in coil_symbols[:SCOUT_MAX_SYMBOLS]]
            seen_ids = {btc_inst.id.symbol, *(inst.id.symbol for inst in chosen_insts)}

            rem_scouts = SCOUT_MAX_SYMBOLS - len(chosen_insts)
            if rem_scouts > 0:
                pool = [
                    i
                    for i in trading_insts
                    if i.id.symbol not in seen_ids
                    and (i.id.symbol, "long") not in blocked
                ]
                extra = scout_selection(pool, quotes_by_sym, self._seen_at, ref_now, limit=rem_scouts)
                for inst in extra:
                    seen_ids.add(inst.id.symbol)
                    chosen_insts.append(inst)

            if capture_h1:
                prefilter_books = {
                    inst.id.symbol: quotes_by_sym[inst.id.symbol]
                    for inst in (btc_inst, *chosen_insts) if inst.id.symbol in quotes_by_sym
                }

            # 2. Fetch 97 x 15m candles (weight = 1 per symbol since limit < 100) and slice 96 closed bars
            sem_15m = asyncio.Semaphore(10)
            ignited_candidates: list[tuple[Decimal, Decimal, Instrument]] = []
            trigger_bars: dict[str, Sequence[Candle]] = {}
            checked_bars_15m: dict[str, Sequence[Candle]] = {}

            blocked_reasons: Counter[str] = Counter()

            async def _check_15m(inst: Instrument) -> None:
                nonlocal est_weight
                async with sem_15m:
                    try:
                        ep_for_sym = coil_episodes.get(inst.id.symbol)
                        # For staged coils older than 23h, fetch up to 200 x 15m bars (50h) so full
                        # contiguous post-staging barrier coverage exists (weight 2 vs 1 for <=99).
                        req_limit = 97
                        if ep_for_sym is not None and self._settings.coil_trigger_15m_shelf_stop_enabled:
                            age_bars = max(0, int((ref_now - ep_for_sym.published_at).total_seconds() // 900)) + 6
                            if age_bars > req_limit:
                                req_limit = min(200, age_bars)
                        raw_bars = await asyncio.wait_for(
                            self._market.candles(inst, "15m", req_limit), timeout=5.0
                        )
                        bars = [c for c in raw_bars if c.closed and c.closed_at <= ref_now][-req_limit:]
                        checked_bars_15m[inst.id.symbol] = bars
                        est_weight += 1 if req_limit < 100 else 2
                        self._seen_at[inst.id.symbol] = ref_now
                        feats = scout_features(bars[-96:], btc_15m, ref_now)
                        if capture_h1:
                            scout_features_by_symbol[inst.id.symbol] = feats
                        if not feats.get("available"):
                            blocked_reasons["unavailable_15m_features"] += 1
                            return
                        rel_6h = Decimal(str(feats["relative_6h_pp"]))
                        accel = Decimal(str(feats["turnover_acceleration"]))
                        ret24 = Decimal(str(feats["return_24h_pct"]))
                        if self._settings.scout_first_cross_shadow_enabled:
                            shadow_ret24[inst.id.symbol] = ret24
                        trigger = coil_triggers.get(inst.id.symbol)
                        futures_hold_on = self._settings.coil_trigger_15m_futures_hold_enabled
                        spot_cross_on = self._settings.coil_trigger_15m_enabled
                        crossed = bool(
                            trigger is not None
                            and (
                                (
                                    futures_hold_on
                                    and confirmed_coil_cross_and_hold(bars, trigger, now=ref_now)
                                )
                                or (
                                    not futures_hold_on
                                    and spot_cross_on
                                    and confirmed_coil_cross(bars, trigger, now=ref_now)
                                )
                            )
                        )
                        if crossed:
                            trigger_bars[inst.id.symbol] = bars
                        is_staged_coil = inst.id.symbol in coil_symbols
                        min_rel = Decimal("1.0") if is_staged_coil else Decimal("1.8")
                        min_acc = Decimal("1.35") if is_staged_coil else Decimal("1.55")
                        if (crossed or (rel_6h >= min_rel and accel >= min_acc)) and Decimal("-2.0") <= ret24 <= Decimal("18.0"):
                            ignited_candidates.append((rel_6h, accel, inst))
                    except Exception:
                        blocked_reasons["15m_evaluation_error"] += 1

            await asyncio.gather(*(_check_15m(i) for i in chosen_insts))
            ignited_candidates.sort(key=lambda item: (item[2].id.symbol not in trigger_bars, -item[0], -item[1], item[2].id.symbol))
            top_ignited = [inst for _, _, inst in ignited_candidates[:MAX_IGNITION_ENRICHMENTS]]
            spot_weight = 0
            trigger_context: dict[str, tuple[Sequence[Candle], SpotLeadEvidence | None, Decimal]] = {}
            futures_hold_on = self._settings.coil_trigger_15m_futures_hold_enabled
            if futures_hold_on and top_ignited:
                for inst in top_ignited:
                    if inst.id.symbol in trigger_bars:
                        trigger_context[inst.id.symbol] = (
                            trigger_bars[inst.id.symbol],
                            None,
                            coil_triggers[inst.id.symbol],
                        )
            if (self._settings.coil_trigger_15m_enabled or futures_hold_on) and self._spot_market is not None and top_ignited:
                spot_market = self._spot_market
                if self._spot_registry_at is None or ref_now-self._spot_registry_at >= timedelta(hours=1):
                    # Public Spot exchangeInfo; no alias guessing for scaled/futures-only contracts.
                    with contextlib.suppress(Exception):
                        spot_weight += 20
                        spot_insts = await asyncio.wait_for(spot_market.instruments(), timeout=6)
                        self._spot_instruments = {i.id.symbol:i for i in spot_insts if i.trading}
                        self._spot_registry_at = ref_now
                async def spot_context(inst: Instrument) -> None:
                    nonlocal spot_weight
                    if inst.id.symbol not in trigger_bars:
                        return
                    spot_inst = self._spot_instruments.get(inst.id.symbol)
                    if (spot_inst is None or spot_inst.base_asset != inst.base_asset
                            or spot_inst.quote_asset != inst.quote_asset):
                        return
                    with contextlib.suppress(Exception):
                        spot_weight += 2
                        raw = await asyncio.wait_for(spot_market.candles(spot_inst,"15m",97),timeout=5)
                        # Deliberately exclude the still-open bar; its future closing time is not evidence.
                        evidence = assess_spot_lead([b for b in raw if b.closed],trigger_bars[inst.id.symbol],now=ref_now)
                        if evidence.supportive:
                            trigger_context[inst.id.symbol] = (trigger_bars[inst.id.symbol],evidence,coil_triggers[inst.id.symbol])
                await asyncio.gather(*(spot_context(i) for i in top_ignited))

            captured_bars_for_t2_grading = dict(checked_bars_15m)
            if not top_ignited or self._derivatives is None:
                if top_ignited:
                    blocked_reasons["derivatives_port_unavailable"] += len(top_ignited)
                if self._shadow_experiments is not None:
                    me_in_top_early = [inst for inst in top_ignited if inst.id.symbol in shadow_me_episodes]
                    zero_scan_id = f"scout-{uuid4()}"
                    pending_shadow_receipts.append(
                        {
                            "experiment": "momentum_emerging_g2_coverage",
                            "episode_id": "tick_coverage",
                            "scan_id": zero_scan_id,
                            "symbol": "*",
                            "origin_lane": "WATCHLIST_COIL",
                            "setup_label": SetupLabel.MOMENTUM_EMERGING_LONG.value,
                            "payload": {
                                "publication_enabled": False,
                                "me_watchlist_eligible": len(shadow_me_episodes),
                                "me_in_top_ignited": len(me_in_top_early),
                                "me_evaluated": 0,
                            },
                            "recorded_at": ref_now,
                        }
                    )
                tick_result = {
                    "status": "ok",
                    "at": ref_now.isoformat(),
                    "scouted_count": len(chosen_insts),
                    "ignited_count": len(top_ignited),
                    "confirmed_crosses": len(trigger_bars),
                    "promoted_count": 0,
                    "estimated_fapi_weight": est_weight,
                    "futures_data_calls": futures_data_calls,
                    "estimated_spot_weight": spot_weight,
                    "confirmed_trigger_contexts": len(trigger_context),
                    "blocked_reasons": dict(blocked_reasons),
                    "coil_capacity_deferred": max(0,len(coil_symbols)-SCOUT_MAX_SYMBOLS),
                }
                if capture_h1:
                    tick_result["scan_id"] = f"scout-{uuid4()}"
            else:
                # 3. Evaluate ONLY the <= 6 ignited symbols + BTC through full 5/5 Stage-1 + Stage-2 Screener
                subset_insts = [btc_inst, *top_ignited]
                decision_now = ref_now
                refreshed: Sequence[Quote] = ()
                if self._settings.coil_trigger_15m_enabled or self._settings.coil_trigger_15m_futures_hold_enabled:
                    # The 48-symbol prefilter may take time; re-check public quotes for the bounded deep pool.
                    est_weight += 55
                    refreshed = await asyncio.wait_for(self._market.quotes(subset_insts),timeout=6)
                    quotes_by_sym.update({q.instrument_id.symbol:q for q in refreshed})
                    decision_now = self._live_now()
                subset_market = _SubsetScoutMarket(
                    self._market,
                    subset_insts,
                    quotes_by_sym,
                    deep_candles if capture_h1 else None,
                    spot_market=self._spot_market,
                )
                v33_settings = self._settings.model_copy(update={
                    "kinetic_ignition_v33_enabled": True,
                    # BTC is fetched as a benchmark, never an extra seventh deep candidate.
                    "excluded_base_assets": tuple(sorted(set(self._settings.excluded_base_assets) | {"BTC"})),
                })
                async def decision_clock(_instrument: Instrument | None) -> datetime:
                    return self._live_now()

                journal = ScanDecisionJournal(defer_serialization=True) if capture_h1 else None
                macro_tape = CallTape() if capture_h1 and self._macro_provider is not None else None
                macro_provider = self._macro_provider
                if macro_tape is not None and macro_provider is not None:
                    macro_provider = RecordingMacroProvider(macro_provider, macro_tape)
                screener = CryptoOpportunityScreener(
                    v33_settings,
                    macro_provider,
                    evaluated_at=decision_now,
                    feature_contract="discovery_v2",
                    coil_trigger_context=trigger_context,
                    recovery_clock=decision_clock,
                    journal=journal,
                )
                ranked_24h = sorted(
                    (
                        (q.price_change_pct_24h, s)
                        for s, q in quotes_by_sym.items()
                        if q.price_change_pct_24h is not None and q.quote_volume_24h >= Decimal("500000")
                    ),
                    reverse=True,
                )
                live_top10 = frozenset(s for chg, s in ranked_24h[:10] if chg is not None and chg >= Decimal("10.0"))

                current_derivatives = _ScoutDerivatives(self._derivatives)
                opps = await screener.screen(
                    subset_market,
                    derivatives_port=current_derivatives,
                    mode=ScreenerMode.ALL,
                    target_direction=Direction.LONG,
                    max_symbols=len(subset_insts),
                    enforce_quality=True,
                    top_gainer_symbols=live_top10,
                )
                s2_cnt = int(screener.scan_counts.get("stage2_derivatives_attempted", len(top_ignited)))
                est_weight += len(top_ignited) * 5 + 2 + s2_cnt * 4
                est_weight += int(screener.scan_counts.get("stage2_quote_refresh_requests",0)) * 55
                futures_data_calls += s2_cnt * 2

                promoted_dicts: list[dict[str, Any]] = []
                promoted_symbols_set: set[str] = set()
                policy_version = screening_policy_version_for(self._settings)
                scan_id = f"scout-{uuid4()}"
                published_at = (
                    self._live_now()
                    if (
                        self._settings.coil_trigger_15m_enabled
                        or self._settings.coil_trigger_15m_futures_hold_enabled
                    )
                    else ref_now
                )
                eligible_opps = list(opps)
                current_staged = {
                    o.instrument.id: o for o in opps if o.publication_lane == "WATCHLIST_COIL"
                }
                already_radar = {
                    o.instrument.id.symbol
                    for o in eligible_opps
                    if o.publication_lane == "ON_RADAR"
                }
                if (
                    self._settings.coil_trigger_15m_futures_hold_enabled
                    and self._settings.coil_trigger_15m_shelf_stop_enabled
                    and trigger_context
                ):
                    for inst in top_ignited:
                        sym = inst.id.symbol
                        if sym in already_radar or sym not in trigger_context or sym not in coil_episodes:
                            continue
                        current = current_staged.get(inst.id)
                        if (
                            current is None
                            or current.evaluated_at.tzinfo is None
                            or current.evaluated_at < decision_now
                            or current.direction is not Direction.LONG
                            or not is_graduation_label_compatible(
                                coil_episodes[sym].setup_label, current.setup_label
                            )
                            or len(current.checklist) != 5
                            or not all(item[1] is True for item in current.checklist)
                        ):
                            blocked_reasons["current_graduation_gates_unverified"] += 1
                            continue
                        q_cur = quotes_by_sym.get(sym)
                        if q_cur is None:
                            blocked_reasons["missing_quote"] += 1
                            continue
                        bars_15m, spot_ev, _trig = trigger_context[sym]
                        deriv_cur = current_derivatives.snapshots.get(inst.id)
                        grad_now = self._live_now()
                        grad_opp = graduate_staged_episode_futures(
                            coil_episodes[sym],
                            current,
                            q_cur,
                            bars_15m,
                            deriv_cur,
                            now=grad_now,
                            evidence=spot_ev,
                            top_gainer_symbols=live_top10,
                            use_breakout_shelf_stop=True,
                            include_recovery_family=self._settings.coil_trigger_15m_recovery_graduation_enabled,
                        )
                        if capture_h1:
                            graduation_checks[sym] = {
                                "at": grad_now, "book": q_cur,
                                "spot_evidence": spot_ev.as_dict() if spot_ev is not None else None,
                                "result": "rejected" if grad_opp is None else "graduated_before_publication",
                            }
                        if grad_opp is None:
                            if not q_cur.is_fresh_at(grad_now, max_age_seconds=60):
                                blocked_reasons["stale_quote"] += 1
                            elif deriv_cur is None or not deriv_cur.is_fresh_at(grad_now):
                                blocked_reasons["derivatives_missing_or_stale"] += 1
                            else:
                                blocked_reasons["staged_graduation_rejected"] += 1
                            continue
                        rej = publication_rejection_reasons(
                            grad_opp,
                            top_gainer_symbols=live_top10,
                            quote=q_cur,
                            reference_at=grad_now,
                        )
                        if capture_h1:
                            graduation_checks[sym]["publication_rejections"] = rej
                        if not rej:
                            published_at = max(published_at, grad_now)
                            eligible_opps.append(grad_opp)
                            already_radar.add(sym)
                        else:
                            blocked_reasons.update(rej)

                if self._settings.coil_trigger_15m_futures_hold_enabled and current_staged:
                    active_long_symbols = {
                        ep.symbol
                        for ep in episodes
                        if ep.direction == "long"
                        and ep.status in (AutoWatchStatus.ON_RADAR, AutoWatchStatus.WATCHLIST)
                        and ep.published_at <= ref_now < ep.expires_at
                    }
                    for inst in top_ignited:
                        sym = inst.id.symbol
                        if (
                            sym in already_radar
                            or sym in coil_episodes
                            or sym in active_long_symbols
                            or (sym, "long") in blocked
                        ):
                            continue
                        staged_cand = current_staged.get(inst.id)
                        if (
                            staged_cand is None
                            or staged_cand.direction is not Direction.LONG
                            or staged_cand.setup_label.value not in family_names
                            or len(staged_cand.checklist) != 5
                            or not all(item[1] is True for item in staged_cand.checklist)
                            or staged_cand.breakout_trigger is None
                            or len(staged_cand.suggested_targets) < 2
                            or not has_graduatable_trigger_room(
                                staged_cand.breakout_trigger,
                                staged_cand.suggested_targets[0],
                                staged_cand.suggested_targets[1],
                            )
                        ):
                            continue
                        deriv_cur = current_derivatives.snapshots.get(inst.id)
                        if (
                            deriv_cur is None
                            or deriv_cur.degraded_telemetry
                            or not deriv_cur.is_fresh_at(decision_now)
                        ):
                            continue
                        q_cur = quotes_by_sym.get(sym)
                        if (
                            q_cur is None
                            or not q_cur.is_valid_book
                            or not q_cur.is_fresh_at(decision_now, max_age_seconds=60)
                            or q_cur.mid > staged_cand.breakout_trigger * Decimal("1.005")
                        ):
                            continue
                        if publication_rejection_reasons(
                            staged_cand,
                            top_gainer_symbols=live_top10,
                            quote=q_cur,
                            reference_at=decision_now,
                        ):
                            continue
                        cand_dict = dict(staged_cand.as_dict())
                        cand_dict["policy_version"] = policy_version
                        if not is_actionable_watchlist_coil(cand_dict):
                            continue
                        await asyncio.to_thread(
                            self._auto_watchlist.enroll_pre_ignition_coil,
                            cand_dict,
                            published_at=published_at,
                            scan_id=scan_id,
                        )
                        active_long_symbols.add(sym)

                if self._shadow_experiments is not None:
                    me_in_top_ignited = [inst for inst in top_ignited if inst.id.symbol in shadow_me_episodes]
                    me_candidates = [inst for inst in me_in_top_ignited if inst.id.symbol not in already_radar]
                    coverage = {
                        "me_watchlist_eligible": len(shadow_me_episodes),
                        "me_in_top_ignited": len(me_in_top_ignited),
                        "me_evaluated": len(me_candidates),
                    }
                    # Store exactly ONE coverage record per Scout tick (including 0-evaluation ticks)
                    # so summary ratios never double-count per-candidate receipts.
                    pending_shadow_receipts.append(
                        {
                            "experiment": "momentum_emerging_g2_coverage",
                            "episode_id": "tick_coverage",
                            "scan_id": scan_id,
                            "symbol": "*",
                            "origin_lane": "WATCHLIST_COIL",
                            "setup_label": SetupLabel.MOMENTUM_EMERGING_LONG.value,
                            "payload": {
                                "publication_enabled": False,
                                **coverage,
                            },
                            "recorded_at": ref_now,
                        }
                    )
                    for inst in me_candidates:
                        sym = inst.id.symbol
                        with contextlib.suppress(Exception):
                            shadow_res = evaluate_momentum_emerging_g2_shadow(
                                shadow_me_episodes[sym],
                                current_staged.get(inst.id),
                                quotes_by_sym.get(sym),
                                checked_bars_15m.get(sym, ()),
                                current_derivatives.snapshots.get(inst.id),
                                now=self._live_now(),
                                top_gainer_symbols=live_top10,
                                coverage=coverage,
                            )
                            pending_shadow_receipts.append(
                                {
                                    "experiment": "momentum_emerging_g2",
                                    "episode_id": shadow_me_episodes[sym].episode_id,
                                    "scan_id": scan_id,
                                    "symbol": sym,
                                    "origin_lane": shadow_me_episodes[sym].effective_origin_lane,
                                    "setup_label": shadow_me_episodes[sym].setup_label,
                                    "payload": shadow_res,
                                    "recorded_at": ref_now,
                                }
                            )

                for opp in eligible_opps:
                    if opp.publication_lane != "ON_RADAR":
                        continue
                    if opp.instrument.id.symbol in promoted_symbols_set:
                        continue
                    if len(opp.checklist) != 5 or not all(item[1] is True for item in opp.checklist):
                        continue
                    d = dict(opp.as_dict())
                    d["policy_version"] = policy_version
                    if self._settings.emerging_monitoring_enabled:
                        from algotrader.domain.requalification import (
                            frozen_requalification_candidate,
                        )

                        demoted = next((ep for ep in episodes
                            if ep.symbol == opp.instrument.id.symbol
                            and ep.direction == "long"
                            and ep.setup_label == "MOMENTUM_EMERGING_LONG"
                            and ep.was_promoted_to_watchlist
                            and ep.status is AutoWatchStatus.WATCHLIST), None)
                        if demoted is not None:
                            restored = frozen_requalification_candidate(demoted, d, published_at)
                            if restored is None:
                                continue
                            d = restored
                    d["radar_origin"] = "fresh"
                    if not d.get("requalification_evidence"):
                        d["origin_scan_id"] = scan_id
                        d["first_seen_at"] = published_at.isoformat()
                    if opp.instrument.id.symbol in trigger_context:
                        bars, evidence, trigger = trigger_context[opp.instrument.id.symbol]
                        if evidence is not None:
                            d["spot_flow_evidence"] = evidence.as_dict()
                        d["coil_trigger_evidence"] = {"trigger":str(trigger),"closed_at":bars[-1].closed_at.isoformat(),
                                                      "semantics":"Closed 15m confirmation; not an executed fill"}
                    d.setdefault("discovery_price", d.get("current_price"))
                    d["radar_status"] = "FRESH_COIL"
                    d["radar_status_label"] = "KINETIC BREAKOUT"
                    d["gates_passed"] = 5
                    d["gates_total"] = 5
                    d["failed_gates"] = []
                    d.setdefault("screening_policy_version", policy_version)
                    # ALFA v3.7 (P1-4): Record publication metadata + pre-fetch 1H chart candles so
                    # scout promotions never show legacy-episode warnings or empty charts in the UI.
                    if not d.get("requalification_evidence"):
                        record_radar_publication(
                            d,
                            quotes_by_sym.get(opp.instrument.id.symbol),
                            published_at,
                            scan_id,
                            publication_route="scout",
                        )
                    else:
                        d["radar_quote"] = radar_quote_snapshot(
                            quotes_by_sym.get(opp.instrument.id.symbol), opp.instrument.id.symbol,
                            published_at,
                        )
                    if not d.get("candles"):
                        with contextlib.suppress(Exception):
                            est_weight += 2
                            raw_1h = await asyncio.wait_for(
                                self._market.candles(opp.instrument, "1h", 250),
                                timeout=3.0,
                            )
                            d["candles"] = [
                                {
                                    "time": int(c.closed_at.timestamp()),
                                    "open": float(c.open),
                                    "high": float(c.high),
                                    "low": float(c.low),
                                    "close": float(c.close),
                                    "volume": float(c.volume),
                                }
                                for c in raw_1h
                                if c.closed
                            ]
                    promoted_symbols_set.add(opp.instrument.id.symbol)
                    promoted_dicts.append(d)

                qualified_count = len(promoted_dicts)
                if promoted_dicts and self._publish is not None:
                    promoted_dicts, publication_blocks = await self._publish(promoted_dicts, published_at, scan_id)
                    blocked_reasons.update(publication_blocks)
                elif promoted_dicts:
                    await asyncio.to_thread(
                        self._auto_watchlist.sync_from_scan,
                        published_opportunities=promoted_dicts,
                        radar_events=[],
                        now=published_at,
                        scan_id=scan_id,
                        incremental=True,
                    )
                if promoted_dicts and self._on_promoted is not None:
                    await self._on_promoted(promoted_dicts, published_at, scan_id)

                if capture_h1:
                    deep_evidence = {
                        "decision_at": decision_now,
                        "publication_at": published_at,
                        "configuration": screening_configuration(v33_settings),
                        "macro_calls": macro_tape.calls if macro_tape is not None else [],
                        "top10": sorted(live_top10),
                        "refreshed_quotes": refreshed,
                        "effective_quotes": {
                            inst.id.symbol: quotes_by_sym.get(inst.id.symbol) for inst in subset_insts
                        },
                        "derivatives": {
                            inst.id.symbol: current_derivatives.snapshots.get(inst.id) for inst in top_ignited
                        },
                        "candles": deep_candles,
                        "journal": journal.events if journal is not None else [],
                        "scan_counts": dict(screener.scan_counts),
                        "opportunities": [{
                            "symbol": opp.instrument.id.symbol, "lane": opp.publication_lane,
                            "evaluated_at": opp.evaluated_at, "setup_label": opp.setup_label.value,
                            "checklist": opp.checklist, "entry": opp.suggested_entry,
                            "stop": opp.suggested_stop, "targets": opp.suggested_targets,
                            "graduation": (opp.coil_graduation_evidence.as_dict()
                                           if opp.coil_graduation_evidence is not None else None),
                        } for opp in eligible_opps],
                        "published": [{
                            key: p[key] for key in (
                                "symbol", "radar_signal", "radar_quote", "suggested_entry",
                                "suggested_stop", "suggested_targets", "staging_episode_id",
                            ) if key in p
                        } for p in promoted_dicts],
                        "graduation_checks": graduation_checks,
                    }

                if (
                    self._settings.scout_first_cross_shadow_enabled
                    and self._settings.coil_trigger_15m_futures_hold_enabled
                    and self._settings.coil_trigger_15m_shelf_stop_enabled
                    and self._shadow_experiments is not None
                ):
                    for inst in top_ignited:
                        sym = inst.id.symbol
                        if (
                            sym not in coil_episodes
                            or sym in already_radar
                            or sym in trigger_bars
                            or sym in live_top10
                        ):
                            continue
                        ep = coil_episodes[sym]
                        bars_sym = checked_bars_15m.get(sym, ())
                        if (
                            ep.trigger_price is None
                            or ep.expires_at <= published_at
                            or not confirmed_coil_cross(bars_sym, ep.trigger_price, now=published_at)
                        ):
                            continue
                        dec_reasons = (
                            [(str(r["stage"]), str(r["reason"])) for r in journal.events if r["symbol"] == sym]
                            if journal is not None
                            else []
                        )
                        reused_first_cross_inputs.append(
                            (
                                ep,
                                current_staged.get(inst.id),
                                quotes_by_sym.get(sym),
                                bars_sym,
                                current_derivatives.snapshots.get(inst.id),
                                decision_now,
                                published_at,
                                live_top10,
                                dec_reasons,
                                scan_id,
                            )
                        )

                if self._shadow_experiments is not None and promoted_dicts:
                    scout_btc_6h = _closed_15m_btc_6h_return(btc_15m, published_at)
                    for p in promoted_dicts:
                        if str(p.get("direction", "long")).lower() != "long":
                            continue
                        sym = str(p.get("symbol") or "").upper().strip()
                        if not sym:
                            continue
                        raw_sig = p.get("radar_signal")
                        sig_map = raw_sig if isinstance(raw_sig, dict) else {}
                        ep_id = str(sig_map.get("episode_id") or f"{scan_id}:{sym}")
                        targets = list(p.get("suggested_targets") or ())
                        sig_px = sig_map.get("price") or p.get("current_price")
                        has_g2_proof = has_verified_g2_graduation(p)
                        was_staged = sym in coil_episodes
                        origin_lane = "WATCHLIST_COIL" if (has_g2_proof or was_staged) else "ON_RADAR"
                        route_stage = (
                            "G2_GRADUATED"
                            if has_g2_proof
                            else ("DIRECT_FROM_WATCHLIST" if was_staged else "DIRECT_RADAR")
                        )
                        setup_val = str(p.get("setup_label") or "UNKNOWN")
                        bracket_obj = {
                            "signal_price": float(sig_px) if sig_px is not None else None,
                            "stop_price": float(p["suggested_stop"]) if p.get("suggested_stop") is not None else None,
                            "target_1": float(targets[0]) if len(targets) >= 1 else None,
                            "target_2": float(targets[1]) if len(targets) >= 2 else None,
                        }
                        pending_shadow_receipts.append(
                            {
                                "experiment": "radar_t2_runner",
                                "episode_id": ep_id,
                                "scan_id": T2_ENROLLMENT_KEY,
                                "symbol": sym,
                                "origin_lane": origin_lane,
                                "setup_label": setup_val,
                                "payload": {
                                    "publication_enabled": False,
                                    "origin_lane": origin_lane,
                                    "route_stage": route_stage,
                                    "g2_verified": has_g2_proof,
                                    "enrollment_scan_id": scan_id,
                                    "published_at": published_at.isoformat(),
                                    "bracket": bracket_obj,
                                    "grading": None,
                                },
                                "recorded_at": published_at,
                            }
                        )
                        if not has_g2_proof:
                            btc_regime = (
                                "BTC_WEAK"
                                if scout_btc_6h is not None and scout_btc_6h <= Decimal("-1.0")
                                else (
                                    "BTC_STRONG"
                                    if scout_btc_6h is not None and scout_btc_6h >= Decimal("1.0")
                                    else "BTC_NEUTRAL"
                                )
                            )
                            common_direct = {
                                "publication_enabled": False,
                                "zero_live_admission_impact": True,
                                "publication_source": "scout",
                                "origin_lane": origin_lane,
                                "route_stage": route_stage,
                                "setup_label": setup_val,
                                "execution_mode": str(p.get("execution_mode") or ""),
                                "enrollment_scan_id": scan_id,
                                "published_at": published_at.isoformat(),
                                "btc_6h_return_pct": float(scout_btc_6h) if scout_btc_6h is not None else None,
                                "btc_regime": btc_regime,
                                "bracket": bracket_obj,
                                "leadership_flow": p.get("leadership_flow"),
                            }
                            pending_shadow_receipts.append(
                                {
                                    "experiment": "direct_me_withhold",
                                    "episode_id": ep_id,
                                    "scan_id": T2_ENROLLMENT_KEY,
                                    "symbol": sym,
                                    "origin_lane": origin_lane,
                                    "setup_label": setup_val,
                                    "payload": {
                                        **common_direct,
                                        "would_withhold": setup_val == SetupLabel.MOMENTUM_EMERGING_LONG.value,
                                    },
                                    "recorded_at": published_at,
                                }
                            )
                            pending_shadow_receipts.append(
                                {
                                    "experiment": "direct_btc_weak_withhold",
                                    "episode_id": ep_id,
                                    "scan_id": T2_ENROLLMENT_KEY,
                                    "symbol": sym,
                                    "origin_lane": origin_lane,
                                    "setup_label": setup_val,
                                    "payload": {
                                        **common_direct,
                                        "threshold_pct": -1.0,
                                        "would_withhold": bool(
                                            scout_btc_6h is not None and scout_btc_6h <= Decimal("-1.0")
                                        ),
                                    },
                                    "recorded_at": published_at,
                                }
                            )

                tick_result = {
                    "status": "ok",
                    "at": ref_now.isoformat(),
                    "scan_id": scan_id,
                    "scouted_count": len(chosen_insts),
                    "ignited_count": len(top_ignited),
                    "qualified_count": qualified_count,
                    "promoted_count": len(promoted_dicts),
                    "promoted_symbols": [str(p["symbol"]) for p in promoted_dicts],
                    "estimated_fapi_weight": est_weight,
                    "futures_data_calls": futures_data_calls,
                    "estimated_spot_weight": spot_weight,
                    "confirmed_trigger_contexts": len(trigger_context),
                    "confirmed_crosses": len(trigger_bars),
                    "blocked_reasons": dict(blocked_reasons),
                    "coil_capacity_deferred": max(0,len(coil_symbols)-SCOUT_MAX_SYMBOLS),
                }

        # Keep raw references here. The scheduler serializes them off-thread, outside the scan lock.
        if capture_h1:
            tick_result[CAPTURE_KEY] = {
                "anchor_at": ref_now,
                "policy_version": screening_policy_version_for(self._settings),
                "hold_enabled": self._settings.coil_trigger_15m_futures_hold_enabled,
                "shelf_stop_enabled": self._settings.coil_trigger_15m_shelf_stop_enabled,
                "benchmark": btc_inst,
                "benchmark_candles_15m": btc_15m,
                "checked_instruments": chosen_insts,
                "candles_15m": checked_bars_15m,
                "prefilter_quotes": prefilter_books,
                "rank_tickers": [
                    (q.instrument_id.symbol, q.instrument_id.venue.value, q.price_change_pct_24h,
                     q.quote_volume_24h, q.ticker_observed_at or q.observed_at)
                    for q in quotes_raw if q.price_change_pct_24h is not None
                ],
                "features_15m": scout_features_by_symbol,
                "staged": {
                    s: {
                        "episode_id": ep.episode_id, "setup_label": ep.setup_label,
                        "published_at": ep.published_at, "expires_at": ep.expires_at,
                        "trigger": ep.trigger_price, "entry": ep.entry_price, "stop": ep.stop_price,
                        "targets": (ep.target_1, ep.target_2, ep.target_3),
                    } for s, ep in coil_episodes.items() if s in prefilter_books or s in checked_bars_15m
                },
                "confirmed_triggers": sorted(trigger_bars),
                "ignition_order": [inst.id.symbol for _, _, inst in ignited_candidates],
                "baseline_enrichments": [inst.id.symbol for inst in top_ignited],
                "deep": deep_evidence,
            }
        # Pure in-memory 1-bar G2 shadow evaluation for staged coils already enriched in top_ignited.
        # Zero extra exchange calls and runs even when all 6 enrichment slots were used.
        if reused_first_cross_inputs:
            reused_summary: list[dict[str, Any]] = []
            spare_slots_before = max(0, MAX_IGNITION_ENRICHMENTS - len(top_ignited))
            for (
                ep,
                curr_opp,
                q_sym,
                bars_sym,
                deriv_sym,
                dec_at,
                obs_at,
                top10_snap,
                dec_reasons,
                reused_scan_id,
            ) in reused_first_cross_inputs:
                with contextlib.suppress(Exception):
                    payload = self._evaluate_reused_first_cross_shadow(
                        episode=ep,
                        current=curr_opp,
                        quote=q_sym,
                        bars=bars_sym,
                        derivatives=deriv_sym,
                        decision_at=dec_at,
                        observed_at=obs_at,
                        top10=top10_snap,
                        decision_reasons=dec_reasons,
                    )
                    payload["spare_slots_before"] = spare_slots_before
                    payload["eligible_first_cross_count"] = len(reused_first_cross_inputs)
                    reused_summary.append({"symbol": ep.symbol, "status": payload["status"]})
                    pending_shadow_receipts.append(
                        {
                            "experiment": "g2_first_cross_probe",
                            "episode_id": ep.episode_id,
                            "scan_id": reused_scan_id,
                            "symbol": ep.symbol,
                            "origin_lane": ep.effective_origin_lane,
                            "setup_label": ep.setup_label,
                            "payload": payload,
                            "recorded_at": ref_now,
                        }
                    )
            if reused_summary:
                tick_result["first_cross_shadow_reused"] = reused_summary

        # Build the comparison after publication using only the already-fetched candles.
        if ignited_candidates:
            with contextlib.suppress(Exception):
                order = [inst.id.symbol for _, _, inst in ignited_candidates]
                confirmed = set(trigger_bars)
                rank_keys: dict[str, tuple[int, Decimal, Decimal, Decimal]] = {}
                ranking_pool: list[dict[str, object]] = []
                for rs, turnover, inst in ignited_candidates:
                    symbol = inst.id.symbol
                    staged_trigger = coil_triggers.get(symbol)
                    bars_for_rank = checked_bars_15m.get(symbol)
                    persistence = distance = None
                    if (
                        staged_trigger is not None
                        and staged_trigger > 0
                        and bars_for_rank
                    ):
                        persistence = relative_strength_persistence(bars_for_rank, btc_15m)
                        if persistence is not None:
                            distance = abs(bars_for_rank[-1].close / staged_trigger - 1)
                            rank_keys[symbol] = (-persistence, -turnover, distance, -rs)
                    ranking_pool.append({
                        "symbol": symbol,
                        "episode_id": coil_episodes[symbol].episode_id if symbol in coil_episodes else None,
                        "confirmed_trigger": symbol in confirmed,
                        "rs6_pp": str(rs),
                        "turnover_acceleration": str(turnover),
                        "persistence": persistence,
                        "trigger_distance": str(distance) if distance is not None else None,
                    })
                shadow = rank_staged_coils(order, rank_keys, confirmed, MAX_IGNITION_ENRICHMENTS)
                baseline = order[:MAX_IGNITION_ENRICHMENTS]
                tick_result["staged_priority_shadow"] = {
                    "policy": "scout-staged-priority-v1",
                    "publication_enabled": False,
                    "baseline": baseline,
                    "challenger": shadow,
                    "added": [s for s in shadow if s not in baseline],
                    "displaced": [s for s in baseline if s not in shadow],
                    "pool": ranking_pool,
                }
            # Optional work runs after the live path. A full tick never yields a baseline slot.
            if (
                self._settings.scout_first_cross_shadow_enabled
                and self._settings.coil_trigger_15m_futures_hold_enabled
                and self._settings.coil_trigger_15m_shelf_stop_enabled
                and self._shadow_experiments is not None and self._derivatives is not None
                and len(top_ignited) < MAX_IGNITION_ENRICHMENTS
            ):
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining >= 2.0:
                    observed = self._live_now()
                    active_symbols = {inst.id.symbol for inst in top_ignited}
                    board = [
                        (q.price_change_pct_24h, sym) for sym, q in quotes_by_sym.items()
                        if q.price_change_pct_24h is not None and q.quote_volume_24h >= Decimal("500000")
                    ]
                    top10 = frozenset(sym for change, sym in sorted(board, reverse=True)[:10]
                                      if change is not None and change >= Decimal("10"))
                    candidates = []
                    for sym, ep in coil_episodes.items():
                        ret24 = shadow_ret24.get(sym)
                        if sym in active_symbols or sym in top10 or ret24 is None or not -2 <= ret24 <= 18:
                            continue
                        room = first_cross_probe_room(
                            ep, quotes_by_sym.get(sym), checked_bars_15m.get(sym, ()), observed,
                        )
                        if room is not None:
                            candidates.append((-room, sym))
                    if candidates:
                        _, sym = min(candidates)
                        episode = coil_episodes[sym]
                        try:
                            payload = await asyncio.wait_for(self._evaluate_first_cross_shadow(
                                inst_by_sym[sym], btc_inst, episode, checked_bars_15m[sym], quotes_by_sym, top10,
                            ), timeout=min(4.0, remaining))
                        except TimeoutError:
                            payload = {"publication_enabled": False, "status": "timed_out"}
                        except Exception as exc:
                            payload = {"publication_enabled": False, "status": "evaluation_error",
                                       "error_type": type(exc).__name__}
                        payload["spare_slots_before"] = MAX_IGNITION_ENRICHMENTS - len(top_ignited)
                        payload["eligible_first_cross_count"] = len(candidates)
                        tick_result["first_cross_shadow_probe"] = {
                            "symbol": sym,
                            "status": payload["status"],
                            "spare_slots_before": MAX_IGNITION_ENRICHMENTS - len(top_ignited),
                            "eligible_count": len(candidates),
                        }
                        pending_shadow_receipts.append({
                            "experiment": "g2_first_cross_probe",
                            "episode_id": episode.episode_id,
                            "scan_id": tick_result.setdefault("scan_id", f"scout-{uuid4()}"),
                            "symbol": sym, "origin_lane": episode.effective_origin_lane,
                            "setup_label": episode.setup_label, "payload": payload, "recorded_at": ref_now,
                        })
        # Flush receipts and grade pending T2 runners outside the scan lock.
        if self._shadow_experiments is not None and (
            pending_shadow_receipts or captured_bars_for_t2_grading
        ):
            shadow_svc = self._shadow_experiments

            def _flush_shadow_post_lock() -> None:
                if pending_shadow_receipts:
                    shadow_svc.record_receipts_batch(pending_shadow_receipts)
                if captured_bars_for_t2_grading:
                    shadow_svc.grade_pending_t2_runners(
                        captured_bars_for_t2_grading,
                        now=ref_now,
                    )
                else:
                    shadow_svc.expire_unrecoverable_t2_runners(now=ref_now)

            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    asyncio.to_thread(_flush_shadow_post_lock),
                    timeout=0.75,
                )
        return tick_result
