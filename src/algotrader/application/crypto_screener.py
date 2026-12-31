from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import structlog

from algotrader.adapters.external.macro_provider import MacroSentimentProvider
from algotrader.adapters.external.models import MacroSentimentContext
from algotrader.application.alt_momentum import _participation_ratio, _return_over
from algotrader.application.bearish_continuation import (
    publication_inputs_current,
    score_continuation,
)
from algotrader.application.early_recovery import (
    recovery_publication_inputs_current,
    score_early_recovery,
)
from algotrader.application.quote_refresh import refresh_deep_quotes
from algotrader.application.research import beta_correlation
from algotrader.application.scan_recording import MacroContextSource
from algotrader.config import Settings
from algotrader.domain.archetypes import (
    LongArchetypeFeatures,
    ShortArchetypeFeatures,
    classify_long_archetype,
    classify_short_archetype,
)
from algotrader.domain.coil_graduation import (
    EXTENDED_COIL_FAMILIES,
    GRADUATION_COMPATIBLE_BREAKOUT_LABELS,
    MAX_ARMED_WATCH_EXTENSION_RATIO,
    MAX_HOLD_EXTENSION_RATIO,
    RECOVERY_GRADUATION_FAMILIES,
    graduate_coil,
    graduate_coil_futures,
    has_graduatable_trigger_room,
)
from algotrader.domain.crypto_screener_models import (
    ChecklistVerification,
    CryptoMarketRegime,
    CryptoOpportunity,
    CryptoScreenerScoreBreakdown,
    ScreenerMode,
    SetupLabel,
    calculate_opportunity_win_rate_and_ev,
)
from algotrader.domain.discovery_features import (
    DiscoveryFeatureUnavailable,
    discovery_temporal_features,
    discovery_volume_metrics,
    discovery_watch_selection,
)
from algotrader.domain.discovery_selection import activity_watch_selection
from algotrader.domain.early_recovery import (
    DEFAULT_EARLY_RECOVERY_POLICY,
    RECOVERY_PROBE_CAP,
    EarlyRecoveryPolicy,
)
from algotrader.domain.execution_brackets import (
    InvalidExecutionBracket,
    build_long_bracket,
    build_short_bracket,
    compute_structural_shelf_high_72h,
    extract_overhead_shelves_4h,
    valid_execution_prices,
)
from algotrader.domain.family_activation import assess_family_activation
from algotrader.domain.indicators import (
    IndicatorSnapshot,
    adx,
    atr,
    bollinger_bands,
    confirmed_macd_divergences,
    confirmed_rsi_divergences,
    cumulative_volume_delta_metrics,
    ema,
    hybrid_volume_profile,
    keltner_channels,
    macd,
    resample_candles,
    rsi,
    snapshot,
    support_resistance,
    taker_buy_ratio_from_candles,
    volume_contraction_metrics,
    volume_profile,
)
from algotrader.domain.kinetic_readiness import (
    assess_kinetic_readiness,
    assess_t10_direct_admission,
    evaluate_v33_local_base_or_flag,
    has_recent_bearish_divergence_below_support,
    is_actionable_watchlist_coil,
)
from algotrader.domain.leadership_flow import (
    SmartMoneyPositioning,
    compute_leadership_flow,
    extract_leadership_flow_score,
    is_leadership_flow_fresh,
)
from algotrader.domain.lift_evaluation import (
    FRICTION_24_BPS,
    FRICTION_50_BPS,
    MIN_EARLY_CATCH_NET_RR,
    compute_ask_net_rr_t1,
)
from algotrader.domain.liquidity import SymbolLiquidityMetrics, compute_ili_ranks
from algotrader.domain.models import (
    AssetClass,
    Candle,
    DerivativesSnapshot,
    Direction,
    Instrument,
    Quote,
)
from algotrader.domain.ports import DerivativesDataPort, MarketDataPort
from algotrader.domain.precision import normalize_price, normalize_quantity
from algotrader.domain.resistance_absorption import (
    assess_long_resistance_context,
    compute_resistance_absorption,
)
from algotrader.domain.scan_observations import ScanDecisionJournal
from algotrader.domain.scoring import (
    OpportunityGrade,
    calculate_adx_subscore,
    calculate_continuous_long_factor_scores,
    calculate_continuous_short_factor_scores,
    classify_opportunity_grade,
    compute_3tier_ev_r,
    compute_p_win_and_conviction,
)
from algotrader.domain.screener_policy import (
    COI_OVEREXTENDED_THRESHOLD,
    COI_OVERSOLD_THRESHOLD,
    publication_rejection_reasons,
)
from algotrader.domain.screener_policy import (
    COI_STANDARD_CONVICTION_FLOOR as COI_STANDARD_CONVICTION_FLOOR,
)
from algotrader.domain.screener_policy import (
    COI_TIGHTENED_CONVICTION_FLOOR as COI_TIGHTENED_CONVICTION_FLOOR,
)
from algotrader.domain.screening_gates import (
    LongGateInputs,
    ShortGateInputs,
    evaluate_long_gates,
    evaluate_short_gates,
)
from algotrader.domain.spot_lead import SpotLeadEvidence
from algotrader.domain.st2_prequal import (
    BW055_UPTREND_MAX_BANDWIDTH,
    ST2_PROBE_CAP,
    btc_closed_history,
    closed_window,
    evaluate_st2_ohlcv_prequal,
    is_non_crypto_pegged,
    observed_top10_symbols,
)
from algotrader.domain.st2_prequal import (
    EXCLUDED_INDEX_SYMBOLS as ST2_EXCLUDED_INDEX_SYMBOLS,
)
from algotrader.domain.st2_prequal import (
    HOUR as ST2_HOUR,
)
from algotrader.domain.stage2_allocation import (
    DISCOVERY_PROBE_LIMIT,
    ENRICHMENT_CONCURRENCY,
    SHORTLIST_LIMIT,
    stage2_capacity,
)
from algotrader.domain.stage2_regime_ranking import evaluate_stage2_regime_tail_shadow
from algotrader.domain.structure import classify as classify_structure

log = structlog.get_logger(__name__)

ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")


def _btc_cascade_context(btc_candles_1h: Sequence[Candle]) -> tuple[Decimal, bool]:
    btc_ret_1h = _return_over(btc_candles_1h, 1) if len(btc_candles_1h) >= 2 else ZERO
    btc_ret_4h = _return_over(btc_candles_1h, 4) if len(btc_candles_1h) >= 5 else ZERO
    btc_ret_12h = _return_over(btc_candles_1h, 12) if len(btc_candles_1h) >= 13 else ZERO
    btc_ret_24h = _return_over(btc_candles_1h, 24) if len(btc_candles_1h) >= 25 else ZERO
    btc_below_ema200_1h = False
    if len(btc_candles_1h) >= 200:
        btc_ema200_1h = ema([c.close for c in btc_candles_1h], 200)[-1]
        btc_below_ema200_1h = btc_candles_1h[-1].close < btc_ema200_1h * Decimal("0.975")
    is_btc_cascade = (
        btc_ret_1h <= Decimal("-0.025")
        or btc_ret_4h <= Decimal("-0.045")
        or btc_ret_24h <= Decimal("-0.050")
        or (btc_ret_12h <= Decimal("-0.035") and btc_below_ema200_1h)
    )
    return btc_ret_1h, is_btc_cascade


def _select_canonical_pairs(
    instruments: Sequence[Instrument],
    quotes_by_symbol: dict[str, Quote],
) -> dict[str, Instrument]:
    """Deterministically select one canonical contract per base asset, invariant to input order.

    Rule:
      1. Prefer contracts that have an available quote.
      2. Within the top 5% 24h quote-volume band (`vol * 1.05 >= max_vol`), strictly prefer USDT.
      3. Break remaining ties by higher 24h quote volume, then canonical symbol name.
    """
    grouped: dict[str, list[Instrument]] = {}
    for inst in instruments:
        grouped.setdefault(inst.base_asset, []).append(inst)

    selected: dict[str, Instrument] = {}
    for base, group in grouped.items():
        with_quotes = [i for i in group if i.id.symbol in quotes_by_symbol]
        pool = with_quotes if with_quotes else group
        if with_quotes:
            max_vol = max(quotes_by_symbol[i.id.symbol].quote_volume_24h for i in with_quotes)
            band = [
                i
                for i in with_quotes
                if quotes_by_symbol[i.id.symbol].quote_volume_24h * Decimal("1.05") >= max_vol
            ]
            pool = band if band else with_quotes
            pool.sort(
                key=lambda i: (
                    0 if i.quote_asset == "USDT" else 1,
                    -quotes_by_symbol[i.id.symbol].quote_volume_24h,
                    i.id.symbol,
                )
            )
        else:
            pool = sorted(
                pool,
                key=lambda i: (0 if i.quote_asset == "USDT" else 1, i.id.symbol),
            )
        selected[base] = pool[0]
    return selected


class CryptoOpportunityScreener:
    """Institutional-grade multi-factor crypto screening engine."""

    def __init__(
        self,
        settings: Settings,
        macro_provider: MacroContextSource | None = None,
        *,
        evaluated_at: datetime | None = None,
        decision_at: datetime | None = None,
        journal: ScanDecisionJournal | None = None,
        feature_contract: str = "legacy",
        continuation_context: Any = None,
        early_recovery_policy: EarlyRecoveryPolicy | None = None,
        recovery_clock: Callable[[Instrument | None], Awaitable[datetime]] | None = None,
        coil_trigger_context: dict[str, tuple[Sequence[Candle], SpotLeadEvidence | None, Decimal]] | None = None,
        stage2_cap6_cooldown_symbols: frozenset[str] = frozenset(),
    ) -> None:
        self._continuation_context = continuation_context
        self._continuation_current: dict[str, dict[str, Any]] = {}
        self._early_recovery_policy = early_recovery_policy or DEFAULT_EARLY_RECOVERY_POLICY
        self._recovery_clock = recovery_clock
        self._coil_trigger_context = coil_trigger_context or {}
        self._stage2_cap6_cooldown_symbols: frozenset[str] = frozenset(stage2_cap6_cooldown_symbols)
        self._recovery_decision_at: dict[str, datetime] = {}
        self._recovery_ready_scores: dict[str, Decimal] = {}
        self._active_top10_gainers: frozenset[str] = frozenset()
        self._enforce_quality_in_scan: bool = False
        self._settings = settings
        self._macro_provider = macro_provider or MacroSentimentProvider()
        self.scan_counts: dict[str, int] = {}
        self._evaluated_at = evaluated_at
        self._decision_at = decision_at
        self._journal = journal
        self._fetch_failures: set[str] = set()
        if feature_contract not in ("legacy", "discovery_v2"):
            raise ValueError("unsupported screener feature contract")
        self._feature_contract = feature_contract
        self._effective_coi: Decimal = Decimal("50.0")
        self._coi_active: bool = False
        self._feature_unavailable: set[str] = set()
        self._ready_waiting_symbols: set[str] = set()
        self._stage1_ready_symbols: set[str] = set()
        self._vvi_symbols: set[str] = set()
        self._emerging_symbols: set[str] = set()
        self.last_stage2_regime_tail_shadow: dict[str, Any] | None = None
        self.last_leadership_flow_shadow: dict[str, Any] | None = None
        self._stage2_enriched_symbols: frozenset[str] = frozenset()

    def _note(self, symbol: str, stage: str, reason: str, **details: object) -> None:
        if self._journal is not None:
            values = details if self._journal.defer_serialization else json.loads(
                json.dumps(details, default=str, allow_nan=False)
            )
            self._journal.note(symbol, stage, reason, **values)

    def _additional_probe_priority(self, symbol: str) -> Decimal:
        """Research policies can nominate candidates within the existing probe budget."""
        return ZERO

    def _probe_rejection_reason(self, quote: Quote, direction: Direction | None) -> str | None:
        """Versioned research policies may apply direction-specific probe admission."""
        return None

    def _candidate_is_discovery_tier(self, selected_tier: bool) -> bool:
        return selected_tier

    def _extend_selection(
        self, selected: list[Instrument], liquid: list[Instrument],
        quotes: dict[str, Quote], max_symbols: int | None,
    ) -> list[Instrument]:
        """Explicit seam for versioned research selection policies."""
        if self._feature_contract == "discovery_v2":
            now_at = self._evaluated_at or datetime.now(UTC)
            if self._settings.kinetic_ignition_v33_enabled:
                return activity_watch_selection(
                    selected,
                    liquid,
                    quotes,
                    max_symbols or 320,
                    now_at,
                    max_watch_slots=45,
                    include_midcap_overflow=True,
                    max_change_pct=Decimal("14"),
                )
            return discovery_watch_selection(selected, liquid, quotes, max_symbols or 265, now_at)
        return selected

    def _hourly_history_limit(self) -> int:
        return 360 if self._feature_contract == "discovery_v2" else 240

    def _accumulation_volume_metrics(
        self, hourly: Sequence[Candle], four_hour: Sequence[Candle],
        hourly_snapshot: IndicatorSnapshot,
    ) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        """Legacy feature contract retained for the production/control engine."""
        if self._feature_contract == "discovery_v2":
            return discovery_volume_metrics(hourly, four_hour)
        short, long, contraction = volume_contraction_metrics(hourly, 7, 14)
        return short, long, contraction, hourly_snapshot.relative_volume

    async def screen(
        self,
        market: MarketDataPort,
        derivatives_port: DerivativesDataPort | None = None,
        *,
        min_score: Decimal | None = None,
        target_direction: Direction | None = None,
        top_n: int | None = None,
        max_symbols: int | None = None,
        mode: ScreenerMode = ScreenerMode.ACCUMULATION,
        coi_score: float | Decimal | None = None,
        enforce_quality: bool = False,
        top_gainer_symbols: set[str] | frozenset[str] | None = None,
    ) -> list[CryptoOpportunity]:
        self._continuation_current.clear()
        if self._continuation_context is not None and hasattr(self._continuation_context, "reset"):
            self._continuation_context.reset()
        self._recovery_decision_at.clear()
        self._recovery_ready_scores.clear()
        self._active_top10_gainers = frozenset()
        self._enforce_quality_in_scan = enforce_quality
        self._fetch_failures.clear()
        self._feature_unavailable.clear()
        self._ready_waiting_symbols.clear()
        self._stage1_ready_symbols.clear()
        self._vvi_symbols.clear()
        self._emerging_symbols.clear()
        scan_started_at = self._decision_at or self._evaluated_at or datetime.now(UTC)
        if scan_started_at.tzinfo is None:
            scan_started_at = scan_started_at.replace(tzinfo=UTC)
        self.scan_counts = {
            "eligible": 0,
            "liquid": 0,
            "selected": 0,
            "evaluated": 0,
            "failed": 0,
            "stage1_survivors": 0,
            "stage2_shortlist": 0,
            "stage2_probes": 0,
            "returned": 0,
        }
        # 1. Fetch Macro Context Concurrently
        macro_context = await self._macro_provider.get_context()
        log.info("screener_macro_loaded", narrative=macro_context.narrative())

        # Resolve effective COI score for regime-aware curation
        effective_coi: float | None = None
        if coi_score is not None:
            effective_coi = float(coi_score)
        elif hasattr(macro_context, "coi_score") and macro_context.coi_score is not None:
            effective_coi = float(macro_context.coi_score)
        self._effective_coi = Decimal(str(effective_coi)) if effective_coi is not None else Decimal("50.0")
        self._coi_active = effective_coi is not None
        if self._feature_contract == "discovery_v2":
            self.scan_counts["coi_regime_active"] = int(self._coi_active)

        # 2. Universe & Liquidity Filtering (Stages 1-5 of AGENT.md V2.5)
        instruments = await market.instruments()
        benchmark_exclusions = {"BTC", "ETH"} if len(instruments) > 5 else set()
        toxic_symbols = {
            "PAXG", "XAU", "XAG", "XAUT", "XAUTUSDT", "COPPER", "SPY", "QQQ", "WLFI", "USDT", "USDC", "FDUSD", "TUSD", "USDP", "DAI", "EUR",
            "USDCUSDT", "FDUSDUSDT", "TUSDUSDT", "USDPUSDT", "DAIUSDT",
            "BTCDOM", "BTCDOMUSDT", "DEFI", "DEFIUSDT",
        }
        excluded = set(self._settings.excluded_base_assets) | benchmark_exclusions | toxic_symbols
        eligible_instruments = [
            inst
            for inst in instruments
            if inst.trading
            and inst.asset_class is AssetClass.CRYPTO
            and inst.base_asset not in excluded
            and inst.id.symbol not in toxic_symbols
            and inst.base_asset.isascii()
            and inst.quote_asset in ("USDT", "USDC")
            # Stage 3: DO NOT block 1000x multiplier contracts (1000SHIB, 1000PEPE, etc.)
        ]
        self.scan_counts["eligible"] = len(eligible_instruments)
        eligible_ids = {inst.id for inst in eligible_instruments}
        for inst in instruments:
            self._note(inst.id.symbol, "universe", "eligible" if inst.id in eligible_ids else "universe_excluded")

        if not eligible_instruments:
            log.warning("no_eligible_instruments_in_universe")
            return []

        quotes = await market.quotes(eligible_instruments)
        quotes_by_symbol = {q.instrument_id.symbol: q for q in quotes}
        if self._journal is not None:
            # Canonical eligible cohort, including quote-less and illiquid tokens, for recall.
            cohort = _select_canonical_pairs(eligible_instruments, quotes_by_symbol)
            self._journal.cohort = tuple(cohort.values())

        # Stage 4: Filter by quote validity, freshness, and liquidity: min $500k 24h volume, max 50 bps spread
        quote_ref_now = self._evaluated_at or datetime.now(UTC)
        liquid_instruments: list[Instrument] = []
        for inst in eligible_instruments:
            q = quotes_by_symbol.get(inst.id.symbol)
            if q is None:
                self._note(inst.id.symbol, "liquidity", "missing_quote")
                continue
            if not q.is_valid_book:
                self._note(inst.id.symbol, "liquidity", "invalid_book")
                continue
            if (q.received_at is not None or q.exchange_observed_at is not None) and not q.is_fresh_at(
                q.received_at or quote_ref_now, max_age_seconds=300.0, max_future_seconds=5.0
            ):
                self._note(inst.id.symbol, "liquidity", "stale_or_unverified_quote_time")
                continue
            if q.quote_volume_24h < Decimal("500000"):
                self._note(inst.id.symbol, "liquidity", "low_volume")
                continue
            if q.spread_bps > Decimal("50"):
                self._note(inst.id.symbol, "liquidity", "wide_spread")
                continue
            liquid_instruments.append(inst)

        # Stage 4b: Canonical Single-Pair-Per-Asset Deduplication (Best of USDT/USDC, permutation-invariant)
        best_by_base = _select_canonical_pairs(liquid_instruments, quotes_by_symbol)
        canonical_ids = {inst.id for inst in best_by_base.values()}
        for inst in liquid_instruments:
            if inst.id not in canonical_ids:
                self._note(inst.id.symbol, "liquidity", "pair_deduplicated")
        liquid_instruments = list(best_by_base.values())
        if self._journal is not None:
            # Prefer the exact liquid pair used by selection; retain an eligible fallback
            # only for bases without a liquid pair. This keeps every published pair observed.
            cohort_by_base = {inst.base_asset: inst for inst in self._journal.cohort}
            cohort_by_base.update(best_by_base)
            self._journal.cohort = tuple(cohort_by_base.values())
        self.scan_counts["liquid"] = len(liquid_instruments)

        # Live 24h Top-10 Gainer Exhaustion Set (auto-derived from universe quotes when >= 20 liquid pairs,
        # or explicitly passed by bounded-pool / rolling callers).
        effective_top10_gainers: frozenset[str]
        if top_gainer_symbols is not None:
            effective_top10_gainers = frozenset(top_gainer_symbols)
        elif len(liquid_instruments) >= 20:
            ranked_24h = sorted(
                (
                    (quotes_by_symbol[i.id.symbol].price_change_pct_24h, i.id.symbol)
                    for i in liquid_instruments
                    if quotes_by_symbol[i.id.symbol].price_change_pct_24h is not None
                ),
                reverse=True,
            )
            effective_top10_gainers = frozenset(
                sym for chg, sym in ranked_24h[:10] if chg is not None and chg >= Decimal("10.0")
            )
        else:
            effective_top10_gainers = frozenset()
        self._active_top10_gainers = effective_top10_gainers

        # Stage 5: Dynamic 265-Pair Funnel (Top 215 ILI Core + Top 50 Pre-Pump Anomaly Discovery)
        if (
            self._settings.kinetic_ignition_v33_enabled
            and self._feature_contract == "discovery_v2"
            and max_symbols is not None
            and max_symbols >= 265
        ):
            watch_reserve = min(45, max(20, max_symbols - 275))
            v33_alloc = max(1, max_symbols - watch_reserve)
            target_core: int = min(v33_alloc, max(1, int(round(v33_alloc * (200 / 275)))))
            target_discovery: int = max(0, v33_alloc - target_core)
        else:
            alloc_cap = (
                max(1, max_symbols - min(20, max(0, max_symbols - 265)))
                if (max_symbols is not None and self._feature_contract == "discovery_v2")
                else max_symbols
            )
            target_core = 215 if alloc_cap is None else min(alloc_cap, max(1, int(alloc_cap * (215 / 265))))
            target_discovery = 50 if alloc_cap is None else max(0, alloc_cap - target_core)

        ili_inputs = [
            SymbolLiquidityMetrics(
                symbol=inst.id.symbol,
                quote_vol_24h=quotes_by_symbol[inst.id.symbol].quote_volume_24h,
            )
            for inst in liquid_instruments
        ]
        ranked_symbols = compute_ili_ranks(ili_inputs)
        inst_by_symbol = {inst.id.symbol: inst for inst in liquid_instruments}

        core_symbols = [
            r.symbol for r in ranked_symbols[:target_core] if r.symbol in inst_by_symbol
        ]
        core_set = set(core_symbols)

        # Discovery Tier Anomaly Ranking for ranks #216–#444
        discovery_candidates: list[tuple[float, Instrument]] = []
        for r in ranked_symbols[target_core:]:
            sym = r.symbol
            if sym not in inst_by_symbol:
                continue
            inst = inst_by_symbol[sym]
            q = quotes_by_symbol.get(sym)
            if q is None:
                continue
            # Execution Hygiene: quote_vol >= $1,500,000 ($1,200,000 in discovery_v2 to prevent $1.45M cliff dropouts) and spread <= 25 bps
            min_disc_qv = (
                Decimal("1200000")
                if self._feature_contract == "discovery_v2"
                else Decimal("1500000")
            )
            if q.quote_volume_24h < min_disc_qv or q.spread_bps > Decimal("25"):
                continue

            anomaly_score = 0.0
            # 1. Negative funding crowding (Funding_Rate <= -0.012% or -1.2 bps)
            if q.funding_rate is not None and q.funding_rate <= Decimal("-0.00012"):
                anomaly_score += 35.0 + min(30.0, float(abs(q.funding_rate)) * 100000.0)

            # 2. Perpetual-to-Index basis premium inflection (basis >= +0.08% or +8 bps)
            if q.basis_pct is not None and q.basis_pct >= Decimal("0.0008"):
                anomaly_score += 30.0 + min(25.0, float(q.basis_pct) * 10000.0)

            # 3. Early tight-range volume turnover (Ret_24h in [-3%, +9%] with volume-to-range compression)
            chg = float(q.price_change_pct_24h or Decimal("0"))
            rng = float(q.range_24h_pct or Decimal("0.05"))
            if -3.0 <= chg <= 9.0:
                compression_ratio = min(35.0, (float(q.quote_volume_24h) / 1_000_000.0) / max(rng, 0.01))
                anomaly_score += compression_ratio

            # 4. Extreme Compression Anomaly (Dead-Volume Stealth Coil Precursor)
            # Tokens with very tight 24h range (rng <= 4.0%) and flat price (-3% <= chg <= 3%)
            # are pre-loaded springs winding up before markup explosion
            if rng <= 0.040 and -3.0 <= chg <= 3.0:
                anomaly_score += 25.0 + 15.0 * max(0.0, (0.040 - rng) / 0.040)

            # 5. Upper-Range Coiled Accumulation (discovery_v2):
            # Prioritize tight-range setups (rng <= 8.0%) with constructive 24h return (0% <= chg <= 8.5%)
            # closing in the top 70% of their 24h range so they are not crowded out by $4M+ volume ties at 35.0.
            if (
                self._feature_contract == "discovery_v2"
                and rng <= 0.080
                and 0.0 <= chg <= 8.5
                and q.high_24h is not None
                and q.low_24h is not None
                and q.high_24h > q.low_24h
            ):
                close_pos_24h = float((q.last - q.low_24h) / (q.high_24h - q.low_24h))
                if close_pos_24h >= 0.70:
                    anomaly_score += 25.0 * close_pos_24h

            if anomaly_score > 0.0:
                discovery_candidates.append((anomaly_score, inst))

        discovery_candidates.sort(key=lambda x: x[0], reverse=True)
        discovery_symbols = [inst.id.symbol for _, inst in discovery_candidates[:target_discovery]]
        discovery_tier_set: set[str] = set(discovery_symbols)

        # Combined Stage 1 scan list (totaling up to 265 symbols)
        selected_symbols = core_symbols + [s for s in discovery_symbols if s not in core_set]
        selected_instruments = [inst_by_symbol[s] for s in selected_symbols if s in inst_by_symbol]
        if not selected_instruments:
            selected_instruments = liquid_instruments[:(target_core + target_discovery)]

        legacy_selection_count = len(selected_instruments)
        selected_instruments = self._extend_selection(
            selected_instruments, liquid_instruments, quotes_by_symbol, max_symbols
        )
        if self._feature_contract == "discovery_v2":
            self.scan_counts["discovery_watch_selected"] = len(selected_instruments) - legacy_selection_count
        discovery_tier_set.update(i.id.symbol for i in selected_instruments if i.id.symbol not in core_set)

        self.scan_counts["selected"] = len(selected_instruments)
        if self._feature_contract == "discovery_v2":
            self.scan_counts["core_selected"] = len(core_symbols)
            self.scan_counts["discovery_selected"] = len(discovery_symbols)
            requested_cap = max_symbols if max_symbols is not None else (target_core + target_discovery)
            self.scan_counts["requested_budget"] = requested_cap
            self.scan_counts["unused_budget"] = max(0, requested_cap - len(selected_instruments))
            self.scan_counts["not_selected"] = max(0, len(liquid_instruments) - len(selected_instruments))
        selected_ids = {inst.id for inst in selected_instruments}
        for inst in liquid_instruments:
            self._note(inst.id.symbol, "selection", "selected" if inst.id in selected_ids else "selection_limit")
            q = quotes_by_symbol[inst.id.symbol]
            self._note(inst.id.symbol, "selection_evidence", "allocation", core=inst.id.symbol in core_set,
                       discovery=inst.id.symbol in discovery_tier_set, selected=inst.id in selected_ids,
                       core_budget=target_core, discovery_budget=target_discovery,
                       requested_max_symbols=max_symbols, quote_volume_24h=q.quote_volume_24h,
                       spread_bps=q.spread_bps,
                       discovery_volume_eligible=q.quote_volume_24h >= (Decimal("1200000") if self._feature_contract == "discovery_v2" else Decimal("1500000")),
                       discovery_spread_eligible=q.spread_bps <= Decimal("25"))
        log.info(
            "universe_liquidity_filtered",
            total=len(instruments),
            eligible=len(eligible_instruments),
            liquid=len(liquid_instruments),
            core_selected=len(core_symbols),
            discovery_selected=len(discovery_symbols),
            total_selected=len(selected_instruments),
            mode=mode.value,
        )

        # 3. Locate and Fetch BTC Benchmark History (240 1H candles for benchmark beta/residual alpha)
        btc_inst = next(
            (inst for inst in instruments if inst.base_asset == "BTC" and inst.trading),
            None,
        )
        btc_candles_1h: Sequence[Candle] = ()
        if btc_inst is not None:
            btc_candles_1h = await market.candles(btc_inst, "1h", 240)

        btc_ret_1h, is_btc_cascade = _btc_cascade_context(btc_candles_1h)

        # 4. Stage 1: Vectorized In-Memory Screening (Zero External Derivatives Latency)
        semaphore = asyncio.Semaphore(15)
        candle_cache: dict[str, tuple[Sequence[Candle], ...]] = {}

        async def eval_instrument(inst: Instrument) -> list[CryptoOpportunity]:
            is_disc = inst.id.symbol in discovery_tier_set
            async with semaphore:
                await asyncio.sleep(0.01)  # Paced execution
                res = await self._evaluate_single(
                    inst=inst,
                    quote=quotes_by_symbol[inst.id.symbol],
                    market=market,
                    derivatives_port=derivatives_port if mode == ScreenerMode.BREAKOUT else None,
                    btc_candles=btc_candles_1h,
                    macro_context=macro_context,
                    mode=mode,
                    target_direction=target_direction,
                    is_btc_cascade=is_btc_cascade,
                    btc_ret_1h=btc_ret_1h,
                    min_score=min_score,
                    is_discovery_tier=is_disc,
                    candle_cache=candle_cache,
                )
                await asyncio.sleep(0)
                return res

        results = await asyncio.gather(
            *(eval_instrument(inst) for inst in selected_instruments),
            return_exceptions=True,
        )
        fetch_or_eval_failed = sum(
            1
            for inst, result in zip(selected_instruments, results, strict=True)
            if isinstance(result, BaseException)
            or (not result and inst.id.symbol in self._fetch_failures)
        )
        self.scan_counts["failed"] = fetch_or_eval_failed
        self.scan_counts["evaluated"] = len(selected_instruments) - fetch_or_eval_failed
        if self._feature_contract == "discovery_v2":
            self.scan_counts["attempted"] = len(selected_instruments)
            self.scan_counts["usable_input_symbols"] = len(selected_instruments) - fetch_or_eval_failed
            self.scan_counts["unavailable_input_symbols"] = fetch_or_eval_failed
        for inst, result in zip(selected_instruments, results, strict=True):
            self._note(inst.id.symbol, "stage1", "fetch_or_evaluation_failure" if isinstance(result, BaseException) or (not result and inst.id.symbol in self._fetch_failures)
                       else "no_setup" if not result else "setup", error=type(result).__name__ if isinstance(result, BaseException) else None)

        stage1_survivors: list[CryptoOpportunity] = []
        preliminary_floor = Decimal("38.0") if self._feature_contract == "discovery_v2" else Decimal("55.0")
        stage1_threshold = min(preliminary_floor, min_score) if min_score is not None else preliminary_floor
        for res in results:
            if isinstance(res, list):
                for opp in res:
                    if opp.score >= stage1_threshold:
                        stage1_survivors.append(opp)
            elif isinstance(res, Exception):
                log.debug("stage1_eval_exception", error=str(res))

        # Sort surviving Stage 1 candidates descending by preliminary structural score
        stage1_survivors.sort(key=lambda o: (-o.score, o.instrument.id.symbol, o.direction.value))
        self.scan_counts["stage1_survivors"] = len(stage1_survivors)
        # Cap Stage 2 derivatives enrichment at top 45 Stage 1 survivors
        stage2_shortlist = stage1_survivors[:SHORTLIST_LIMIT]
        if self._settings.bearish_continuation_enabled:
            # Reserve at most three of the existing 45 places; no extra requests.
            continuation = sorted(
                (o for o in stage1_survivors if o.setup_label is SetupLabel.BREAKDOWN_RETEST_SHORT),
                key=lambda o: (-o.score, o.instrument.id.symbol),
            )[:3]
            others = [o for o in stage1_survivors if o.setup_label is not SetupLabel.BREAKDOWN_RETEST_SHORT]
            stage2_shortlist = continuation + others[:SHORTLIST_LIMIT - len(continuation)]
            self.scan_counts["continuation_stage2_reserved"] = len(continuation)
        self.scan_counts["stage2_shortlist"] = len(stage2_shortlist)
        probes_enabled = derivatives_port is not None and mode != ScreenerMode.BREAKOUT
        capacity = stage2_capacity(
            len(stage2_shortlist), discovery=self._feature_contract == "discovery_v2",
            probes_enabled=probes_enabled,
            rollover_enabled=self._settings.stage2_capacity_rollover_enabled,
        )
        self.scan_counts.update({
            "stage2_budget": capacity.budget,
            "stage2_probe_limit": capacity.probe_limit,
            "stage2_rollover_slots": capacity.rollover_slots,
        })

        # A derivatives-led setup may have no Stage 1 archetype before OI is fetched.
        # Probe a small, separate quote-anomaly lane without displacing core survivors.
        shortlisted_symbols = {opp.instrument.id.symbol for opp in stage2_shortlist}
        stage2_probes: list[Instrument] = []
        probe_overflow_symbols: set[str] = set()
        if probes_enabled:
            ranked_probes: list[tuple[tuple[int, Decimal, Decimal, str], Instrument]] = []
            for inst in selected_instruments:
                q = quotes_by_symbol[inst.id.symbol]
                if inst.id.symbol in shortlisted_symbols:
                    continue
                probe_rejection = self._probe_rejection_reason(q, target_direction)
                if probe_rejection is not None:
                    self._note(inst.id.symbol, "probe_admission", probe_rejection)
                    continue
                in_stage1_ready = self._feature_contract == "discovery_v2" and inst.id.symbol in self._stage1_ready_symbols
                in_vvi = self._feature_contract == "discovery_v2" and inst.id.symbol in self._vvi_symbols
                is_track_b_ready = in_stage1_ready or in_vvi
                additional_priority = self._additional_probe_priority(inst.id.symbol)
                min_probe_vol = Decimal("500000") if is_track_b_ready or additional_priority > ZERO else Decimal("1500000")
                if q.quote_volume_24h < min_probe_vol or q.spread_bps > Decimal("25"):
                    continue
                funding_signal = max(Decimal("0"), Decimal("-0.00005") - (q.funding_rate or ZERO)) if q.funding_rate is not None else ZERO
                basis_signal = max(ZERO, (q.basis_pct or ZERO) - Decimal("0.0008"))
                track_b_boost = max(Decimal("1000") if is_track_b_ready else ZERO, additional_priority)
                if is_track_b_ready and in_vvi:
                    track_b_boost += Decimal("500")
                if funding_signal <= ZERO and basis_signal <= ZERO and track_b_boost <= ZERO:
                    continue
                if in_stage1_ready and in_vvi:
                    probe_class = 3
                elif in_vvi or in_stage1_ready:
                    probe_class = 2
                elif additional_priority > ZERO:
                    probe_class = 1
                else:
                    probe_class = 0
                vvi_within_boost = Decimal("500") if in_vvi else ZERO
                raw_within_score = (
                    vvi_within_boost
                    + funding_signal * Decimal("100000")
                    + basis_signal * Decimal("10000")
                    + additional_priority
                )
                within_class_score = min(Decimal("999999"), raw_within_score) if raw_within_score.is_finite() else ZERO
                ranked_probes.append(((probe_class, within_class_score, q.quote_volume_24h, inst.id.symbol), inst))
            ranked_probes.sort(key=lambda item: (-item[0][0], -item[0][1], -item[0][2], item[0][3]))
            probe_limit = capacity.probe_limit
            st2_candidates: list[tuple[tuple[Decimal, Decimal, str], Instrument]] = []
            st2_bw055_candidates: list[tuple[tuple[Decimal, Decimal, str], Instrument]] = []
            if self._feature_contract == "discovery_v2" and target_direction is not Direction.SHORT:
                btc_st2 = btc_closed_history(btc_candles_1h, scan_started_at)
                if btc_st2:
                    non_crypto_syms = {
                        i.id.symbol
                        for i in instruments
                        if not i.trading or i.asset_class is not AssetClass.CRYPTO
                    }
                    st2_top10 = observed_top10_symbols(
                        list(quotes_by_symbol.values()),
                        excluded_symbols=non_crypto_syms,
                    )
                    for inst in selected_instruments:
                        sym = inst.id.symbol
                        if (
                            sym in shortlisted_symbols
                            or sym in st2_top10
                            or sym in ST2_EXCLUDED_INDEX_SYMBOLS
                            or sym in non_crypto_syms
                            or is_non_crypto_pegged(sym)
                            or not sym.endswith("USDT")
                        ):
                            continue
                        q = quotes_by_symbol[sym]
                        if self._probe_rejection_reason(q, target_direction) is not None:
                            continue
                        if (
                            not q.is_valid_book
                            or q.price_change_pct_24h is None
                            or not q.price_change_pct_24h.is_finite()
                            or q.quote_volume_24h < Decimal("500000")
                            or q.spread_bps > Decimal("25")
                        ):
                            continue
                        cached = candle_cache.get(sym)
                        if not cached or len(cached) < 2:
                            continue
                        hourly = closed_window(
                            cached[0], scan_started_at, ST2_HOUR, required=169, limit=169,
                        )
                        four_hour = closed_window(
                            cached[1], scan_started_at, 4 * ST2_HOUR, required=50, limit=240,
                        )
                        prequal, _ = evaluate_st2_ohlcv_prequal(
                            hourly, four_hour, btc_st2, check_turnover=True,
                        )
                        if prequal is not None:
                            st2_candidates.append(((prequal[0], q.quote_volume_24h, sym), inst))
                        else:
                            wide_prequal, _ = evaluate_st2_ohlcv_prequal(
                                hourly,
                                four_hour,
                                btc_st2,
                                check_turnover=True,
                                allow_macro_uptrend_bw_cap=BW055_UPTREND_MAX_BANDWIDTH,
                                quote_volume_24h=q.quote_volume_24h,
                            )
                            if wide_prequal is not None:
                                st2_bw055_candidates.append(
                                    ((wide_prequal[0], q.quote_volume_24h, sym), inst)
                                )
                    st2_candidates.sort(key=lambda item: (-item[0][0], -item[0][1], item[0][2]))
                    st2_bw055_candidates.sort(key=lambda item: (-item[0][0], -item[0][1], item[0][2]))

            rec_candidates: list[tuple[tuple[Decimal, Decimal, str], Instrument]] = []
            rec_admitted: list[Instrument] = []
            rec_admitted_ids: set[str] = set()
            rec_overflow_ids: list[str] = []
            if self._settings.early_recovery_enabled:
                for inst in selected_instruments:
                    sym = inst.id.symbol
                    if sym in shortlisted_symbols or sym not in self._recovery_ready_scores:
                        continue
                    q = quotes_by_symbol[sym]
                    probe_rejection = self._probe_rejection_reason(q, target_direction)
                    if probe_rejection is not None:
                        self._note(sym, "probe_admission", probe_rejection)
                        continue
                    if (
                        q.quote_volume_24h < self._early_recovery_policy.min_quote_volume_24h
                        or q.spread_bps > self._early_recovery_policy.max_spread_bps
                    ):
                        continue
                    rec_candidates.append(
                        ((self._recovery_ready_scores[sym], q.quote_volume_24h, sym), inst)
                    )
                rec_candidates.sort(key=lambda item: (-item[0][0], -item[0][1], item[0][2]))
                rec_cap = min(RECOVERY_PROBE_CAP, probe_limit)
                rec_admitted = [inst for _, inst in rec_candidates[:rec_cap]]
                rec_admitted_ids = {inst.id.symbol for inst in rec_admitted}
                rec_overflow_ids = [inst.id.symbol for _, inst in rec_candidates[rec_cap:]]

            hp_slots = max(0, probe_limit - len(rec_admitted))
            high_priority_baseline = [
                inst
                for key, inst in ranked_probes
                if key[0] >= 1 and inst.id.symbol not in rec_admitted_ids
            ]
            hp_admitted = high_priority_baseline[:hp_slots]
            used_probe_ids = rec_admitted_ids | {inst.id.symbol for inst in hp_admitted}

            st2_pool = [
                (key, inst) for key, inst in st2_candidates if inst.id.symbol not in used_probe_ids
            ]
            st2_slots = min(ST2_PROBE_CAP, max(0, probe_limit - len(used_probe_ids)))
            st2_admitted = [inst for _, inst in st2_pool[:st2_slots]]
            st2_overflow_items = st2_pool[st2_slots:]
            used_probe_ids |= {inst.id.symbol for inst in st2_admitted}

            st2_bw055_pool = [
                (key, inst)
                for key, inst in st2_bw055_candidates
                if inst.id.symbol not in used_probe_ids
            ]
            st2_bw055_slots = min(
                max(0, ST2_PROBE_CAP - len(st2_admitted)),
                max(0, probe_limit - len(used_probe_ids)),
            )
            st2_bw055_admitted = [inst for _, inst in st2_bw055_pool[:st2_bw055_slots]]
            used_probe_ids |= {inst.id.symbol for inst in st2_bw055_admitted}

            lp_slots = max(0, probe_limit - len(used_probe_ids))
            low_priority_baseline = [
                inst
                for key, inst in ranked_probes
                if key[0] == 0 and inst.id.symbol not in used_probe_ids
            ]
            lp_admitted = low_priority_baseline[:lp_slots]

            stage2_probes = rec_admitted + hp_admitted + st2_admitted + st2_bw055_admitted + lp_admitted
            final_probe_ids = {inst.id.symbol for inst in stage2_probes}

            if self._settings.early_recovery_enabled:
                no_rec_hp = [inst for key, inst in ranked_probes if key[0] >= 1][:probe_limit]
                no_rec_used = {inst.id.symbol for inst in no_rec_hp}
                no_rec_st2 = [
                    inst
                    for _, inst in st2_candidates
                    if inst.id.symbol not in no_rec_used
                ][: min(ST2_PROBE_CAP, max(0, probe_limit - len(no_rec_used)))]
                no_rec_used |= {inst.id.symbol for inst in no_rec_st2}
                no_rec_lp = [
                    inst
                    for key, inst in ranked_probes
                    if key[0] == 0 and inst.id.symbol not in no_rec_used
                ][: max(0, probe_limit - len(no_rec_used))]
                without_rec_baseline_ids = {
                    inst.id.symbol for inst in (no_rec_hp + no_rec_lp)
                }
                displaced_ids = [
                    inst.id.symbol
                    for _, inst in ranked_probes
                    if inst.id.symbol in without_rec_baseline_ids
                    and inst.id.symbol not in final_probe_ids
                ]
                self.scan_counts["recovery_stage1_ready"] = len(self._recovery_ready_scores)
                self.scan_counts["recovery_probe_admitted"] = len(rec_admitted)
                self.scan_counts["recovery_probe_cap_overflow"] = len(rec_overflow_ids)
                self.scan_counts["recovery_displaced_probes"] = len(displaced_ids)
                for s in rec_admitted_ids:
                    self._note(
                        s,
                        "recovery_allocation",
                        "admitted_within_cap",
                        cap=RECOVERY_PROBE_CAP,
                        score=self._recovery_ready_scores[s],
                    )
                for s in rec_overflow_ids:
                    self._note(
                        s,
                        "recovery_allocation",
                        "cap_overflow",
                        cap=RECOVERY_PROBE_CAP,
                        score=self._recovery_ready_scores[s],
                    )
                for s in displaced_ids:
                    self._note(
                        s,
                        "recovery_allocation",
                        "displaced_baseline_probe",
                        cap=RECOVERY_PROBE_CAP,
                    )

            if self._feature_contract == "discovery_v2":
                self.scan_counts["st2_ohlcv_ready"] = len(st2_candidates)
                self.scan_counts["st2_probe_admitted"] = len(st2_admitted)
                self.scan_counts["st2_bw055_ohlcv_ready"] = len(st2_bw055_candidates)
                self.scan_counts["st2_bw055_probe_admitted"] = len(st2_bw055_admitted)
                for key, inst in st2_pool[:st2_slots]:
                    self._note(
                        inst.id.symbol,
                        "st2_probe_allocation",
                        "admitted_within_cap",
                        cap=ST2_PROBE_CAP,
                        rs6=key[0],
                    )
                for key, inst in st2_bw055_pool[:st2_bw055_slots]:
                    self._note(
                        inst.id.symbol,
                        "st2_bw055_probe_allocation",
                        "admitted_within_cap",
                        cap=ST2_PROBE_CAP,
                        rs6=key[0],
                    )
                for key, inst in st2_overflow_items:
                    self._note(
                        inst.id.symbol,
                        "st2_probe_allocation",
                        "cap_overflow",
                        cap=ST2_PROBE_CAP,
                        rs6=key[0],
                    )
                total_unique_probes = len(
                    {inst.id.symbol for _, inst in ranked_probes}
                    | {inst.id.symbol for _, inst in rec_candidates}
                    | {inst.id.symbol for _, inst in st2_candidates}
                    | {inst.id.symbol for _, inst in st2_bw055_candidates}
                )
                self.scan_counts["stage2_probe_overflow"] = max(
                    0, total_unique_probes - len(stage2_probes)
                )

            probe_overflow_symbols = (
                {i.id.symbol for _, i in ranked_probes if i.id.symbol not in final_probe_ids}
                | set(rec_overflow_ids)
                | {i.id.symbol for _, i in st2_overflow_items}
            )
            if self._feature_contract == "discovery_v2" and target_direction is not Direction.SHORT:
                protected_probe_syms = frozenset(
                    rec_admitted_ids
                    | {i.id.symbol for i in st2_admitted}
                    | {i.id.symbol for i in st2_bw055_admitted}
                )
                overflow_1h = {
                    sym: bars[0]
                    for sym, bars in candle_cache.items()
                    if bars and len(bars) >= 1 and (sym in probe_overflow_symbols or sym in final_probe_ids)
                }
                self.last_stage2_regime_tail_shadow = evaluate_stage2_regime_tail_shadow(
                    btc_candles_1h=btc_candles_1h,
                    candle_cache_1h=overflow_1h,
                    quotes_by_symbol=quotes_by_symbol,
                    stage2_probe_symbols=[i.id.symbol for i in stage2_probes],
                    protected_probe_symbols=protected_probe_syms,
                    overflow_symbols=sorted(probe_overflow_symbols),
                    top10_symbols=effective_top10_gainers,
                    probe_limit=capacity.probe_limit,
                    reference_at=scan_started_at,
                    cap6_cooldown_symbols=self._stage2_cap6_cooldown_symbols,
                )
                shadow_tail = self.last_stage2_regime_tail_shadow
                if (
                    self._settings.stage2_cap6_tail_seat_enabled
                    and shadow_tail is not None
                    and shadow_tail.get("saturated") is True
                ):
                    tail_obj = shadow_tail.get("discretionary_tail")
                    cap6_obj = shadow_tail.get("regime_challenger_cap6")
                    tail_sym = tail_obj.get("symbol") if isinstance(tail_obj, dict) else None
                    cap6_sym = cap6_obj.get("symbol") if isinstance(cap6_obj, dict) else None
                    selected_by_sym = {inst.id.symbol: inst for inst in selected_instruments}
                    current_probe_syms = {inst.id.symbol for inst in stage2_probes}
                    if (
                        isinstance(tail_sym, str)
                        and isinstance(cap6_obj, dict)
                        and isinstance(cap6_sym, str)
                        and tail_sym in current_probe_syms
                        and tail_sym not in protected_probe_syms
                        and cap6_sym in selected_by_sym
                        and cap6_sym not in current_probe_syms
                        and cap6_sym not in shortlisted_symbols
                    ):
                        cap6_inst = selected_by_sym[cap6_sym]
                        stage2_probes = [
                            cap6_inst if inst.id.symbol == tail_sym else inst
                            for inst in stage2_probes
                        ]
                        probe_overflow_symbols = (probe_overflow_symbols - {cap6_sym}) | {tail_sym}
                        shadow_tail["cap6_promoted_live"] = True
                        shadow_tail["cap6_promoted_symbol"] = cap6_sym
                        shadow_tail["cap6_displaced_tail_symbol"] = tail_sym
                        shadow_tail["cap6_qualified_live"] = False
                        shadow_tail["zero_live_admission_impact"] = False
                        self._note(
                            cap6_sym,
                            "stage2_cap6_tail_allocation",
                            "promoted_live_seat",
                            displaced=tail_sym,
                            btc_regime=shadow_tail.get("btc_regime"),
                            rs6_pp=cap6_obj.get("rs6_pp"),
                            abs_6h_pct=cap6_obj.get("abs_6h_pct"),
                        )
                        self._note(
                            tail_sym,
                            "stage2_cap6_tail_allocation",
                            "displaced_by_cap6",
                            promoted=cap6_sym,
                        )
        self.scan_counts["stage2_probes"] = len(stage2_probes)
        self.scan_counts["stage2_rollover_admitted"] = (
            max(0, len(stage2_probes) - DISCOVERY_PROBE_LIMIT) if capacity.rollover_slots else 0
        )
        self.scan_counts["stage2_unused_budget"] = capacity.budget - len(stage2_shortlist) - len(stage2_probes)
        admitted = shortlisted_symbols | {inst.id.symbol for inst in stage2_probes}
        self._stage2_enriched_symbols = frozenset(admitted)
        for cached_symbol in list(candle_cache):
            if cached_symbol not in admitted:
                candle_cache.pop(cached_symbol, None)
        for inst in selected_instruments:
            self._note(inst.id.symbol, "stage2", "admitted" if inst.id.symbol in admitted else "not_admitted",
                       structural_ready=inst.id.symbol in self._stage1_ready_symbols,
                       vvi_ignition=inst.id.symbol in self._vvi_symbols,
                       additional_probe_priority=self._additional_probe_priority(inst.id.symbol),
                       probe_overflow=inst.id.symbol in probe_overflow_symbols,
                       allocation_policy=capacity.policy, probe_limit=capacity.probe_limit,
                       allocation_lane=("shortlist" if inst.id.symbol in shortlisted_symbols else
                                        "probe" if inst.id.symbol in admitted else "not_admitted"))

        if self._continuation_context is not None and hasattr(self._continuation_context, "set_budget"):
            self._continuation_context.set_budget(56 + len(selected_instruments)*5
                                                  + (len(stage2_shortlist)+len(stage2_probes))*4)
        # Stage 2: Deep Derivatives Enrichment ONLY for surviving shortlist
        deep_instruments = list({i.id.symbol:i for i in (
            *(opp.instrument for opp in stage2_shortlist), *stage2_probes
        )}.values())
        if self._settings.kinetic_ignition_v33_enabled:
            self.scan_counts["stage2_quote_refresh_requests"] = 0
            quote_decision_at = (await self._recovery_clock(None) if self._recovery_clock is not None
                                 else self._decision_at or self._evaluated_at or datetime.now(UTC))
            quotes_by_symbol, requested = await refresh_deep_quotes(market, deep_instruments, quotes_by_symbol, quote_decision_at)
            self.scan_counts["stage2_quote_refresh_requests"] += int(requested)
        stage2_semaphore = asyncio.Semaphore(ENRICHMENT_CONCURRENCY)
        self.scan_counts["stage2_derivatives_attempted"] = 0
        self.scan_counts["stage2_derivatives_unavailable"] = 0

        async def enrich_opportunity(opp: CryptoOpportunity) -> CryptoOpportunity | None:
            if derivatives_port is None:
                return opp
            if opp.instrument.id.symbol not in candle_cache:
                self._note(opp.instrument.id.symbol, "stage2", "enrichment_inputs_unavailable")
                return None
            async with stage2_semaphore:
                try:
                    self.scan_counts["stage2_derivatives_attempted"] += 1
                    deriv_res = await asyncio.wait_for(
                        derivatives_port.derivatives_snapshot(opp.instrument), timeout=15.0
                    )
                    if not isinstance(deriv_res, DerivativesSnapshot) or deriv_res.degraded_telemetry:
                        self.scan_counts["stage2_derivatives_unavailable"] += 1
                        self._note(opp.instrument.id.symbol, "stage2", "derivatives_unavailable")
                        return None
                    is_mandatory_deriv_setup = (
                        opp.direction == Direction.SHORT
                        or opp.setup_label in (
                            SetupLabel.OI_ACCUMULATION_LONG,
                            SetupLabel.SHORT_SQUEEZE_ABSORPTION_LONG,
                            SetupLabel.FUNDING_SQUEEZE_SPRING_LONG,
                        )
                    )
                    if isinstance(deriv_res, DerivativesSnapshot):
                        if (
                            deriv_res.degraded_telemetry
                            or (
                                deriv_res.open_interest_change_7d is None
                                and opp.setup_label
                                not in (
                                    SetupLabel.BREAKDOWN_RETEST_SHORT,
                                    SetupLabel.RECOVERY_RECLAIM_LONG,
                                )
                            )
                        ) and is_mandatory_deriv_setup:
                            log.warning(
                                "candidate_dropped_due_to_degraded_stage2_telemetry",
                                symbol=opp.instrument.id.symbol,
                            )
                            return None
                        cached_c = candle_cache.get(opp.instrument.id.symbol)
                        if cached_c is not None:
                            c1h_cached = cached_c[0]
                            c4h_cached = cached_c[1]
                            c1w_cached = cached_c[2] if len(cached_c) > 2 else ()
                            if (opp.setup_label is SetupLabel.BREAKDOWN_RETEST_SHORT
                                    and self._continuation_context is not None):
                                self._continuation_current[opp.instrument.id.symbol] = await self._continuation_context.get(
                                    opp.instrument, quotes_by_symbol[opp.instrument.id.symbol], c1h_cached, c4h_cached,
                                )
                            if self._recovery_clock is not None:
                                self._recovery_decision_at[opp.instrument.id.symbol] = await self._recovery_clock(
                                    opp.instrument
                                )
                            res_enriched = await self._evaluate_single(
                                inst=opp.instrument,
                                quote=quotes_by_symbol[opp.instrument.id.symbol],
                                market=market,
                                derivatives_port=None,
                                btc_candles=btc_candles_1h,
                                macro_context=macro_context,
                                mode=mode,
                                target_direction=target_direction,
                                is_btc_cascade=is_btc_cascade,
                                btc_ret_1h=btc_ret_1h,
                                min_score=min_score,
                                is_discovery_tier=opp.is_discovery_tier,
                                preloaded_candles=(c1h_cached, c4h_cached, c1w_cached),
                                explicit_derivatives=deriv_res,
                            )
                            return res_enriched[0] if res_enriched else None
                    self._note(opp.instrument.id.symbol, "stage2", "enrichment_inputs_unavailable")
                    return None
                except Exception as exc:
                    self.scan_counts["stage2_derivatives_unavailable"] += 1
                    self._note(opp.instrument.id.symbol, "stage2", "enrichment_failed", error=type(exc).__name__)
                    log.warning(
                        "candidate_dropped_due_to_degraded_stage2_telemetry",
                        symbol=opp.instrument.id.symbol,
                        error=str(exc),
                    )
                    return None

        async def enrich_probe(inst: Instrument) -> CryptoOpportunity | None:
            if derivatives_port is None:
                return None
            cached_c = candle_cache.get(inst.id.symbol)
            if cached_c is None:
                self._note(inst.id.symbol, "stage2", "enrichment_inputs_unavailable")
                return None
            async with stage2_semaphore:
                try:
                    self.scan_counts["stage2_derivatives_attempted"] += 1
                    deriv_res = await asyncio.wait_for(
                        derivatives_port.derivatives_snapshot(inst), timeout=15.0
                    )
                    if not isinstance(deriv_res, DerivativesSnapshot) or deriv_res.degraded_telemetry:
                        self.scan_counts["stage2_derivatives_unavailable"] += 1
                        self._note(inst.id.symbol, "stage2", "derivatives_unavailable")
                        return None
                    if self._recovery_clock is not None:
                        self._recovery_decision_at[inst.id.symbol] = await self._recovery_clock(inst)
                    res_enriched = await self._evaluate_single(
                        inst=inst,
                        quote=quotes_by_symbol[inst.id.symbol],
                        market=market,
                        derivatives_port=None,
                        btc_candles=btc_candles_1h,
                        macro_context=macro_context,
                        mode=mode,
                        target_direction=target_direction,
                        is_btc_cascade=is_btc_cascade,
                        btc_ret_1h=btc_ret_1h,
                        min_score=min_score,
                        is_discovery_tier=inst.id.symbol in discovery_tier_set,
                        preloaded_candles=cached_c,
                        explicit_derivatives=deriv_res,
                    )
                    return res_enriched[0] if res_enriched else None
                except Exception as exc:
                    self.scan_counts["stage2_derivatives_unavailable"] += 1
                    self._note(inst.id.symbol, "stage2", "enrichment_failed", error=type(exc).__name__)
                    log.warning("stage2_probe_failed", symbol=inst.id.symbol, error=str(exc))
                    return None

        enriched_results = await asyncio.gather(
            *(enrich_opportunity(opp) for opp in stage2_shortlist),
            *(enrich_probe(inst) for inst in stage2_probes),
            return_exceptions=True,
        )
        finalist_1h_tail: dict[str, Sequence[Candle]] = {
            sym: tuple(bars[0][-30:])
            for sym, bars in candle_cache.items()
            if bars and bars[0]
        }
        candle_cache.clear()
        continuation_publication_at = None
        if self._continuation_context is not None and any(
            isinstance(item, CryptoOpportunity)
            and item.setup_label is SetupLabel.BREAKDOWN_RETEST_SHORT
            for item in enriched_results
        ):
            continuation_publication_at = await self._continuation_context.publication_time()
        recovery_publication_at = None
        if (self._recovery_clock is not None or self._settings.early_recovery_enabled) and any(
            isinstance(item, CryptoOpportunity)
            for item in enriched_results
        ):
            recovery_publication_at = (
                await self._recovery_clock(None)
                if self._recovery_clock is not None
                else (self._evaluated_at or datetime.now(UTC))
            )

        opportunities: list[CryptoOpportunity] = []
        if self._settings.kinetic_ignition_v33_enabled:
            quote_publication_at = recovery_publication_at or self._decision_at or self._evaluated_at or datetime.now(UTC)
            quotes_by_symbol, requested = await refresh_deep_quotes(market, deep_instruments, quotes_by_symbol, quote_publication_at)
            self.scan_counts["stage2_quote_refresh_requests"] += int(requested)
        stage2_symbols = [opp.instrument.id.symbol for opp in stage2_shortlist] + [inst.id.symbol for inst in stage2_probes]
        for symbol, enriched in zip(stage2_symbols, enriched_results, strict=True):
            if not isinstance(enriched, CryptoOpportunity):
                self._note(symbol, "stage2", "enrichment_unavailable_or_no_setup")
            if isinstance(enriched, CryptoOpportunity):
                opp = enriched
                if opp.setup_label is SetupLabel.BREAKDOWN_RETEST_SHORT:
                    if continuation_publication_at is not None and not publication_inputs_current(
                        opp.continuation_evidence, continuation_publication_at
                    ):
                        self._note(symbol, "publication", "publication:stale_continuation_inputs")
                        continue
                    continuation_reasons = publication_rejection_reasons(opp, coi_score=effective_coi)
                    if continuation_reasons:
                        for reason in continuation_reasons:
                            self._note(symbol, "publication", "publication:" + reason)
                        continue
                if opp.setup_label is SetupLabel.RECOVERY_RECLAIM_LONG and (
                    self._settings.early_recovery_enabled or opp.recovery_evidence is not None
                ):
                    pub_check_now = recovery_publication_at or self._evaluated_at or datetime.now(UTC)
                    if not recovery_publication_inputs_current(opp.recovery_evidence, pub_check_now):
                        self._note(symbol, "publication", "publication:stale_recovery_inputs")
                        continue
                if not valid_execution_prices(opp.direction, opp.suggested_entry, opp.suggested_stop, opp.suggested_targets):
                    self._note(symbol, "publication", "publication:invalid_execution_prices")
                    continue
                self._note(symbol, "pre_publication", "evaluated", candidate=opp.as_dict())
                eff_score = opp.conviction if opp.conviction is not None else opp.score
                if min_score is not None:
                    if eff_score < min_score:
                        self._note(symbol, "publication", "requested_score_floor")
                        continue
                if enforce_quality or min_score is None:
                    q_cur = quotes_by_symbol.get(symbol)
                    ref_at = (
                        recovery_publication_at
                        or self._decision_at
                        or self._evaluated_at
                        or datetime.now(UTC)
                    )
                    reasons = publication_rejection_reasons(
                        opp,
                        coi_score=effective_coi,
                        top_gainer_symbols=effective_top10_gainers,
                        quote=q_cur,
                        reference_at=ref_at,
                    )
                    if reasons:
                        rescued = False
                        g2_families = (
                            RECOVERY_GRADUATION_FAMILIES
                            if self._settings.coil_trigger_15m_recovery_graduation_enabled
                            else EXTENDED_COIL_FAMILIES
                        )
                        trigger_ctx = self._coil_trigger_context.get(symbol)
                        if (
                            trigger_ctx is not None
                            and self._settings.coil_trigger_15m_futures_hold_enabled
                            and opp.direction is Direction.LONG
                            and opp.setup_label in (g2_families | GRADUATION_COMPATIBLE_BREAKOUT_LABELS)
                            and len(opp.checklist) == 5
                            and all(item[1] is True for item in opp.checklist)
                            and set(reasons).issubset(
                                {
                                    "kinetic_live_entry_extension",
                                    "kinetic_live_payoff_unavailable",
                                    "wait_for_retest_only_non_actionable",
                                    "checklist_consensus_below_5_of_5",
                                }
                            )
                            and (
                                "checklist_consensus_below_5_of_5" not in reasons
                                or (
                                    opp.checklist_verification is not None
                                    and opp.checklist_verification.passed_count >= 4
                                    and opp.checklist_verification.derivatives_positioning
                                )
                            )
                        ):
                            _bars_ctx, _spot_ctx, frozen_trig = trigger_ctx
                            live_px = (
                                q_cur.ask
                                if (q_cur is not None and q_cur.is_valid_book)
                                else opp.current_price
                            )
                            if (
                                frozen_trig.is_finite()
                                and frozen_trig > Decimal("0")
                                and live_px.is_finite()
                                and Decimal("0") < live_px <= frozen_trig * MAX_HOLD_EXTENSION_RATIO
                            ):
                                self._note(
                                    symbol,
                                    "publication",
                                    "publication:confirmed_trigger_handoff_for_g2",
                                    original_reasons=list(reasons),
                                )
                                opp = replace(
                                    opp,
                                    publication_lane="WATCHLIST_COIL",
                                    kinetic_reason=f"confirmed_trigger_handoff_for_g2({opp.kinetic_reason or 'coil'})",
                                )
                                rescued = True
                        if (
                            not rescued
                            and self._settings.kinetic_ignition_v33_enabled
                            and opp.direction is Direction.LONG
                            and opp.publication_lane == "ON_RADAR"
                            and opp.setup_label in g2_families
                            and len(opp.checklist) == 5
                            and all(item[1] is True for item in opp.checklist)
                            and set(reasons).issubset(
                                {
                                    "kinetic_live_entry_extension",
                                    "kinetic_live_payoff_unavailable",
                                    "checklist_consensus_below_5_of_5",
                                }
                            )
                            and opp.breakout_trigger is not None
                            and len(opp.suggested_targets) >= 2
                            and has_graduatable_trigger_room(
                                opp.breakout_trigger,
                                opp.suggested_targets[0],
                                opp.suggested_targets[1],
                            )
                        ):
                            live_px = (
                                q_cur.mid
                                if (q_cur is not None and q_cur.is_valid_book)
                                else opp.current_price
                            )
                            if (
                                live_px.is_finite()
                                and Decimal("0") < live_px <= opp.breakout_trigger * Decimal("1.005")
                            ):
                                staged_opp = replace(
                                    opp,
                                    publication_lane="WATCHLIST_COIL",
                                    kinetic_reason=f"kinetic_extension_staged_for_g2({opp.kinetic_reason or 'coil'})",
                                )
                                fallback_reasons = publication_rejection_reasons(
                                    staged_opp,
                                    coi_score=effective_coi,
                                    top_gainer_symbols=effective_top10_gainers,
                                    quote=q_cur,
                                    reference_at=ref_at,
                                )
                                if not fallback_reasons and is_actionable_watchlist_coil(
                                    staged_opp.as_dict()
                                ):
                                    self._note(
                                        symbol,
                                        "publication",
                                        "publication:staged_to_watchlist_for_g2",
                                        original_reasons=list(reasons),
                                    )
                                    opp = staged_opp
                                    rescued = True
                        if not rescued:
                            for reason in reasons:
                                self._note(symbol, "publication", "publication:" + reason)
                            continue
                if target_direction is not None and opp.direction is not target_direction:
                    self._note(symbol, "publication", "direction_filter")
                    continue
                opportunities.append(opp)

        if self._settings.bearish_continuation_enabled and self._continuation_context is not None:
            self.scan_counts["continuation_refresh_requests"] = sum(int(c.get("refresh_requests", 0)) for c in self._continuation_current.values())
            self.scan_counts["continuation_refresh_weight"] = sum(int(c.get("refresh_weight", 0)) for c in self._continuation_current.values())
        if self._feature_contract == "discovery_v2":
            self.scan_counts["ready_waiting_activation"] = len(self._ready_waiting_symbols)
            self.scan_counts["emerging_rs_count"] = len(self._emerging_symbols)

        # Enrich deduplicated finalists with Market-Leadership + Smart-Money Flow metrics under a
        # single shared wall-clock deadline (8s) so optional Spot/Positioning I/O can never stall
        # scan publication. Meter all extra requests into scan_counts and the weight budget log.
        lf_finalists_considered = 0
        lf_pos_requests = 0
        lf_spot_requests = 0
        lf_timed_out = 0
        lf_elapsed_ms = 0
        if opportunities:
            lf_started_mono = asyncio.get_running_loop().time()
            lf_reference_at = (
                recovery_publication_at
                or self._decision_at
                or self._evaluated_at
                or datetime.now(UTC)
            )
            finalist_inst_order: list[Instrument] = []
            seen_lf_syms: set[str] = set()
            for cand in sorted(
                opportunities,
                key=lambda o: (
                    0 if o.publication_lane != "WATCHLIST_COIL" else 1,
                    -float(o.score),
                    o.instrument.id.symbol,
                ),
            ):
                sym = cand.instrument.id.symbol
                if sym not in seen_lf_syms:
                    seen_lf_syms.add(sym)
                    finalist_inst_order.append(cand.instrument)
            fetch_insts = finalist_inst_order[:24]
            lf_finalists_considered = len(fetch_insts)
            pos_fn = (
                getattr(derivatives_port, "smart_money_positioning", None)
                if derivatives_port is not None
                else None
            )
            spot_fn = getattr(market, "spot_candles", None)
            pos_by_symbol: dict[str, SmartMoneyPositioning | None] = {}
            spot_by_symbol: dict[str, Sequence[Candle]] = {}

            def _parse_iso_opt(raw: Any) -> datetime | None:
                if not isinstance(raw, str) or not raw.strip():
                    return None
                try:
                    dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
                    return dt.astimezone(UTC) if dt.tzinfo is not None else None
                except ValueError:
                    return None

            if fetch_insts and (callable(pos_fn) or callable(spot_fn)):
                lf_sem = asyncio.Semaphore(6)
                queued_timeout_check = getattr(market, "was_lf_queued_timeout", None)
                record_queued_timeout = getattr(market, "record_lf_queued_timeout", None)
                started_syms: set[str] = set()

                async def _fetch_lf_extras(
                    inst: Instrument,
                ) -> tuple[str, SmartMoneyPositioning | None, Sequence[Candle]]:
                    nonlocal lf_pos_requests, lf_spot_requests
                    sym = inst.id.symbol
                    pos_obj: SmartMoneyPositioning | None = None
                    spot_bars: Sequence[Candle] = ()
                    async with lf_sem:
                        if callable(queued_timeout_check) and (await queued_timeout_check(inst)) is True:
                            raise asyncio.CancelledError
                        started_syms.add(sym)
                        if callable(pos_fn):
                            lf_pos_requests += 1
                            try:
                                raw_pos = await asyncio.wait_for(pos_fn(inst), timeout=3.5)
                                if isinstance(raw_pos, SmartMoneyPositioning):
                                    pos_obj = raw_pos
                                elif isinstance(raw_pos, dict):
                                    top_r = raw_pos.get("top_trader_ls_ratio")
                                    glob_r = raw_pos.get("global_ls_ratio")
                                    if isinstance(top_r, (int, float)) and isinstance(glob_r, (int, float)):
                                        prev_top = raw_pos.get("top_trader_prev_6h_ratio")
                                        prev_glob = raw_pos.get("global_prev_6h_ratio")
                                        pos_obj = SmartMoneyPositioning(
                                            top_trader_ls_ratio=float(top_r),
                                            global_ls_ratio=float(glob_r),
                                            top_trader_prev_6h_ratio=(
                                                float(prev_top)
                                                if isinstance(prev_top, (int, float))
                                                else None
                                            ),
                                            global_prev_6h_ratio=(
                                                float(prev_glob)
                                                if isinstance(prev_glob, (int, float))
                                                else None
                                            ),
                                            observed_at=_parse_iso_opt(raw_pos.get("observed_at")),
                                            oldest_observed_at=_parse_iso_opt(
                                                raw_pos.get("oldest_observed_at")
                                            ),
                                            prev_6h_observed_at=_parse_iso_opt(
                                                raw_pos.get("prev_6h_observed_at")
                                            ),
                                        )
                            except Exception:
                                pos_obj = None
                        if callable(spot_fn):
                            lf_spot_requests += 1
                            try:
                                raw_spot = await asyncio.wait_for(
                                    spot_fn(inst, "1h", 8), timeout=3.5
                                )
                                if isinstance(raw_spot, Sequence):
                                    spot_bars = raw_spot
                            except Exception:
                                spot_bars = ()
                    return sym, pos_obj, spot_bars

                task_by_inst = [
                    (inst, asyncio.create_task(_fetch_lf_extras(inst)))
                    for inst in fetch_insts
                ]
                tasks = [t for _, t in task_by_inst]
                done, pending = await asyncio.wait(tasks, timeout=8.0)
                if pending:
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    if callable(record_queued_timeout):
                        for inst, task in task_by_inst:
                            if task in pending and inst.id.symbol not in started_syms:
                                await record_queued_timeout(inst)
                lf_timed_out = sum(1 for task in tasks if task.cancelled())
                for task in done:
                    if not task.cancelled() and task.exception() is None:
                        sym, pos_obj, spot_bars = task.result()
                        pos_by_symbol[sym] = pos_obj
                        spot_by_symbol[sym] = spot_bars

            enriched_lf_opps: list[CryptoOpportunity] = []
            for opp in opportunities:
                sym = opp.instrument.id.symbol
                perp_1h: Sequence[Candle] = finalist_1h_tail.get(sym, ())
                lf = compute_leadership_flow(
                    direction=opp.direction,
                    perp_candles_1h=perp_1h,
                    btc_candles_1h=btc_candles_1h,
                    reference_at=lf_reference_at,
                    spot_candles_1h=spot_by_symbol.get(sym),
                    positioning=pos_by_symbol.get(sym),
                )
                enriched_lf_opps.append(
                    replace(opp, leadership_flow=lf) if lf is not None else opp
                )
            opportunities = enriched_lf_opps
            lf_elapsed_ms = int((asyncio.get_running_loop().time() - lf_started_mono) * 1000)

        # Estimate & Log Binance API request weight (including metered leadership-flow enrichment)
        w_stage0 = 56
        w_stage1 = len(selected_instruments) * 5 + 2
        w_stage2 = (len(stage2_shortlist) + len(stage2_probes)) * 4 if derivatives_port is not None else 0
        quote_refresh_weight = self.scan_counts.get("stage2_quote_refresh_requests", 0) * 55
        # Positioning hits 2 endpoints (w=1 each -> 2); Spot 1h klines (limit=8) has w=2
        lf_enrichment_weight = lf_pos_requests * 2 + lf_spot_requests * 2
        self.scan_counts["lf_finalists_considered"] = lf_finalists_considered
        self.scan_counts["lf_positioning_requests"] = lf_pos_requests
        self.scan_counts["lf_spot_requests"] = lf_spot_requests
        self.scan_counts["lf_enrichment_timed_out"] = lf_timed_out
        self.scan_counts["lf_enrichment_weight"] = lf_enrichment_weight
        total_scan_weight = w_stage0 + w_stage1 + w_stage2 + quote_refresh_weight + lf_enrichment_weight
        log.info(
            "binance_scan_weight_budget",
            total_estimated_weight=total_scan_weight,
            rate_limit_ceiling=2400,
            target_budget=1300,
            stage0_weight=w_stage0,
            stage1_symbols=len(selected_instruments),
            stage1_weight=w_stage1,
            stage2_candidates=len(stage2_shortlist) + len(stage2_probes),
            stage2_probes=len(stage2_probes),
            stage2_weight=w_stage2,
            quote_refresh_weight=quote_refresh_weight,
            lf_finalists_considered=lf_finalists_considered,
            lf_positioning_requests=lf_pos_requests,
            lf_spot_requests=lf_spot_requests,
            lf_enrichment_timed_out=lf_timed_out,
            lf_enrichment_weight=lf_enrichment_weight,
            lf_enrichment_elapsed_ms=lf_elapsed_ms,
        )

        # Legacy conviction vs leadership-flow ranking (default: shadow-only so slot selection
        # remains governed by legacy ordering until shadow evidence proves net-R improvement).
        def _checklist_multiplier(o: CryptoOpportunity) -> float:
            if o.checklist_verification is not None:
                passed = o.checklist_verification.passed_count
                if passed == 5:
                    return 1.08  # 5-system institutional consensus
                if passed == 4:
                    return 1.04  # 4-system consensus
                if passed == 3:
                    return 1.00  # Baseline 3-system confluence
                if passed == 2:
                    return 0.88  # Only 2 systems passed
                return 0.75  # 1 system passed
            return 1.0

        def _legacy_conviction(o: CryptoOpportunity) -> float:
            base = (
                float(o.conviction)
                if o.conviction is not None
                else float(o.estimated_win_rate_pct) * 0.4 + float(o.score) * 0.6
            )
            return base * _checklist_multiplier(o)

        def _flow_conviction_key(o: CryptoOpportunity) -> tuple[int, float, float]:
            lf_score = extract_leadership_flow_score(o.leadership_flow)
            if lf_score is not None:
                return (1, lf_score * _checklist_multiplier(o), _legacy_conviction(o))
            return (0, 0.0, _legacy_conviction(o))

        use_flow_ranking = self._settings.leadership_flow_ranking_enabled
        effective_top_n = top_n if top_n is not None else 16
        graduatable_watch_families = (
            RECOVERY_GRADUATION_FAMILIES
            if self._settings.early_recovery_enabled
            else EXTENDED_COIL_FAMILIES
        )

        # Regime-aware desk allocation caps governed by COI
        if effective_coi is not None and effective_coi >= COI_OVEREXTENDED_THRESHOLD:
            desk_max_shorts = 8
            desk_max_longs = 8
        elif effective_coi is not None and effective_coi <= COI_OVERSOLD_THRESHOLD:
            desk_max_shorts = 3
            desk_max_longs = max(1, effective_top_n - desk_max_shorts)
        else:
            desk_max_shorts = 6
            desk_max_longs = 12

        def _curate_pool(
            pool: Sequence[CryptoOpportunity],
            *,
            rank_by_flow: bool,
        ) -> tuple[list[CryptoOpportunity], list[CryptoOpportunity], list[CryptoOpportunity], list[CryptoOpportunity]]:
            longs_p = [o for o in pool if o.direction is Direction.LONG]
            shorts_p = [o for o in pool if o.direction is Direction.SHORT]
            if rank_by_flow:
                longs_p.sort(
                    key=lambda o: (
                        1 if o.publication_lane == "ON_RADAR" else 0,
                        _flow_conviction_key(o),
                    ),
                    reverse=True,
                )
                shorts_p.sort(key=_flow_conviction_key, reverse=True)
            else:
                longs_p.sort(
                    key=lambda o: (
                        1 if o.publication_lane == "ON_RADAR" else 0,
                        _legacy_conviction(o),
                    ),
                    reverse=True,
                )
                shorts_p.sort(key=_legacy_conviction, reverse=True)

            seen_b: set[str] = set()
            d_longs: list[CryptoOpportunity] = []
            for o in longs_p:
                if o.instrument.base_asset not in seen_b:
                    seen_b.add(o.instrument.base_asset)
                    d_longs.append(o)
            d_shorts: list[CryptoOpportunity] = []
            for o in shorts_p:
                if o.instrument.base_asset not in seen_b:
                    seen_b.add(o.instrument.base_asset)
                    d_shorts.append(o)

            r_longs = [o for o in d_longs if o.publication_lane != "WATCHLIST_COIL"]
            w_longs = [o for o in d_longs if o.publication_lane == "WATCHLIST_COIL"]

            def _wl_prio(o: CryptoOpportunity) -> tuple[int, int, int, float, float]:
                trig = o.breakout_trigger
                t1 = o.suggested_targets[0] if len(o.suggested_targets) >= 1 else None
                t2 = o.suggested_targets[1] if len(o.suggested_targets) >= 2 else None
                is_armed_g2 = int(
                    o.setup_label in graduatable_watch_families
                    and trig is not None
                    and trig > Decimal("0")
                    and o.current_price <= trig * MAX_ARMED_WATCH_EXTENSION_RATIO
                    and has_graduatable_trigger_room(
                        trig,
                        t1,
                        t2,
                        require_target_2=len(o.suggested_targets) >= 2,
                    )
                )
                near_trigger_band = 0
                trig_dist_abs = 0.25
                if trig is not None and trig > Decimal("0") and o.current_price > Decimal("0"):
                    signed_dist = float((trig - o.current_price) / o.current_price)
                    trig_dist_abs = abs(signed_dist)
                    if -0.025 <= signed_dist <= 0.060:
                        near_trigger_band = 1
                if rank_by_flow:
                    lf_sc = extract_leadership_flow_score(o.leadership_flow)
                    if lf_sc is not None:
                        return (
                            is_armed_g2,
                            near_trigger_band,
                            1,
                            lf_sc - 25.0 * min(trig_dist_abs, 0.25),
                            _legacy_conviction(o),
                        )
                va6 = 1.0
                kin_reason = str(o.kinetic_reason or "")
                if "va6=" in kin_reason:
                    try:
                        parsed_va6 = float(kin_reason.split("va6=")[1].split(")")[0].split(",")[0])
                        if parsed_va6 == parsed_va6:
                            va6 = min(max(parsed_va6, 0.3), 3.0)
                    except (ValueError, IndexError):
                        va6 = 1.0
                readiness_momentum_score = (
                    -100.0 * min(trig_dist_abs, 0.25)
                    + 40.0 * float(o.residual_return_24h)
                    + 4.0 * (va6 - 1.0)
                )
                return (is_armed_g2, near_trigger_band, 0, readiness_momentum_score, _legacy_conviction(o))

            w_longs.sort(key=_wl_prio, reverse=True)

            if target_direction is None:
                max_s = min(desk_max_shorts, len(d_shorts))
                max_rl = min(min(desk_max_longs, effective_top_n - max_s), len(r_longs))
                live_r = r_longs[:max_rl] + d_shorts[:max_s]
                if rank_by_flow:
                    live_r.sort(key=_flow_conviction_key, reverse=True)
                else:
                    live_r.sort(key=_legacy_conviction, reverse=True)
                live_r = live_r[:effective_top_n]
                if self._settings.kinetic_ignition_v33_enabled:
                    selected = live_r + w_longs[:16]
                else:
                    rem = max(0, min(desk_max_longs, effective_top_n - max_s) - len(r_longs[:max_rl]))
                    selected = (live_r + w_longs[:rem])[:effective_top_n]
            elif target_direction is Direction.LONG:
                if self._settings.kinetic_ignition_v33_enabled:
                    selected = r_longs[:effective_top_n] + w_longs[:16]
                else:
                    selected = d_longs[:effective_top_n]
            else:
                selected = d_shorts[:effective_top_n]
            return selected, d_longs, d_shorts, w_longs

        final_opps, deduped_longs, deduped_shorts, final_wl = _curate_pool(
            opportunities, rank_by_flow=use_flow_ranking
        )
        # Always persist a complete, deterministic per-scan shadow comparison on the exact same
        # qualified pool & desk caps (including displaced/promoted candidates, ranks & ask room).
        if opportunities:
            shadow_opps, sh_longs, sh_shorts, shadow_wl = _curate_pool(
                opportunities, rank_by_flow=not use_flow_ranking
            )
            legacy_sel = shadow_opps if use_flow_ranking else final_opps
            flow_sel = final_opps if use_flow_ranking else shadow_opps
            leg_longs = sh_longs if use_flow_ranking else deduped_longs
            leg_shorts = sh_shorts if use_flow_ranking else deduped_shorts
            leg_wl = shadow_wl if use_flow_ranking else final_wl
            fl_longs = deduped_longs if use_flow_ranking else sh_longs
            fl_shorts = deduped_shorts if use_flow_ranking else sh_shorts
            fl_wl = final_wl if use_flow_ranking else shadow_wl

            legacy_radar_pool = sorted(
                [o for o in (*leg_longs, *leg_shorts) if o.publication_lane != "WATCHLIST_COIL"],
                key=_legacy_conviction,
                reverse=True,
            )
            flow_radar_pool = sorted(
                [o for o in (*fl_longs, *fl_shorts) if o.publication_lane != "WATCHLIST_COIL"],
                key=_flow_conviction_key,
                reverse=True,
            )
            legacy_radar_ranks = {
                o.instrument.id.symbol: idx for idx, o in enumerate(legacy_radar_pool, start=1)
            }
            flow_radar_ranks = {
                o.instrument.id.symbol: idx for idx, o in enumerate(flow_radar_pool, start=1)
            }
            legacy_wl_ranks = {
                o.instrument.id.symbol: idx for idx, o in enumerate(leg_wl, start=1)
            }
            flow_wl_ranks = {
                o.instrument.id.symbol: idx for idx, o in enumerate(fl_wl, start=1)
            }

            legacy_radar = [o.instrument.id.symbol for o in legacy_sel if o.publication_lane != "WATCHLIST_COIL"]
            flow_radar = [o.instrument.id.symbol for o in flow_sel if o.publication_lane != "WATCHLIST_COIL"]
            legacy_wl = [o.instrument.id.symbol for o in legacy_sel if o.publication_lane == "WATCHLIST_COIL"]
            flow_wl = [o.instrument.id.symbol for o in flow_sel if o.publication_lane == "WATCHLIST_COIL"]
            legacy_sel_syms = {o.instrument.id.symbol for o in legacy_sel}
            flow_sel_syms = {o.instrument.id.symbol for o in flow_sel}

            shadow_candidates: list[dict[str, Any]] = []
            for o in opportunities:
                sym = o.instrument.id.symbol
                is_wl = o.publication_lane == "WATCHLIST_COIL"
                route = "WATCHLIST_COIL" if is_wl else "DIRECT_CORE"
                q_lf = quotes_by_symbol.get(sym)
                ask_dec = (
                    q_lf.ask
                    if (q_lf is not None and q_lf.is_valid_book and q_lf.ask > ZERO)
                    else None
                )
                t1_dec = o.suggested_targets[0] if len(o.suggested_targets) >= 1 else None
                t2_dec = o.suggested_targets[1] if len(o.suggested_targets) >= 2 else None
                rr_24 = compute_ask_net_rr_t1(
                    ask=ask_dec,
                    stop=o.suggested_stop,
                    target_1=t1_dec,
                    direction=o.direction.value,
                    friction_rate=FRICTION_24_BPS,
                )
                rr_50 = compute_ask_net_rr_t1(
                    ask=ask_dec,
                    stop=o.suggested_stop,
                    target_1=t1_dec,
                    direction=o.direction.value,
                    friction_rate=FRICTION_50_BPS,
                )
                shadow_candidates.append(
                    {
                        "symbol": sym,
                        "direction": o.direction.value,
                        "lane": o.publication_lane,
                        "route": route,
                        "setup_label": o.setup_label.value,
                        "static_score": float(o.score),
                        "legacy_conviction": round(_legacy_conviction(o), 2),
                        "legacy_rank": legacy_wl_ranks.get(sym) if is_wl else legacy_radar_ranks.get(sym),
                        "flow_rank": flow_wl_ranks.get(sym) if is_wl else flow_radar_ranks.get(sym),
                        "selected_legacy": sym in legacy_sel_syms,
                        "selected_flow": sym in flow_sel_syms,
                        "flow_score": extract_leadership_flow_score(o.leadership_flow),
                        "flow_tier": (o.leadership_flow or {}).get("tier"),
                        "flow_fresh": is_leadership_flow_fresh(
                            o.leadership_flow, lf_reference_at, max_age_hours=6.0
                        ),
                        "rs6_pp": (o.leadership_flow or {}).get("rs6_pp"),
                        "va1": (o.leadership_flow or {}).get("va1"),
                        "va6": (o.leadership_flow or {}).get("va6"),
                        "sources": list((o.leadership_flow or {}).get("sources") or ()),
                        "computed_at": (o.leadership_flow or {}).get("computed_at"),
                        "ask": str(ask_dec) if ask_dec is not None else None,
                        "spread_bps": float(q_lf.spread_bps) if (q_lf is not None and q_lf.is_valid_book) else None,
                        "entry": str(o.suggested_entry),
                        "stop": str(o.suggested_stop),
                        "target_1": str(t1_dec) if t1_dec is not None else None,
                        "target_2": str(t2_dec) if t2_dec is not None else None,
                        "net_rr_t1_24bps": float(rr_24) if rr_24 is not None else None,
                        "net_rr_t1_50bps": float(rr_50) if rr_50 is not None else None,
                        "has_1_25r_t1_room_24bps": bool(rr_24 is not None and rr_24 >= MIN_EARLY_CATCH_NET_RR),
                    }
                )
            self.last_leadership_flow_shadow = {
                "evaluated_at": lf_reference_at.isoformat(),
                "ranking_mode": "active" if use_flow_ranking else "shadow",
                "qualified_pool_size": len(opportunities),
                "radar_cap": effective_top_n,
                "watchlist_cap": 16,
                "legacy_radar": legacy_radar,
                "flow_radar": flow_radar,
                "would_promote_radar": [s for s in flow_radar if s not in set(legacy_radar)],
                "would_displace_radar": [s for s in legacy_radar if s not in set(flow_radar)],
                "legacy_watchlist": legacy_wl,
                "flow_watchlist": flow_wl,
                "would_promote_watchlist": [s for s in flow_wl if s not in set(legacy_wl)],
                "would_displace_watchlist": [s for s in legacy_wl if s not in set(flow_wl)],
                "order_changed": (legacy_radar != flow_radar) or (legacy_wl != flow_wl),
                "membership_changed": (
                    set(legacy_radar) != set(flow_radar) or set(legacy_wl) != set(flow_wl)
                ),
                "candidates": shadow_candidates,
            }
            self._note(
                "*",
                "leadership_flow_shadow",
                "evaluated",
                **self.last_leadership_flow_shadow,
            )
            if self.last_leadership_flow_shadow["order_changed"]:
                log.info(
                    "leadership_flow_shadow_comparison",
                    evaluated_at=self.last_leadership_flow_shadow["evaluated_at"],
                    ranking_mode=self.last_leadership_flow_shadow["ranking_mode"],
                    legacy_radar=legacy_radar,
                    flow_radar=flow_radar,
                    would_promote_radar=self.last_leadership_flow_shadow["would_promote_radar"],
                    would_displace_radar=self.last_leadership_flow_shadow["would_displace_radar"],
                    legacy_watchlist=legacy_wl,
                    flow_watchlist=flow_wl,
                    would_promote_watchlist=self.last_leadership_flow_shadow["would_promote_watchlist"],
                    would_displace_watchlist=self.last_leadership_flow_shadow["would_displace_watchlist"],
                )
        else:
            self.last_leadership_flow_shadow = None

        deduped_ids = {id(opp) for opp in (*deduped_longs, *deduped_shorts)}
        for opp in opportunities:
            if id(opp) not in deduped_ids:
                self._note(opp.instrument.id.symbol, "curation", "candidate_deduplicated")
        final_ids = {id(opp) for opp in final_opps}
        for opp in (*deduped_longs, *deduped_shorts):
            self._note(opp.instrument.id.symbol, "curation", "published" if id(opp) in final_ids else "desk_cap")
        self._finalize_stage2_regime_tail_shadow(final_opps)
        self.scan_counts["returned"] = len(final_opps)
        return final_opps

    def _finalize_stage2_regime_tail_shadow(
        self,
        final_opps: Sequence[CryptoOpportunity],
        *,
        enriched_symbols: frozenset[str] | None = None,
    ) -> None:
        shadow = self.last_stage2_regime_tail_shadow
        if shadow is None:
            return
        published_syms = frozenset(opp.instrument.id.symbol for opp in final_opps)
        enriched: set[str] = set(
            self._stage2_enriched_symbols if enriched_symbols is None else enriched_symbols
        )
        tail = shadow.get("discretionary_tail")
        tail_sym = tail.get("symbol") if isinstance(tail, dict) and isinstance(tail.get("symbol"), str) else None
        cap6_promoted = shadow.get("cap6_promoted_live") is True
        cap6_sym = (
            shadow.get("cap6_promoted_symbol")
            if cap6_promoted and isinstance(shadow.get("cap6_promoted_symbol"), str)
            else None
        )
        if cap6_sym is not None:
            enriched.add(cap6_sym)
        elif not enriched and tail_sym is not None:
            # Standalone unit call without scan() population: live tail was enriched when not displaced.
            enriched.add(tail_sym)

        for arm_key in (
            "discretionary_tail",
            "regime_challenger",
            "regime_challenger_cap6",
            "leadership_challenger_cap6",
            "rotation_control",
            "rotation_control_cap6",
        ):
            arm_obj = shadow.get(arm_key)
            if not isinstance(arm_obj, dict) or not isinstance(arm_obj.get("symbol"), str):
                continue
            sym = arm_obj["symbol"]
            if sym in enriched:
                is_pub = sym in published_syms
                arm_obj["enriched_in_stage2"] = True
                arm_obj["qualified_live"] = is_pub
                arm_obj["qualification_status"] = "qualified" if is_pub else "not_qualified"
            else:
                # Never mark an un-enriched/displaced candidate as failed qualification.
                arm_obj["enriched_in_stage2"] = False
                arm_obj["qualification_status"] = "unknown"
                if arm_key == "discretionary_tail":
                    arm_obj["qualified_live"] = False

        if cap6_sym is not None:
            cap6_pub = cap6_sym in published_syms
            shadow["cap6_qualified_live"] = cap6_pub
            shadow["cap6_qualification_status"] = "qualified" if cap6_pub else "not_qualified"
            shadow["displaced_tail_qualification_status"] = (
                tail.get("qualification_status", "unknown") if isinstance(tail, dict) else "unknown"
            )
        self._note("*", "stage2_regime_tail_shadow", "evaluated", **shadow)

    async def evaluate_symbol_inspection(
        self,
        *,
        instrument: Instrument,
        quote: Quote,
        market: MarketDataPort,
        candles: tuple[Sequence[Candle], Sequence[Candle], Sequence[Candle]],
        btc_candles: Sequence[Candle],
        macro_context: MacroSentimentContext,
        derivatives: DerivativesSnapshot | None,
        decision_at: datetime,
        short_only: bool = False,
        is_discovery_tier: bool = False,
        coi_score: float | None = None,
    ) -> list[CryptoOpportunity]:
        """Run the instrument evaluator on a fresh instance with preloaded market inputs."""
        self._decision_at = decision_at
        self._recovery_decision_at[instrument.id.symbol] = decision_at
        btc_ret, cascade = _btc_cascade_context(btc_candles)
        if short_only and coi_score is not None:
            self._effective_coi = Decimal(str(coi_score))

        async def evaluate(mode: ScreenerMode, direction: Direction | None = None) -> list[CryptoOpportunity]:
            return await self._evaluate_single(
                inst=instrument,
                quote=quote,
                market=market,
                derivatives_port=None,
                btc_candles=btc_candles,
                macro_context=macro_context,
                mode=mode,
                target_direction=direction,
                is_btc_cascade=cascade,
                btc_ret_1h=btc_ret,
                preloaded_candles=candles,
                explicit_derivatives=derivatives,
                is_discovery_tier=is_discovery_tier,
            )

        setups = await (
            evaluate(ScreenerMode.DISTRIBUTION, Direction.SHORT) if short_only
            else evaluate(ScreenerMode.ALL)
        )
        if self._settings.bearish_continuation_enabled and not setups:
            # There is no previously admitted Stage 1 short to refresh for an
            # inspection. The supplied book and bars have already been checked.
            self._continuation_current[instrument.id.symbol] = {
                "status": "current",
                "decision_at": decision_at,
            }
            try:
                setups = await evaluate(ScreenerMode.DISTRIBUTION, Direction.SHORT)
            finally:
                self._continuation_current.pop(instrument.id.symbol, None)
        return setups

    async def _evaluate_single(
        self,
        inst: Instrument,
        quote: Quote,
        market: MarketDataPort,
        derivatives_port: DerivativesDataPort | None,
        btc_candles: Sequence[Candle],
        macro_context: MacroSentimentContext,
        mode: ScreenerMode = ScreenerMode.ACCUMULATION,
        target_direction: Direction | None = None,
        is_btc_cascade: bool = False,
        btc_ret_1h: Decimal = ZERO,
        min_score: Decimal | None = None,
        is_discovery_tier: bool = False,
        candle_cache: dict[str, tuple[Sequence[Candle], ...]] | None = None,
        preloaded_candles: tuple[Sequence[Candle], ...] | None = None,
        explicit_derivatives: DerivativesSnapshot | None = None,
    ) -> list[CryptoOpportunity]:
        """Evaluate a single instrument across 1h, 4h, derivatives, and alpha factors."""
        decision_at = (
            self._continuation_current.get(inst.id.symbol, {}).get("decision_at")
            or self._recovery_decision_at.get(inst.id.symbol)
            or self._decision_at
            or self._evaluated_at or datetime.now(UTC)
        )
        if explicit_derivatives is not None and not explicit_derivatives.is_fresh_at(
            decision_at
        ):
            self._note(inst.id.symbol, "stage2", "derivatives_stale_or_degraded")
            return []
        is_discovery_tier = self._candidate_is_discovery_tier(is_discovery_tier)
        c1h: Sequence[Candle] | BaseException
        c4h: Sequence[Candle] | BaseException
        c1w: Sequence[Candle] | BaseException
        if preloaded_candles is not None:
            c1h = preloaded_candles[0]
            c4h = preloaded_candles[1]
            c1w = preloaded_candles[2] if len(preloaded_candles) > 2 else ()
        else:
            async def _fetch_candles(interval: str, limit: int) -> Sequence[Candle]:
                for attempt in range(3):
                    try:
                        return await market.candles(inst, interval, limit)
                    except Exception as exc:
                        if attempt < 2:
                            await asyncio.sleep(0.35 * (attempt + 1))
                        else:
                            self._fetch_failures.add(inst.id.symbol)
                            self._note(inst.id.symbol, "input", "fetch_exhausted", interval=interval, error=type(exc).__name__)
                            return ()
                    except asyncio.CancelledError:
                        self._fetch_failures.add(inst.id.symbol)
                        self._note(inst.id.symbol, "input", "fetch_cancelled", interval=interval)
                        raise
                return ()

            # Concurrently fetch 1h (240 bars, w=2), 4h (480 bars = 80d, w=2), and 1w (40 bars = 280d, w=1)
            c1h, c4h, c1w = await asyncio.gather(
                _fetch_candles("1h", self._hourly_history_limit()),
                _fetch_candles("4h", 480),
                _fetch_candles("1w", 40),
                return_exceptions=True,
            )
            if candle_cache is not None and not isinstance(c1h, BaseException) and not isinstance(c4h, BaseException) and c1h and c4h:
                candle_cache[inst.id.symbol] = (
                    c1h,
                    c4h,
                    c1w if not isinstance(c1w, BaseException) else (),
                )

        min_1h_raw = (
            self._early_recovery_policy.min_closed_1h_bars
            if self._settings.early_recovery_enabled
            else 120
        )
        if isinstance(c1h, BaseException) or not c1h or len(c1h) < min_1h_raw:
            return []
        if isinstance(c4h, BaseException) or not c4h or len(c4h) < 40:
            return []

        closed_1h = sorted([c for c in c1h if c.closed], key=lambda x: x.closed_at)
        closed_4h = sorted([c for c in c4h if c.closed], key=lambda x: x.closed_at)
        def family_route(candidates: list[CryptoOpportunity], current_derivatives: DerivativesSnapshot | None) -> list[CryptoOpportunity]:
            if not self._settings.family_activation_enabled:
                return candidates
            temporal_activation = discovery_temporal_features(closed_1h,sorted((c for c in btc_candles if c.closed),key=lambda c:c.closed_at))
            relative = Decimal(str(temporal_activation["btc_relative_6h_pp"])) if temporal_activation.get("available") else None
            routed = []
            for candidate in candidates:
                if candidate.direction is Direction.SHORT:
                    routed.append(candidate)
                    continue
                verified_spot = False
                context = self._coil_trigger_context.get(inst.id.symbol)
                if context is not None:
                    spot_bars, spot_flow, frozen_trigger = context
                    if self._settings.coil_trigger_15m_futures_hold_enabled:
                        verified_spot = (
                            graduate_coil_futures(
                                candidate,
                                quote,
                                spot_bars,
                                frozen_trigger=frozen_trigger,
                                now=decision_at,
                                evidence=spot_flow,
                                require_hold=True,
                                use_breakout_shelf_stop=self._settings.coil_trigger_15m_shelf_stop_enabled,
                                include_recovery_family=self._settings.coil_trigger_15m_recovery_graduation_enabled,
                            )
                            is not None
                        )
                    elif self._settings.coil_trigger_15m_enabled and spot_flow is not None:
                        verified_spot = (
                            graduate_coil(
                                candidate,
                                quote,
                                spot_bars,
                                spot_flow,
                                frozen_trigger=frozen_trigger,
                                now=decision_at,
                            )
                            is not None
                        )
                evidence = assess_family_activation(candidate,quote,closed_1h,current_derivatives,
                    now=decision_at,relative_strength_6h_pp=relative,prior_lane=candidate.publication_lane,
                    btc_cascade=is_btc_cascade,spot_coil_verified=verified_spot)
                self._note(inst.id.symbol,"family_activation",evidence["reason"],evidence=evidence)
                routed.append(replace(candidate,publication_lane=evidence["lane"],
                    activation_evidence=evidence,kinetic_reason="family_activation:"+evidence["reason"]))
            return routed
        candles_1d = resample_candles(closed_4h, "1d")
        closed_1w = sorted((c for c in c1w if c.closed), key=lambda c: c.closed_at) if not isinstance(c1w, BaseException) else []
        candles_1w = closed_1w if len(closed_1w) >= 15 else resample_candles(candles_1d, "1w")

        if not self._settings.early_recovery_enabled:
            if len(closed_1h) < 120 or len(closed_4h) < 40:
                return []
            # The legacy indicator snapshot requires 210 bars; continuation has its
            # own validated OHLCV contract and must not inherit that unrelated blocker.
            if (
                self._settings.bearish_continuation_enabled
                and len(closed_1h) < 210
                and target_direction in (None, Direction.SHORT)
                and mode in (ScreenerMode.ALL, ScreenerMode.DISTRIBUTION)
            ):
                context = self._continuation_current.get(inst.id.symbol, {})
                if context.get("status", "current") != "current":
                    self._note(inst.id.symbol, "continuation_rejection", "refresh_unavailable")
                    return []
                continuation = score_continuation(
                    inst,
                    context.get("quote", quote),
                    context.get("hourly", closed_1h),
                    context.get("four_hour", closed_4h),
                    now=context.get("decision_at", self._evaluated_at or datetime.now(UTC)),
                    derivatives=explicit_derivatives,
                    note=self._note,
                    macro_narrative="Experimental bearish continuation",
                    beta=Decimal("1"),
                    residual=ZERO,
                    is_discovery_tier=is_discovery_tier,
                )
                return [continuation] if continuation is not None else []
        elif len(closed_1h) < 210 or len(closed_4h) < 40:
            short_hist_opps: list[CryptoOpportunity] = []
            cont_opp: CryptoOpportunity | None = None
            if (
                self._settings.bearish_continuation_enabled
                and len(closed_1h) >= 120
                and len(closed_4h) >= 40
                and target_direction in (None, Direction.SHORT)
                and mode in (ScreenerMode.ALL, ScreenerMode.DISTRIBUTION)
            ):
                context = self._continuation_current.get(inst.id.symbol, {})
                if context.get("status", "current") != "current":
                    self._note(inst.id.symbol, "continuation_rejection", "refresh_unavailable")
                else:
                    cont_opp = score_continuation(
                        inst,
                        context.get("quote", quote),
                        context.get("hourly", closed_1h),
                        context.get("four_hour", closed_4h),
                        now=context.get("decision_at", self._evaluated_at or datetime.now(UTC)),
                        derivatives=explicit_derivatives,
                        note=self._note,
                        macro_narrative="Experimental bearish continuation",
                        beta=Decimal("1"),
                        residual=ZERO,
                        is_discovery_tier=is_discovery_tier,
                    )

            rec_short_hist: CryptoOpportunity | None = None
            if (
                len(closed_1h) >= self._early_recovery_policy.min_closed_1h_bars
                and len(closed_4h) >= self._early_recovery_policy.min_closed_4h_bars
                and (target_direction is None or target_direction is Direction.LONG)
                and mode in (ScreenerMode.ACCUMULATION, ScreenerMode.BREAKOUT, ScreenerMode.ALL, None)
            ):
                sh_derivs = explicit_derivatives
                if sh_derivs is None and derivatives_port is not None and mode == ScreenerMode.BREAKOUT:
                    try:
                        d_res = await asyncio.wait_for(
                            derivatives_port.derivatives_snapshot(inst), timeout=4.0
                        )
                        if isinstance(d_res, DerivativesSnapshot):
                            sh_derivs = d_res
                    except Exception:
                        sh_derivs = None
                sh_beta, _, sh_res24, _, _ = self._calc_residual_alpha(closed_1h, btc_candles)
                rec_now = (
                    self._recovery_decision_at.get(inst.id.symbol)
                    or self._evaluated_at
                    or datetime.now(UTC)
                )
                rec_cand, rec_eval = score_early_recovery(
                    inst,
                    quote,
                    closed_1h,
                    closed_4h,
                    btc_candles,
                    now=rec_now,
                    derivatives=sh_derivs,
                    is_btc_cascade=is_btc_cascade,
                    macro_multiplier=macro_context.multiplier_for(Direction.LONG),
                    macro_narrative=macro_context.narrative(),
                    beta=sh_beta,
                    residual_24h=sh_res24,
                    is_discovery_tier=is_discovery_tier,
                    note=self._note,
                    policy=self._early_recovery_policy,
                )
                if sh_derivs is None:
                    if rec_eval.structurally_ready and rec_cand is not None:
                        self._recovery_ready_scores[inst.id.symbol] = rec_cand.score
                else:
                    rec_short_hist = rec_cand

            if cont_opp is not None and rec_short_hist is not None:
                if cont_opp.score > rec_short_hist.score:
                    self._note(
                        inst.id.symbol,
                        "deduplication",
                        "selected_short_over_recovery",
                        kept=cont_opp.setup_label.value,
                        suppressed=rec_short_hist.setup_label.value,
                    )
                    short_hist_opps.append(cont_opp)
                else:
                    self._note(
                        inst.id.symbol,
                        "deduplication",
                        "selected_recovery_over_short",
                        kept=rec_short_hist.setup_label.value,
                        suppressed=cont_opp.setup_label.value,
                    )
                    short_hist_opps.append(rec_short_hist)
            elif cont_opp is not None:
                short_hist_opps.append(cont_opp)
            elif rec_short_hist is not None:
                short_hist_opps.append(rec_short_hist)
            return family_route(short_hist_opps,explicit_derivatives)

        # Indicators
        await asyncio.sleep(0)  # Cooperative yield to event loop for healthchecks
        snap_1h = snapshot(closed_1h)
        closes_4h = [c.close for c in closed_4h]
        ema20_4h = ema(closes_4h, 20)[-1]
        ema50_4h = ema(closes_4h, 50)[-1]
        rsi_4h = rsi(closes_4h, 14)[-1]

        # Key levels & Swing structure
        levels = support_resistance(
            closed_1h, lookback=self._settings.support_resistance_lookback_bars
        )
        support = levels.support
        resistance = levels.resistance
        struct = classify_structure(closed_1h)

        # BTC Beta and Residual Alpha
        beta, correlation, residual_24h, residual_6h, residual_7d = self._calc_residual_alpha(
            closed_1h, btc_candles
        )
        btc_relative_6h_pp: Decimal | None = None
        if self._feature_contract == "discovery_v2":
            closed_btc = sorted((c for c in btc_candles if c.closed), key=lambda c: c.closed_at)
            temporal = discovery_temporal_features(closed_1h, closed_btc)
            if temporal.get("available") is True and temporal.get("btc_relative_6h_pp") is not None:
                btc_relative_6h_pp = Decimal(str(temporal["btc_relative_6h_pp"]))
            if explicit_derivatives is None:
                if temporal.get("emerging") is True:
                    self._emerging_symbols.add(inst.id.symbol)
                if temporal.get("vvi_ignition") is True:
                    self._vvi_symbols.add(inst.id.symbol)
                temporal_reason = str(temporal.get("reason", "computed"))
                temporal_details = {k: v for k, v in temporal.items() if k != "reason"}
                self._note(inst.id.symbol, "temporal_features", temporal_reason, **temporal_details)
            elif temporal.get("vvi_ignition") is True:
                self._vvi_symbols.add(inst.id.symbol)
            if (
                self._settings.kinetic_ignition_v33_enabled
                and temporal.get("available") is True
                and Decimal(str(temporal.get("btc_relative_6h_pp", "0"))) >= Decimal("1.5")
                and Decimal(str(temporal.get("turnover_acceleration_6h_vs_prior18h", "0"))) >= Decimal("1.35")
                and Decimal("0") <= Decimal(str(temporal.get("return_24h_pct", "99"))) <= Decimal("12.5")
            ):
                self._vvi_symbols.add(inst.id.symbol)

        if inst.id.symbol in self._continuation_current:
            target_direction = Direction.SHORT
        # Regime classification
        regime = self._classify_regime(snap_1h, ema20_4h, ema50_4h)

        opps: list[CryptoOpportunity] = []
        derivatives: DerivativesSnapshot | None = explicit_derivatives

        # ALFA v3.7.1 calibrated Stage-2 `/fapi/v1/depth?limit=20` anti-hollow-book floor
        # (>= $750 each side and >= $2,500 combined across top-20 ticks; calibrated from Studies 2-3 & live scans
        # where real mid-cap pre-gainers CROSS/O/PREDICT/PROM/KITE/VVV carry $865-$10k in top-20 ticks).
        if (
            explicit_derivatives is not None
            and self._settings.kinetic_ignition_v33_enabled
            and (
                explicit_derivatives.bid_depth_notional < Decimal("750")
                or explicit_derivatives.ask_depth_notional < Decimal("750")
                or (explicit_derivatives.bid_depth_notional + explicit_derivatives.ask_depth_notional) < Decimal("2500")
            )
        ):
            self._note(
                inst.id.symbol,
                "stage2",
                "thin_orderbook_depth_rejected",
                bid_depth=float(explicit_derivatives.bid_depth_notional),
                ask_depth=float(explicit_derivatives.ask_depth_notional),
            )
            return []

        # Stage 1: Preliminary Structural Setup Evaluation (Zero External Derivatives Latency)
        accum_opp = None
        if (target_direction is None or target_direction is Direction.LONG) and mode in (
            ScreenerMode.ACCUMULATION,
            ScreenerMode.BREAKOUT,
            ScreenerMode.ALL,
            None,
        ):
            accum_opp = self._score_accumulation_setup(
                inst=inst,
                quote=quote,
                snap_1h=snap_1h,
                closed_1h=closed_1h,
                closed_4h=closed_4h,
                derivatives=derivatives,
                macro_context=macro_context,
                is_btc_cascade=is_btc_cascade,
                btc_ret_1h=btc_ret_1h,
                beta=beta,
                residual_24h=residual_24h,
                candles_1d=candles_1d,
                candles_1w=candles_1w,
                is_discovery_tier=is_discovery_tier,
            )

        # 2. Pre-Breakdown Distribution Evaluation (BEFORE the dump - SHORT)
        dist_opp = None
        if (target_direction is None or target_direction is Direction.SHORT) and mode in (
            ScreenerMode.DISTRIBUTION,
            ScreenerMode.ALL,
            None,
        ):
            dist_opp = self._score_distribution_setup(
                inst=inst,
                quote=quote,
                snap_1h=snap_1h,
                closed_1h=closed_1h,
                closed_4h=closed_4h,
                derivatives=derivatives,
                macro_context=macro_context,
                is_btc_cascade=is_btc_cascade,
                btc_ret_1h=btc_ret_1h,
                beta=beta,
                residual_24h=residual_24h,
                candles_1d=candles_1d,
                candles_1w=candles_1w,
                is_discovery_tier=is_discovery_tier,
            )

        def _dedup_core_vs_recovery(
            core_cand: CryptoOpportunity | None,
            rec_cand: CryptoOpportunity | None,
        ) -> CryptoOpportunity | None:
            if rec_cand is None:
                return core_cand
            if core_cand is None:
                self._note(
                    inst.id.symbol,
                    "deduplication",
                    "selected_recovery_no_core_candidate",
                    kept=rec_cand.setup_label.value,
                    recovery_score=rec_cand.score,
                )
                return rec_cand
            core_missing_7d = (
                core_cand.setup_label
                in (
                    SetupLabel.OI_ACCUMULATION_LONG,
                    SetupLabel.SHORT_SQUEEZE_ABSORPTION_LONG,
                    SetupLabel.FUNDING_SQUEEZE_SPRING_LONG,
                )
                and core_cand.oi_change_7d is None
            )
            core_reasons: tuple[str, ...] = ("missing_required_7d_oi",) if core_missing_7d else ()
            core_coi = float(self._effective_coi) if self._coi_active else None
            if self._enforce_quality_in_scan or min_score is None:
                core_reasons = core_reasons + publication_rejection_reasons(
                    core_cand,
                    coi_score=core_coi,
                    top_gainer_symbols=self._active_top10_gainers,
                )
            eff_core = core_cand.conviction if core_cand.conviction is not None else core_cand.score
            if min_score is not None and eff_core < min_score:
                core_reasons = core_reasons + ("requested_score_floor",)
            if not core_reasons:
                self._note(
                    inst.id.symbol,
                    "deduplication",
                    "selected_core_over_recovery",
                    kept=core_cand.setup_label.value,
                    suppressed=rec_cand.setup_label.value,
                    core_score=core_cand.score,
                    recovery_score=rec_cand.score,
                )
                return core_cand
            self._note(
                inst.id.symbol,
                "deduplication",
                "selected_recovery_after_core_rejection",
                kept=rec_cand.setup_label.value,
                suppressed=core_cand.setup_label.value,
                core_rejection_reasons=core_reasons,
                recovery_score=rec_cand.score,
            )
            return rec_cand

        rec_eligible_mode = (
            self._settings.early_recovery_enabled
            and (target_direction is None or target_direction is Direction.LONG)
            and mode in (ScreenerMode.ACCUMULATION, ScreenerMode.BREAKOUT, ScreenerMode.ALL, None)
        )
        if rec_eligible_mode and derivatives is None and derivatives_port is None:
            rec_s1_now = self._evaluated_at or datetime.now(UTC)
            rec_s1_opp, rec_s1_eval = score_early_recovery(
                inst,
                quote,
                closed_1h,
                closed_4h,
                btc_candles,
                now=rec_s1_now,
                derivatives=None,
                is_btc_cascade=is_btc_cascade,
                macro_multiplier=macro_context.multiplier_for(Direction.LONG),
                macro_narrative=macro_context.narrative(),
                beta=beta,
                residual_24h=residual_24h,
                is_discovery_tier=is_discovery_tier,
                note=self._note,
                policy=self._early_recovery_policy,
            )
            if rec_s1_eval.structurally_ready and rec_s1_opp is not None:
                self._recovery_ready_scores[inst.id.symbol] = rec_s1_opp.score
        elif (
            rec_eligible_mode
            and derivatives is not None
            and not getattr(derivatives, "degraded_telemetry", False)
        ):
            rec_s2_now = (
                self._recovery_decision_at.get(inst.id.symbol)
                or self._evaluated_at
                or datetime.now(UTC)
            )
            rec_s2_opp, _ = score_early_recovery(
                inst,
                quote,
                closed_1h,
                closed_4h,
                btc_candles,
                now=rec_s2_now,
                derivatives=derivatives,
                is_btc_cascade=is_btc_cascade,
                macro_multiplier=macro_context.multiplier_for(Direction.LONG),
                macro_narrative=macro_context.narrative(),
                beta=beta,
                residual_24h=residual_24h,
                is_discovery_tier=is_discovery_tier,
                note=self._note,
                policy=self._early_recovery_policy,
            )
            accum_opp = _dedup_core_vs_recovery(accum_opp, rec_s2_opp)

        # ALFA v3.8.1 (Phase 1): Decouple the K-B side-door (`evaluate_v33_local_base_or_flag`)
        # from K-A (`assess_kinetic_readiness` lane routing on core 5/5 setups). K-B is opt-in
        # (`kinetic_local_base_enabled=False` by default) because multi-study ablation proved it
        # diluted Study 3 (+48h 60.0% -> 44.4%, stops 0 -> 2) and flooded live Radar with noise.
        v33_eligible_mode = (
            self._settings.kinetic_ignition_v33_enabled
            and self._settings.kinetic_local_base_enabled
            and (target_direction is None or target_direction is Direction.LONG)
            and mode in (ScreenerMode.ACCUMULATION, ScreenerMode.ALL, None)
        )
        if v33_eligible_mode and accum_opp is None:
            accum_opp = evaluate_v33_local_base_or_flag(
                inst=inst,
                quote=quote,
                snap_1h=snap_1h,
                closed_1h=closed_1h,
                closed_4h=closed_4h,
                derivatives=derivatives,
                macro_multiplier=macro_context.multiplier_for(Direction.LONG),
                macro_narrative=macro_context.narrative(),
                is_btc_cascade=is_btc_cascade,
                beta=beta,
                residual_24h=residual_24h,
                is_discovery_tier=is_discovery_tier,
                evaluated_at=decision_at,
                on_stage1_ready=self._stage1_ready_symbols.add,
                btc_relative_6h_pp=btc_relative_6h_pp,
            )

        # Stage 2: Deep Derivatives Enrichment ONLY for Shortlisted Candidates
        # If neither accumulation nor distribution passed structural criteria, avoid expensive derivatives API calls
        viability_floor = Decimal("38.0") if self._feature_contract == "discovery_v2" and explicit_derivatives is None else Decimal("58.0")
        qual_threshold = min(viability_floor, min_score) if min_score is not None else viability_floor
        is_viable_long = accum_opp is not None and accum_opp.score >= qual_threshold
        is_viable_short = dist_opp is not None and dist_opp.score >= qual_threshold
        is_v33_stage1_ready = v33_eligible_mode and inst.id.symbol in self._stage1_ready_symbols

        if (
            not is_viable_long
            and not is_viable_short
            and not is_v33_stage1_ready
            and mode != ScreenerMode.BREAKOUT
        ):
            return []

        if derivatives is None and derivatives_port is not None and (is_viable_long or is_viable_short or is_v33_stage1_ready or mode == ScreenerMode.BREAKOUT):
            try:
                deriv_res = await asyncio.wait_for(
                    derivatives_port.derivatives_snapshot(inst), timeout=4.0
                )
                # Acquisition can finish well after the scan's feature anchor.
                # Replays inject a recorded clock; direct live callers use wall time.
                decision_at = (
                    await self._recovery_clock(inst)
                    if self._recovery_clock is not None
                    else self._decision_at or datetime.now(UTC)
                )
                self._recovery_decision_at[inst.id.symbol] = decision_at
                if isinstance(deriv_res, DerivativesSnapshot) and deriv_res.is_fresh_at(
                    decision_at
                ):
                    derivatives = deriv_res
            except Exception:
                derivatives = None

        if derivatives is not None and derivatives is not explicit_derivatives:
            if is_viable_long:
                accum_opp = self._score_accumulation_setup(
                    inst=inst,
                    quote=quote,
                    snap_1h=snap_1h,
                    closed_1h=closed_1h,
                    closed_4h=closed_4h,
                    derivatives=derivatives,
                    macro_context=macro_context,
                    is_btc_cascade=is_btc_cascade,
                    btc_ret_1h=btc_ret_1h,
                    beta=beta,
                    residual_24h=residual_24h,
                    candles_1d=candles_1d,
                    candles_1w=candles_1w,
                    is_discovery_tier=is_discovery_tier,
                )
            if rec_eligible_mode and not getattr(derivatives, "degraded_telemetry", False):
                rec_brk_now = (
                    self._recovery_decision_at.get(inst.id.symbol)
                    or self._evaluated_at
                    or datetime.now(UTC)
                )
                rec_brk_opp, _ = score_early_recovery(
                    inst,
                    quote,
                    closed_1h,
                    closed_4h,
                    btc_candles,
                    now=rec_brk_now,
                    derivatives=derivatives,
                    is_btc_cascade=is_btc_cascade,
                    macro_multiplier=macro_context.multiplier_for(Direction.LONG),
                    macro_narrative=macro_context.narrative(),
                    beta=beta,
                    residual_24h=residual_24h,
                    is_discovery_tier=is_discovery_tier,
                    note=self._note,
                    policy=self._early_recovery_policy,
                )
                accum_opp = _dedup_core_vs_recovery(accum_opp, rec_brk_opp)
            if v33_eligible_mode and accum_opp is None:
                accum_opp = evaluate_v33_local_base_or_flag(
                    inst=inst,
                    quote=quote,
                    snap_1h=snap_1h,
                    closed_1h=closed_1h,
                    closed_4h=closed_4h,
                    derivatives=derivatives,
                    macro_multiplier=macro_context.multiplier_for(Direction.LONG),
                    macro_narrative=macro_context.narrative(),
                    is_btc_cascade=is_btc_cascade,
                    beta=beta,
                    residual_24h=residual_24h,
                    is_discovery_tier=is_discovery_tier,
                    evaluated_at=decision_at,
                    on_stage1_ready=None,
                    btc_relative_6h_pp=btc_relative_6h_pp,
                )
            if is_viable_short:
                dist_opp = self._score_distribution_setup(
                    inst=inst,
                    quote=quote,
                    snap_1h=snap_1h,
                    closed_1h=closed_1h,
                    closed_4h=closed_4h,
                    derivatives=derivatives,
                    macro_context=macro_context,
                    is_btc_cascade=is_btc_cascade,
                    btc_ret_1h=btc_ret_1h,
                    beta=beta,
                    residual_24h=residual_24h,
                    candles_1d=candles_1d,
                    candles_1w=candles_1w,
                    is_discovery_tier=is_discovery_tier,
                )

        if derivatives is not None and getattr(derivatives, "degraded_telemetry", False):
            log.warning("candidate_dropped_due_to_degraded_stage2_telemetry", symbol=inst.id.symbol)
            return []

        # Fix 2: Hard veto on finalized Stage 2 candidates if derivatives or 7d OI is missing ("N/A").
        if explicit_derivatives is not None:
            if dist_opp is not None and dist_opp.oi_change_7d is None and dist_opp.setup_label is not SetupLabel.BREAKDOWN_RETEST_SHORT:
                dist_opp = None
            if accum_opp is not None and accum_opp.setup_label in (
                SetupLabel.OI_ACCUMULATION_LONG,
                SetupLabel.SHORT_SQUEEZE_ABSORPTION_LONG,
                SetupLabel.FUNDING_SQUEEZE_SPRING_LONG,
            ) and accum_opp.oi_change_7d is None:
                accum_opp = None

        # STRICT INSTITUTIONAL MUTUAL EXCLUSION:
        # A token cannot be both an accumulation long and a distribution short simultaneously!
        # If a token qualifies as a confirmed institutional distribution short (e.g. Wyckoff UTAD,
        # MTF overbought exhaustion, or confirmed bearish divergence with score >= 70),
        # it is fundamentally in Distribution — it must NEVER be classified as a pre-breakout accumulation long!
        if accum_opp is not None and dist_opp is not None:
            # If both directions qualify, assign the one with higher score and conviction
            if dist_opp.score > accum_opp.score:
                if self._settings.early_recovery_enabled:
                    self._note(
                        inst.id.symbol,
                        "deduplication",
                        "selected_short_over_long",
                        kept=dist_opp.setup_label.value,
                        suppressed=accum_opp.setup_label.value,
                    )
                accum_opp = None
            else:
                if self._settings.early_recovery_enabled:
                    self._note(
                        inst.id.symbol,
                        "deduplication",
                        "selected_long_over_short",
                        kept=accum_opp.setup_label.value,
                        suppressed=dist_opp.setup_label.value,
                    )
                dist_opp = None

        if (
            self._settings.kinetic_ignition_v33_enabled
            and accum_opp is not None
            and derivatives is not None
        ):
            kin = assess_kinetic_readiness(
                accum_opp,
                closed_1h,
                derivatives,
                is_btc_cascade=is_btc_cascade,
                withhold_momentum_emerging_direct=self._settings.momentum_emerging_direct_withhold_enabled,
            )
            if kin.reason.startswith("momentum_emerging_direct_withheld_to_watchlist"):
                self._note(
                    inst.id.symbol,
                    "momentum_emerging_direct_withhold",
                    "routed_to_watchlist",
                    va6_ratio=str(kin.va6_ratio),
                )
            accum_opp = replace(
                accum_opp,
                publication_lane=kin.target_lane,
                kinetic_reason=kin.reason,
            )
            if (
                self._settings.t10_direct_admission_enabled
                and accum_opp.publication_lane == "ON_RADAR"
            ):
                closed_btc_1h = sorted(
                    (c for c in btc_candles if c.closed),
                    key=lambda c: c.closed_at,
                )
                t10 = assess_t10_direct_admission(
                    closed_1h,
                    closed_btc_1h,
                    now=decision_at,
                )
                t10_receipt: dict[str, Any] = {
                    "enabled": True,
                    "evaluated": True,
                    "passed": t10.passed,
                    "rs6_pp": str(t10.rs6_pp) if t10.rs6_pp is not None else None,
                    "va6_ratio": str(t10.va6_ratio) if t10.va6_ratio is not None else None,
                    "reason": t10.reason,
                }
                self._note(
                    inst.id.symbol,
                    "t10_direct_admission",
                    t10.reason,
                    passed=t10.passed,
                    rs6_pp=t10_receipt["rs6_pp"],
                    va6_ratio=t10_receipt["va6_ratio"],
                )
                if not t10.passed:
                    accum_opp = replace(
                        accum_opp,
                        publication_lane="WATCHLIST_COIL",
                        kinetic_reason=t10.reason,
                        t10_admission_receipt=t10_receipt,
                    )
                else:
                    accum_opp = replace(
                        accum_opp,
                        t10_admission_receipt=t10_receipt,
                    )
            elif accum_opp.publication_lane == "ON_RADAR":
                accum_opp = replace(
                    accum_opp,
                    t10_admission_receipt={
                        "enabled": False,
                        "evaluated": False,
                        "passed": None,
                        "rs6_pp": None,
                        "va6_ratio": None,
                        "reason": "t10_disabled",
                    },
                )
            trigger_context = self._coil_trigger_context.get(inst.id.symbol)
            if trigger_context is not None and accum_opp.publication_lane == "WATCHLIST_COIL":
                bars_15m, spot_evidence, frozen_trigger = trigger_context
                graduated = None
                if self._settings.coil_trigger_15m_futures_hold_enabled:
                    graduated = graduate_coil_futures(
                        accum_opp,
                        quote,
                        bars_15m,
                        frozen_trigger=frozen_trigger,
                        now=decision_at,
                        evidence=spot_evidence,
                        require_hold=True,
                        use_breakout_shelf_stop=self._settings.coil_trigger_15m_shelf_stop_enabled,
                        include_recovery_family=self._settings.coil_trigger_15m_recovery_graduation_enabled,
                    )
                elif self._settings.coil_trigger_15m_enabled and spot_evidence is not None:
                    graduated = graduate_coil(
                        accum_opp,
                        quote,
                        bars_15m,
                        spot_evidence,
                        frozen_trigger=frozen_trigger,
                        now=decision_at,
                    )
                if graduated is not None:
                    accum_opp = graduated

        if accum_opp is not None and accum_opp.setup_label is not SetupLabel.NO_SETUP:
            opps.append(accum_opp)
        if dist_opp is not None and dist_opp.setup_label is not SetupLabel.NO_SETUP:
            opps.append(dist_opp)

        # 3. Active Breakout Mode (Strictly isolated to explicit BREAKOUT mode for squeeze/expansion ignition)
        if mode == ScreenerMode.BREAKOUT and not opps:
            if target_direction is None or target_direction is Direction.LONG:
                long_opp = self._score_setup(
                    direction=Direction.LONG,
                    inst=inst,
                    quote=quote,
                    snap_1h=snap_1h,
                    ema20_4h=ema20_4h,
                    ema50_4h=ema50_4h,
                    rsi_4h=rsi_4h,
                    regime=regime,
                    support=support,
                    resistance=resistance,
                    struct_trend=struct.trend,
                    beta=beta,
                    residual_24h=residual_24h,
                    residual_6h=residual_6h,
                    residual_7d=residual_7d,
                    derivatives=derivatives,
                    macro_context=macro_context,
                    closed_1h=closed_1h,
                    closed_4h=closed_4h,
                    is_discovery_tier=is_discovery_tier,
                )
                if long_opp and long_opp.setup_label is not SetupLabel.NO_SETUP:
                    opps.append(long_opp)

            if target_direction is None or target_direction is Direction.SHORT:
                short_opp = self._score_setup(
                    direction=Direction.SHORT,
                    inst=inst,
                    quote=quote,
                    snap_1h=snap_1h,
                    ema20_4h=ema20_4h,
                    ema50_4h=ema50_4h,
                    rsi_4h=rsi_4h,
                    regime=regime,
                    support=support,
                    resistance=resistance,
                    struct_trend=struct.trend,
                    beta=beta,
                    residual_24h=residual_24h,
                    residual_6h=residual_6h,
                    residual_7d=residual_7d,
                    derivatives=derivatives,
                    macro_context=macro_context,
                    closed_1h=closed_1h,
                    closed_4h=closed_4h,
                    is_discovery_tier=is_discovery_tier,
                )
                if short_opp and short_opp.setup_label is not SetupLabel.NO_SETUP:
                    opps.append(short_opp)

        opps = family_route(opps,derivatives)
        # Point-in-time observations are separate from admission and conviction.
        # Missing derivatives remain unknown; no zero-filled flow transitions.
        temporal_evidence = discovery_temporal_features(
            closed_1h, sorted((c for c in btc_candles if c.closed), key=lambda c:c.closed_at)
        )
        quote_current = quote.is_valid_book and quote.is_fresh_at(decision_at,max_age_seconds=60,max_future_seconds=5)
        deriv_current = derivatives is not None and derivatives.is_fresh_at(decision_at)
        for index, opportunity in enumerate(opps):
            price = quote.mid if quote_current else None
            trigger = opportunity.breakout_trigger
            sign = Decimal("1") if opportunity.direction is Direction.LONG else Decimal("-1")
            risk = sign*(price-opportunity.suggested_stop) if price is not None else ZERO
            targets = opportunity.suggested_targets
            friction = price*Decimal(".002") if price is not None else ZERO
            transition_observation = {
                "symbol":inst.id.symbol,"direction":opportunity.direction.value,
                "family":opportunity.setup_label.value,"observed_at":decision_at.isoformat(),
                "signal_bar_closed_at":closed_1h[-1].closed_at.isoformat(),
                "quote_observed_at":quote.observed_at.isoformat() if quote_current else None,
                "derivatives_observed_at":derivatives.observed_at.isoformat() if deriv_current and derivatives is not None else None,
                "relative_strength_6h_pp":str(temporal_evidence["btc_relative_6h_pp"]) if temporal_evidence.get("available") else None,
                "turnover_acceleration":str(temporal_evidence["turnover_acceleration_6h_vs_prior18h"]) if temporal_evidence.get("available") else None,
                "taker_ratio_1h":str(derivatives.taker_buy_sell_ratio) if deriv_current and derivatives is not None and derivatives.taker_buy_sell_ratio is not None else None,
                "oi_change_1h":str(derivatives.open_interest_change_1h) if deriv_current and derivatives is not None and derivatives.open_interest_change_1h is not None else None,
                "price":str(price) if price is not None else None,
                "price_vs_poc_pct":str((price/opportunity.poc_price-1)*100) if price is not None and opportunity.poc_price is not None and opportunity.poc_price>0 else None,
                "price_vs_ema50_pct":str((price/ema50_4h-1)*100) if price is not None and ema50_4h>0 else None,
                "trigger_distance_pct":str(sign*(trigger-price)/price*100) if price is not None and trigger is not None and price>0 else None,
                "remaining_t2_net_r":str((sign*(targets[1]-price)-friction)/(risk+friction)) if price is not None and risk>0 and len(targets)>1 else None,
                "plan":[str(opportunity.suggested_entry),str(trigger),str(opportunity.suggested_stop),*[str(t) for t in targets]],
            }
            opps[index] = replace(opportunity, transition_snapshot=transition_observation)
        return opps

    def _accumulation_funding_rate(
        self, quote: Quote, derivatives: DerivativesSnapshot | None
    ) -> Decimal | None:
        """Default production source; research subclasses can isolate funding carry."""
        if self._feature_contract == "discovery_v2":
            return derivatives.funding_rate if derivatives is not None else quote.funding_rate
        return derivatives.funding_rate if derivatives else None

    def _score_accumulation_setup(
        self,
        inst: Instrument,
        quote: Quote,
        snap_1h: IndicatorSnapshot,
        closed_1h: Sequence[Candle],
        closed_4h: Sequence[Candle],
        derivatives: DerivativesSnapshot | None,
        macro_context: MacroSentimentContext,
        is_btc_cascade: bool = False,
        btc_ret_1h: Decimal = ZERO,
        beta: Decimal = Decimal("1.0"),
        residual_24h: Decimal = ZERO,
        candles_1d: Sequence[Candle] | None = None,
        candles_1w: Sequence[Candle] | None = None,
        is_discovery_tier: bool = False,
    ) -> CryptoOpportunity | None:
        """Score pre-breakout volatility squeeze, base coiling, and silent accumulation BEFORE expansion (V2.5)."""
        close = snap_1h.close
        atr14 = snap_1h.atr14
        closes_1h = [c.close for c in closed_1h]
        closes_4h = [c.close for c in closed_4h]
        if len(closes_4h) < 20 or len(closes_1h) < 20:
            return None
        ema20_4h = ema(closes_4h, 20)[-1]
        ema50_4h = ema(closes_4h, 50)[-1] if len(closes_4h) >= 50 else ema20_4h
        ema200_4h = ema(closes_4h, 200)[-1] if len(closes_4h) >= 200 else ema(closes_4h, len(closes_4h))[-1]
        rsi_4h = rsi(closes_4h, 14)[-1]
        atr14_4h = atr(closed_4h, 14)[-1]

        # Returns & Excursions
        ret_24h = _return_over(closed_1h, 24)
        ret_7d = _return_over(closed_1h, 168) if len(closed_1h) >= 169 else ZERO

        last_72h = closed_1h[-72:]
        high_72h = max(c.high for c in last_72h)
        low_72h = min(c.low for c in last_72h)
        if low_72h <= ZERO or high_72h <= low_72h:
            return None
        exc_72h = (high_72h - low_72h) / max(low_72h, Decimal("1e-8"))
        dist_high_72h = (high_72h - close) / max(high_72h, Decimal("1e-8"))

        # Base & 30-Day Volume Profile Window (180 4H bars = 720 hours = 30 days)
        base_window = closed_4h[-180:] if len(closed_4h) >= 180 else (closed_4h if closed_4h else closed_1h[-720:])
        high_30d = max(c.high for c in base_window)
        low_30d = min(c.low for c in base_window)
        if low_30d <= ZERO or high_30d <= low_30d:
            return None

        pos_in_range = (close - low_30d) / max(high_30d - low_30d, Decimal("1e-8"))
        low_24h = min(c.low for c in (closed_1h[-24:] if len(closed_1h) >= 24 else closed_1h))
        low_48h = min(c.low for c in (closed_1h[-48:] if len(closed_1h) >= 48 else closed_1h))

        vp = (
            hybrid_volume_profile(closed_1h, closed_4h, tick_size=inst.price_tick)
            if self._settings.kinetic_ignition_v33_enabled
            else volume_profile(base_window, bins=50, tick_size=inst.price_tick)
        )
        poc_price = vp.poc_price
        vah_price = vp.vah_price
        val_price = vp.val_price

        # Volatility Squeeze & Compression
        bb_upper_4h, bb_mid_4h, bb_lower_4h, bbw_4h = bollinger_bands(closes_4h, 20, Decimal("2.0"))
        kc_upper_4h, kc_mid_4h, kc_lower_4h = keltner_channels(closed_4h, 20, Decimal("1.5"))
        bb_inside_kc_series = [
            bool(
                b_low is not None
                and k_low is not None
                and b_high is not None
                and k_high is not None
                and b_low >= k_low
                and b_high <= k_high
            )
            for b_low, k_low, b_high, k_high in zip(
                bb_lower_4h, kc_lower_4h, bb_upper_4h, kc_upper_4h, strict=False
            )
        ]
        bb_inside_kc_4h = bb_inside_kc_series[-1] if bb_inside_kc_series else False

        # Concurrently detect 1H intraday squeeze coiling inside 4H base
        bb_upper_1h, bb_mid_1h, bb_lower_1h, bbw_1h = bollinger_bands(closes_1h, 20, Decimal("2.0"))
        kc_upper_1h, kc_mid_1h, kc_lower_1h = keltner_channels(closed_1h, 20, Decimal("1.5"))
        bb_inside_kc_1h = bool(
            bb_lower_1h
            and kc_lower_1h
            and bb_upper_1h
            and kc_upper_1h
            and bb_lower_1h[-1] is not None
            and kc_lower_1h[-1] is not None
            and bb_upper_1h[-1] is not None
            and kc_upper_1h[-1] is not None
            and bb_lower_1h[-1] >= kc_lower_1h[-1]
            and bb_upper_1h[-1] <= kc_upper_1h[-1]
        )
        bb_inside_kc = bb_inside_kc_4h or bb_inside_kc_1h
        bandwidth_current = bbw_4h[-1] if bbw_4h else Decimal("0.20")
        try:
            adv_7d, adv_14d, vol_contraction_ratio, rvol_4h = self._accumulation_volume_metrics(
                closed_1h, closed_4h, snap_1h
            )
        except DiscoveryFeatureUnavailable as exc:
            self._feature_unavailable.add(inst.id.symbol)
            self.scan_counts["feature_unavailable"] = len(self._feature_unavailable)
            self._note(inst.id.symbol, "accumulation_rejection", "feature_contract_unavailable", detail=str(exc))
            return None

        # Disqualify Active Bearish Divergences on accumulation only if price broke below structural support
        if len(closed_4h) >= 24 and (close < ema50_4h and close < poc_price):
            if self._settings.kinetic_ignition_v33_enabled:
                if inst.id.symbol not in self._vvi_symbols and has_recent_bearish_divergence_below_support(
                    closed_4h, max_bars_ago=3
                ):
                    self._note(inst.id.symbol, "accumulation_rejection", "bearish_rsi_divergence_below_support")
                    return None
            else:
                rsi_divs_4h = confirmed_rsi_divergences(closed_4h[-24:], lookback=18, min_rsi_delta=Decimal("2.0"))
                if any(d.kind == "bearish" for d in rsi_divs_4h):
                    self._note(inst.id.symbol, "accumulation_rejection", "bearish_rsi_divergence_below_support")
                    return None
                macd_divs_4h = confirmed_macd_divergences(closed_4h[-24:], lookback=18)
                if any(d.kind == "bearish" for d in macd_divs_4h):
                    self._note(inst.id.symbol, "accumulation_rejection", "bearish_macd_divergence_below_support")
                    return None

        # Swings & Indicators
        local_swing_high_4h = max(c.high for c in (closed_4h[-18:] if len(closed_4h) >= 18 else closed_4h))
        swing_low_4h = min(c.low for c in (closed_4h[-42:] if len(closed_4h) >= 42 else closed_4h))
        handle_low_4h = min(c.low for c in (closed_4h[-12:] if len(closed_4h) >= 12 else closed_4h))
        macd_line_4h, macd_sig_4h, macd_hist_4h_series = macd(closes_4h)
        macd_hist_4h = macd_hist_4h_series[-1] if macd_hist_4h_series else ZERO
        macd_hist_4h_prev = macd_hist_4h_series[-2] if len(macd_hist_4h_series) >= 2 else ZERO

        # Derivatives & Order Flow features
        funding = self._accumulation_funding_rate(quote, derivatives)
        # Legacy raw-rate guard. Settlement interval normalization is a separate policy change.
        if funding is not None and funding > Decimal("0.00025"):
            self._note(inst.id.symbol, "accumulation_rejection", "crowded_raw_funding",
                       observed=funding, threshold=Decimal("0.00025"), enriched=derivatives is not None)
            return None
        oi_change = derivatives.open_interest_change_1h if derivatives else None
        # Fix 4: Disqualify any Long candidate where oi_change_1h < -2.5% (acute long liquidation / position unwinding)
        if oi_change is not None and oi_change < Decimal("-0.025"):
            self._note(inst.id.symbol, "accumulation_rejection", "acute_oi_unwinding",
                       observed=oi_change, threshold=Decimal("-0.025"))
            return None
        oi_change_7d = derivatives.open_interest_change_7d if derivatives else None
        taker_ratio_calc = taker_buy_ratio_from_candles(closed_1h, hours=4)
        taker_ratio = (
            derivatives.taker_buy_sell_ratio_4h
            if (derivatives and derivatives.taker_buy_sell_ratio_4h is not None)
            else taker_ratio_calc
        )
        taker_buy_ratio_4h = taker_ratio
        cvd_metrics = cumulative_volume_delta_metrics(closed_1h, lookback_window=24)

        range_height_30d = (high_30d - low_30d) / max(low_30d, Decimal("1e-8"))
        dist_to_ceiling = (high_30d - close) / max(close, Decimal("1e-8"))

        # Kinetic Ignition Evaluation (Task 2)
        c_1h_latest = closed_1h[-1]
        rng_1h_latest = c_1h_latest.high - c_1h_latest.low
        cpos_1h_latest = (c_1h_latest.close - c_1h_latest.low) / rng_1h_latest if rng_1h_latest > ZERO else Decimal("0.5")

        # Trigger A (1H Pocket Pivot):
        prior_10_1h = closed_1h[-11:-1] if len(closed_1h) >= 11 else closed_1h[:-1]
        down_vols = [c.volume for c in prior_10_1h if c.close < c.open]
        highest_down_vol = max(down_vols) if down_vols else Decimal("0")
        pocket_pivot_1h = bool(
            c_1h_latest.close > c_1h_latest.open
            and c_1h_latest.volume > highest_down_vol
            and c_1h_latest.close > snap_1h.ema20
            and cpos_1h_latest >= Decimal("0.65")
        )

        # Trigger B (Micro-Structure Expansion):
        prior_5_highs = [c.high for c in (closed_1h[-6:-1] if len(closed_1h) >= 6 else closed_1h[:-1])]
        max_prior_high = max(prior_5_highs) if prior_5_highs else c_1h_latest.high
        micro_expansion_1h = bool(
            c_1h_latest.close > max_prior_high
            and (snap_1h.relative_volume >= Decimal("1.35") or rvol_4h >= Decimal("1.20"))
        )

        # Trigger C (Order-Flow Absorption):
        oi_delta_4h_val = derivatives.open_interest_change_4h if derivatives else None
        oi_delta_24h_val = derivatives.open_interest_change_24h if derivatives else None
        taker_ratio_1h = derivatives.taker_buy_sell_ratio if derivatives else None
        of_absorption_1h = bool(
            oi_delta_4h_val is not None
            and oi_delta_4h_val >= Decimal("0.035")
            and taker_ratio_1h is not None
            and taker_ratio_1h >= Decimal("1.15")
            and c_1h_latest.close >= snap_1h.ema20
        )

        # Trigger D (Volume Velocity Index + 6h BTC Relative-Strength Ignition):
        vvi_ignition_1h = False
        if self._feature_contract == "discovery_v2":
            vvi_ignition_1h = bool(
                inst.id.symbol in self._vvi_symbols
                and c_1h_latest.close >= snap_1h.ema20
                and taker_buy_ratio_4h is not None
                and taker_buy_ratio_4h >= Decimal("1.00")
            )

        has_kinetic_ignition = (
            pocket_pivot_1h or micro_expansion_1h or of_absorption_1h or vvi_ignition_1h
        )

        # Gate 2 Anti-Chasing 2.1 inputs
        prior_bbw_4h = bbw_4h[-2] if len(bbw_4h) >= 2 else bandwidth_current
        c_4h_latest = closed_4h[-1] if closed_4h else c_1h_latest
        rng_4h_latest = c_4h_latest.high - c_4h_latest.low
        cpos_4h_latest = (c_4h_latest.close - c_4h_latest.low) / rng_4h_latest if rng_4h_latest > ZERO else Decimal("0.5")

        # Archetype Classification (Wyckoff & Order Flow Priority)
        long_features = LongArchetypeFeatures(
            close=close,
            low_24h=low_24h,
            ema50_4h=ema50_4h,
            poc_30d=poc_price,
            vah_30d=vah_price,
            atr14_4h=atr14_4h,
            vcr_4h=vol_contraction_ratio,
            oi_delta_7d=oi_change_7d,
            oi_delta_4h=oi_delta_4h_val,
            ret_7d=ret_7d,
            bb_inside_kc_4h=bb_inside_kc,
            bb_bandwidth_4h=bandwidth_current,
            local_swing_high_4h=local_swing_high_4h,
            rvol_4h=rvol_4h,
            norm_momentum_1h=snap_1h.momentum_normalized,
            btc_residual_alpha_24h=residual_24h,
            macd_hist_4h=macd_hist_4h,
            macd_hist_4h_prev=macd_hist_4h_prev,
            macd_hist_1h=snap_1h.macd_hist,
            taker_buy_ratio_4h=taker_buy_ratio_4h,
            range_height_30d=range_height_30d,
            pos_in_range_30d=pos_in_range,
            dist_to_ceiling=dist_to_ceiling,
            val_30d=val_price,
            funding_rate_8h=funding,
            cvd_24h=cvd_metrics.cvd_24h_change,
            ret_24h=ret_24h,
            oi_delta_24h=oi_delta_24h_val,
            taker_buy_ratio_1h=taker_ratio_1h,
            low_30d=low_30d,
            low_4h=c_4h_latest.low,
            ema20_4h=ema20_4h,
            ema20_1h=snap_1h.ema20,
            rvol_1h=snap_1h.relative_volume,
            low_48h=low_48h,
        )
        archetype = classify_long_archetype(long_features)
        if archetype is None and vvi_ignition_1h and close >= ema50_4h and close >= poc_price:
            if pos_in_range <= Decimal("0.78"):
                archetype = SetupLabel.MOMENTUM_EMERGING_LONG
            elif self._settings.kinetic_ignition_v33_enabled and pos_in_range <= Decimal("0.96"):
                archetype = SetupLabel.BREAKOUT_LONG
        if archetype is None:
            self._note(inst.id.symbol, "accumulation_rejection", "no_long_archetype",
                       enriched=derivatives is not None, features=asdict(long_features))
            return None

        # Fix 2: Hard veto on derivative Long setups when 7d OI is missing ("N/A")
        if archetype in (
            SetupLabel.OI_ACCUMULATION_LONG,
            SetupLabel.SHORT_SQUEEZE_ABSORPTION_LONG,
            SetupLabel.FUNDING_SQUEEZE_SPRING_LONG,
        ) and (derivatives is not None and oi_change_7d is None):
            self._note(inst.id.symbol, "accumulation_rejection", "required_7d_oi_unavailable",
                       archetype=archetype.value)
            return None

        # Fix 4: Require current_price >= val_price for RANGE_BOTTOM_ACCUMULATION_LONG and OI_ACCUMULATION_LONG
        if archetype in (SetupLabel.RANGE_BOTTOM_ACCUMULATION_LONG, SetupLabel.OI_ACCUMULATION_LONG):
            if val_price > ZERO and close < val_price:
                self._note(inst.id.symbol, "accumulation_rejection", "below_value_area_low",
                           observed=close, threshold=val_price, archetype=archetype.value)
                return None

        # Fix 6: Require strictly negative funding (funding <= -0.50 bps) for SHORT_SQUEEZE_ABSORPTION_LONG
        if archetype == SetupLabel.SHORT_SQUEEZE_ABSORPTION_LONG:
            if funding is not None and funding > Decimal("-0.00005"):
                self._note(inst.id.symbol, "accumulation_rejection", "squeeze_funding_not_negative",
                           observed=funding, threshold=Decimal("-0.00005"))
                return None

        # Multi-Timeframe Candle Handling & HTF RSI (Anti-Chasing Gates)
        # Daily candles: prefer direct 1D candles (>= 15 bars), fallback to resampled 1D
        d_bars = (
            [c for c in candles_1d if c.closed]
            if (candles_1d and len(candles_1d) >= 15)
            else (resample_candles(closed_4h, "1d") if closed_4h else [])
        )
        closed_1d = d_bars
        closes_1d = [c.close for c in closed_1d]
        rsi_1d_series = rsi(closes_1d, 14) if len(closes_1d) >= 15 else []
        rsi_1d = rsi_1d_series[-1] if rsi_1d_series else None

        # Weekly candles: prefer direct 1W candles (>= 15 bars for 14-period RSI), fallback to resampled 1W
        w_bars = candles_1w if (candles_1w and len(candles_1w) >= 15) else (resample_candles(closed_1d, "1w") if closed_1d else [])
        closes_1w = [c.close for c in w_bars]
        rsi_1w_series = rsi(closes_1w, 14) if len(closes_1w) >= 15 else []
        rsi_1w = rsi_1w_series[-1] if rsi_1w_series else None

        # Stage 2 Gate L6 Bull-Trap Guard: Missing Stage 2 OI telemetry cannot falsely satisfy ceiling gate
        if dist_to_ceiling <= Decimal("0.045") and derivatives is not None:
            if oi_change_7d is None and oi_delta_4h_val is None and rvol_4h < Decimal("1.20"):
                self._note(inst.id.symbol, "accumulation_rejection", "ceiling_confirmation_unavailable",
                           rvol=rvol_4h, distance_to_ceiling=dist_to_ceiling)
                return None

        # Mandatory Domain Gates L1-L6
        gate_inputs = LongGateInputs(
            close=close,
            ema50_4h=ema50_4h,
            ema20_1h=snap_1h.ema20,
            ema200_4h=ema200_4h,
            low_24h=low_24h,
            atr14_4h=atr14_4h,
            vcr_4h=vol_contraction_ratio,
            ema20_4h=ema20_4h,
            excursion_72h=exc_72h,
            ret_24h=ret_24h,
            rsi_1h=snap_1h.rsi14,
            rsi_4h=rsi_4h,
            rsi_1d=rsi_1d,
            rsi_1w=rsi_1w,
            high_30d=high_30d,
            low_30d=low_30d,
            poc_30d=poc_price,
            val_30d=val_price,
            vah_30d=vah_price,
            bb_inside_kc_4h=bb_inside_kc,
            bb_bandwidth_4h=bandwidth_current,
            bb_inside_kc_4h_lookback=bb_inside_kc_series[-16:],
            rvol_4h=rvol_4h,
            oi_delta_7d=oi_change_7d,
            oi_delta_4h=oi_delta_4h_val,
            oi_delta_1h=oi_change,
            taker_buy_ratio_4h=taker_buy_ratio_4h,
            high_4h=c_4h_latest.high,
            low_4h=c_4h_latest.low,
            atr14_1h=snap_1h.atr14,
            funding_rate_8h=funding,
            ret_7d=ret_7d,
            prior_bb_bandwidth_4h=prior_bbw_4h,
            pivot_resistance=local_swing_high_4h,
            candle_4h_close_pos=cpos_4h_latest,
            has_kinetic_ignition=has_kinetic_ignition,
            pocket_pivot_1h=pocket_pivot_1h,
            micro_expansion_1h=micro_expansion_1h,
            of_absorption_1h=of_absorption_1h,
            taker_buy_ratio_1h=taker_ratio_1h,
            oi_delta_24h=oi_delta_24h_val,
            discovery_v2=self._feature_contract == "discovery_v2",
            vvi_ignition=vvi_ignition_1h,
        )
        gates_passed, gate_details = evaluate_long_gates(gate_inputs, archetype)
        if self._feature_contract == "discovery_v2":
            if derivatives is None and all(gate_details.get(f"L{i}") is True for i in range(1, 6)):
                self._stage1_ready_symbols.add(inst.id.symbol)
            if all(gate_details.get(f"L{i}") is True for i in range(1, 6)) and not gate_details.get("L6"):
                self._ready_waiting_symbols.add(inst.id.symbol)
            elif gates_passed:
                self._ready_waiting_symbols.discard(inst.id.symbol)
        self._note(inst.id.symbol, "accumulation_gates", "passed" if gates_passed else "failed",
                   archetype=archetype.value, enriched=derivatives is not None,
                   gates=gate_details, inputs=asdict(gate_inputs))
        if not gates_passed:
            return None

        cvd_metrics = cumulative_volume_delta_metrics(closed_1h, lookback_window=24)
        low_4h = closed_4h[-1].low if closed_4h else close
        low_4h_prev = closed_4h[-2].low if len(closed_4h) >= 2 else low_4h
        low_4h_prev2 = closed_4h[-3].low if len(closed_4h) >= 3 else low_4h_prev

        absorption_score, breakout_status, absorption_flags = compute_resistance_absorption(
            cvd_zscore_24h=float(cvd_metrics.cvd_z_score or Decimal("0")),
            taker_buy_ratio_4h=float(taker_buy_ratio_4h) if taker_buy_ratio_4h is not None else None,
            oi_delta_7d=float(oi_change_7d) if oi_change_7d is not None else None,
            oi_delta_4h=float(oi_delta_4h_val) if oi_delta_4h_val is not None else None,
            funding_bps=float(funding * 10000) if funding is not None else None,
            low_4h=low_4h,
            low_4h_prev=low_4h_prev,
            low_4h_prev2=low_4h_prev2,
            close=close,
            ema20_1h=snap_1h.ema20,
            atr14_1h=snap_1h.atr14,
            ret_24h=ret_24h,
            vpvr_bins=vp.bins,
            vah_30d=vah_price,
            high_30d=high_30d,
            poc_bin_volume=vp.poc_volume,
        )

        # Strict Quality Guard: Reject candidates with heavy rejection risk / tape selling walls
        if breakout_status == "HIGH_REJECTION_RISK" or absorption_score < 35.0:
            self._note(
                inst.id.symbol,
                "accumulation_rejection",
                "resistance_absorption_rejected",
                status=breakout_status,
                absorption_score=absorption_score,
            )
            return None

        # 5-Level Execution Bracket (Normalized with tick_size and Execution Mode Split)
        effective_compression_high = (
            compute_structural_shelf_high_72h(closed_1h[-72:], snap_1h.atr14)
            if self._settings.kinetic_ignition_v33_enabled
            else local_swing_high_4h
        )
        overhead_shelves = (
            extract_overhead_shelves_4h(closed_4h, close)
            if self._settings.kinetic_ignition_v33_enabled
            else ()
        )
        try:
            bracket = build_long_bracket(
                close=close,
                ema50_4h=ema50_4h,
                poc_30d=poc_price,
                atr14_4h=atr14_4h,
                local_compression_high_4h=effective_compression_high,
                swing_low_4h=swing_low_4h,
                high_30d=high_30d,
                vah_30d=vah_price,
                val_30d=val_price,
                tick_size=inst.price_tick,
                resistance_absorption_score=Decimal(str(absorption_score)),
                handle_low_4h=handle_low_4h,
                use_confluence_trigger_v2=self._settings.kinetic_ignition_v33_enabled,
                overhead_shelves=overhead_shelves,
            )
        except InvalidExecutionBracket as exc:
            self._note(inst.id.symbol, "accumulation_rejection", "invalid_execution_bracket", detail=str(exc))
            return None

        # Continuous Multi-Factor Quant Scoring (5 Institutional Pillars)
        # 4H DMI values for coiled ignition inflection (Task 3)
        adx_4h_vals, plus_di_4h, minus_di_4h = adx(closed_4h, 14) if len(closed_4h) >= 20 else ([], [], [])
        p_di_4h = plus_di_4h[-1] if plus_di_4h else snap_1h.plus_di
        m_di_4h = minus_di_4h[-1] if minus_di_4h else snap_1h.minus_di
        adx_val_4h = adx_4h_vals[-1] if adx_4h_vals else snap_1h.adx14
        adx_val_4h_prev = adx_4h_vals[-2] if len(adx_4h_vals) >= 2 else adx_val_4h
        delta_adx_1h = snap_1h.adx14 - snap_1h.momentum_reference_adx14
        delta_dmi_diff = snap_1h.plus_di - snap_1h.minus_di

        adx_subscore = calculate_adx_subscore(
            archetype,
            adx_val_4h,
            adx_val_4h_prev,
            snap_1h.plus_di,
            snap_1h.minus_di,
            bandwidth_4h=bandwidth_current,
            bb_inside_kc=bb_inside_kc,
            delta_adx_1h=delta_adx_1h,
            delta_dmi_diff_1h=delta_dmi_diff,
            dmi_plus_4h=p_di_4h,
            dmi_minus_4h=m_di_4h,
        )
        macro_mult = macro_context.multiplier_for(Direction.LONG)

        factor_scores = calculate_continuous_long_factor_scores(
            bandwidth_4h=bandwidth_current,
            bb_inside_kc=bb_inside_kc,
            vol_contraction_ratio=vol_contraction_ratio,
            close=close,
            poc_30d=poc_price,
            val_30d=val_price,
            vah_30d=vah_price,
            pos_in_range_30d=pos_in_range,
            ema50_4h=ema50_4h,
            ema200_4h=ema200_4h,
            resistance_absorption_score=Decimal(str(absorption_score)),
            cvd_zscore=Decimal(str(cvd_metrics.cvd_z_score or ZERO)),
            oi_change_7d=oi_change_7d,
            oi_change_4h=oi_delta_4h_val,
            taker_buy_ratio_4h=taker_buy_ratio_4h,
            funding_rate=funding,
            ema20_4h=ema20_4h,
            macd_hist_4h=macd_hist_4h,
            macd_hist_4h_prev=macd_hist_4h_prev,
            adx_subscore=adx_subscore,
            btc_residual_alpha=residual_24h,
            rvol_4h=rvol_4h,
            asymmetric_rr=bracket.asymmetric_rr,
            dist_to_trigger=abs(bracket.breakout_trigger - close) / max(close, Decimal("1e-8")),
            macro_multiplier=macro_mult,
            is_btc_cascade=is_btc_cascade,
            dist_to_entry=abs(close - bracket.suggested_entry) / max(close, Decimal("1e-8")),
            oi_change_1h=derivatives.open_interest_change_1h if derivatives else None,
        )

        final_score = factor_scores.final_composite_score

        # 5-Point Institutional Checklist badges (Auction Market Theory Value Acceptance)
        is_breakout_arch = (
            archetype == SetupLabel.BREAKOUT_LONG
            if isinstance(archetype, SetupLabel)
            else str(archetype) == "BREAKOUT_LONG"
        )
        va_accepted = bool(
            (close >= poc_price * Decimal("0.97") or pos_in_range >= Decimal("0.35"))
            if is_breakout_arch
            else (
                (close >= val_price * Decimal("0.96"))
                or (close >= poc_price * Decimal("0.975"))
                or (pos_in_range >= Decimal("0.18"))
            )
        )
        # Fix 2 & 4: Smart Money Absorption verification (aligned with Gate L6 tolerances)
        is_deriv_flow_ok = bool(
            gate_details.get("L6", True)
            and derivatives is not None
            and (
                (oi_change_7d is not None and oi_change_7d >= Decimal("-0.030"))
                or (
                    self._feature_contract == "discovery_v2"
                    and oi_delta_24h_val is not None
                    and oi_delta_24h_val >= Decimal("0.020")
                )
            )
        )
        if self._feature_contract == "discovery_v2":
            is_deriv_flow_ok = derivatives is not None and gate_details.get("L6") is True
        checklist_verification = ChecklistVerification(
            value_acceptance=va_accepted,
            volatility_structure=(
                bb_inside_kc
                or bandwidth_current <= Decimal("0.24")
                or (
                    self._feature_contract == "discovery_v2"
                    and gate_details.get("L5") is True
                    and bandwidth_current <= Decimal("0.30")
                )
            ),
            momentum_alignment=(ema20_4h >= ema50_4h and macd_hist_4h >= macd_hist_4h_prev),
            volume_microstructure=(
                vol_contraction_ratio <= Decimal("1.0")
                or rvol_4h >= Decimal("1.25")
                or (bb_inside_kc and bandwidth_current <= Decimal("0.10"))
            ),
            derivatives_positioning=is_deriv_flow_ok,
        )

        # Macro Overextension & Conviction (uses supplied COI when active, else explicit neutral 50.0)
        coi = self._effective_coi
        p_win, conviction = compute_p_win_and_conviction(
            direction=Direction.LONG,
            archetype=archetype,
            quantitative_score=final_score,
            coi=coi,
            checklist_passed=checklist_verification.passed_count,
        )

        # 3-Tier Conditional Mathematical Expectancy (EV_R) and Grade
        ev_r = compute_3tier_ev_r(
            p_win=p_win,
            r_t1=bracket.r_t1,
            r_t2=bracket.r_t2,
            r_t3=bracket.r_t3,
            spaced_t1_calibration=self._settings.kinetic_ignition_v33_enabled,
        )
        grade = classify_opportunity_grade(
            ev_r=ev_r,
            conviction=conviction,
            asymmetric_rr=bracket.asymmetric_rr,
            checklist_passed=checklist_verification.passed_count,
        )
        # Universal Invariant 4: Coherent state consistency
        if breakout_status == "HIGH_REJECTION_RISK":
            absorption_score = min(absorption_score, 44.0)
            if grade == OpportunityGrade.GRADE_A:
                grade = OpportunityGrade.GRADE_B

        # Fix 5: Do NOT set breakout_readiness_status = "BREAKOUT_CONFIRMED" when current_price < breakout_trigger or momentum_alignment == False!
        if breakout_status == "BREAKOUT_CONFIRMED" and (close < bracket.breakout_trigger or not checklist_verification.momentum_alignment):
            breakout_status = "RETEST_ONLY_WAIT_FOR_DIP"

        poc_desc = (
            f"Accepted above 30d POC (${float(poc_price):.4f}) | VAH: ${float(vah_price):.4f}"
            if close >= poc_price
            else f"Holding Value Area Base: VAL ${float(val_price):.4f} | POC ${float(poc_price):.4f}"
        )

        anti_chase_str = f"Anti-Chasing Validated: 72h excursion {float(exc_72h*100):.1f}%, dist from high {float(dist_high_72h*100):.1f}%"
        if rsi_1d is not None:
            anti_chase_str += f", 1D RSI {float(rsi_1d):.1f}"
        if rsi_1w is not None:
            anti_chase_str += f", 1W RSI {float(rsi_1w):.1f}"

        # Rationale construction
        rationale: list[str] = [
            f"Archetype: {archetype.value} | Conviction: {float(conviction):.1f} | Grade: {grade.value}",
            f"Execution Mode: {bracket.execution_mode} | Resistance Absorption: {absorption_score:.1f}/100 ({breakout_status})",
            anti_chase_str,
            poc_desc,
        ]
        if vol_contraction_ratio <= Decimal("0.90"):
            rationale.append(f"Volume Dry-Up (7d/14d: {float(vol_contraction_ratio):.2f}x)")
        if oi_change_7d is not None and oi_change_7d >= Decimal("0.05"):
            rationale.append(f"7d Macro OI Growth: {float(oi_change_7d*100):+.1f}%")
        if is_btc_cascade:
            rationale.append(f"WARNING: BTC Velocity Cascade Active ({float(btc_ret_1h*100):.1f}%) — High Long Risk")

        checklist = (
            (
                "Trend Baseline",
                gate_details.get("L1", True),
                f"Trend/base-reclaim checks | Price ${float(close):.4f}, 4H EMA50 ${float(ema50_4h):.4f}",
            ),
            (
                "Anti-Chasing Validated",
                gate_details.get("L2", True),
                f"72h range tight ({float(exc_72h*100):.1f}%)"
                + (f" | 1D RSI {float(rsi_1d):.1f}" if rsi_1d is not None else "")
                + (f" | 1W RSI {float(rsi_1w):.1f}" if rsi_1w is not None else ""),
            ),
            (
                "Value Acceptance",
                gate_details.get("L4", True),
                poc_desc,
            ),
            (
                "Volatility Compression",
                gate_details.get("L5", True),
                f"Bandwidth {float(bandwidth_current):.2f}"
                + (" (BB inside KC Squeeze)" if bb_inside_kc else " (Low Bandwidth)"),
            ),
            (
                "Smart Money Absorption",
                is_deriv_flow_ok,
                (
                    "Missing/Degraded derivatives telemetry"
                    if (derivatives is None or (oi_change_7d is None and oi_delta_24h_val is None))
                    else (
                        f"24h OI {float(oi_delta_24h_val*100):+.1f}% (7d {float((oi_change_7d or Decimal('0'))*100):+.1f}%), funding {float((funding or Decimal('0'))*10000):+.2f} bps"
                        if (
                            self._feature_contract == "discovery_v2"
                            and (oi_change_7d is None or oi_change_7d < Decimal("0.0"))
                            and oi_delta_24h_val is not None
                            and oi_delta_24h_val >= Decimal("0.020")
                        )
                        else (
                            f"7d OI Bleeding ({float((oi_change_7d or Decimal('0'))*100):+.1f}%), funding {float((funding or Decimal('0'))*10000):+.2f} bps"
                            if (oi_change_7d is not None and oi_change_7d < Decimal("-0.030"))
                            else f"7d OI {float((oi_change_7d or Decimal('0'))*100):+.1f}%, funding {float((funding or Decimal('0'))*10000):+.2f} bps"
                        )
                    )
                ),
            ),
        )

        breakdown = CryptoScreenerScoreBreakdown(
            trend_score=factor_scores.trend_momentum_score,
            momentum_score=factor_scores.momentum_score,
            derivatives_score=factor_scores.derivatives_score,
            alpha_score=factor_scores.alpha_score,
            volume_score=factor_scores.volume_score,
            structure_score=factor_scores.value_score,
            macro_multiplier=factor_scores.macro_multiplier,
            final_composite_score=factor_scores.final_composite_score,
        )

        max_size_usd = normalize_quantity(
            min(Decimal("250000"), adv_7d * close * Decimal("0.010")),
            inst.quantity_step,
        )

        recent_candles = tuple(
            {
                "time": int(c.closed_at.timestamp()),
                "open": float(c.open),
                "high": float(c.high),
                "low": float(c.low),
                "close": float(c.close),
                "volume": float(c.volume),
            }
            for c in closed_1h[-200:]
        )

        resistance_ctx = assess_long_resistance_context(
            close=close,
            breakout_trigger=bracket.breakout_trigger,
            closed_1h=closed_1h,
            overhead_shelves=overhead_shelves,
            vah_30d=vah_price,
            high_30d=high_30d,
            vpvr_bins=vp.bins,
            poc_bin_volume=vp.poc_volume,
        )

        return CryptoOpportunity(
            evaluated_at=self._evaluated_at or datetime.now(UTC),
            instrument=inst,
            direction=Direction.LONG,
            regime=CryptoMarketRegime.VOLATILITY_SQUEEZE,
            setup_label=archetype,
            execution_mode=bracket.execution_mode,
            bracket_context=bracket.diagnostic_context,
            resistance_absorption_score=Decimal(str(absorption_score)),
            breakout_readiness_status=breakout_status,
            trigger_distance_pct=resistance_ctx.trigger_distance_pct,
            next_overhead_resistance=resistance_ctx.next_overhead_resistance,
            room_to_next_resistance_pct=resistance_ctx.room_to_next_resistance_pct,
            room_limited=resistance_ctx.room_limited,
            overhead_vpvr_status=resistance_ctx.overhead_vpvr_status,
            resistance_state=resistance_ctx.resistance_state,
            score=final_score,
            score_breakdown=breakdown,
            current_price=close,
            atr14=atr14,
            suggested_entry=bracket.suggested_entry,
            suggested_stop=bracket.invalidation_stop,
            retest_stop=bracket.retest_stop if bracket.retest_stop > 0 else None,
            breakout_stop=bracket.breakout_stop if bracket.breakout_stop > 0 else None,
            suggested_targets=bracket.targets,
            risk_reward_ratio=bracket.asymmetric_rr,
            risk_reward_target_index=2,
            estimated_win_rate_pct=(p_win * Decimal("100.0")).quantize(Decimal("0.1")),
            expected_value_r=ev_r,
            conviction=conviction,
            grade=grade.value,
            checklist_verification=checklist_verification,
            btc_beta=beta.quantize(Decimal("0.01")),
            residual_return_24h=residual_24h.quantize(Decimal("0.0001")),
            funding_rate=funding,
            oi_change_1h=oi_change,
            taker_ratio=taker_ratio,
            taker_ratio_1h=taker_ratio_1h,
            taker_ratio_4h=taker_buy_ratio_4h,
            taker_ratio_24h=derivatives.taker_buy_sell_ratio_24h if derivatives else None,
            taker_ratio_window_hours=4,
            rationale=tuple(rationale),
            macro_narrative=macro_context.narrative(),
            poc_price=poc_price,
            vah_price=vah_price,
            val_price=val_price,
            adv_7d=adv_7d.quantize(Decimal("1")),
            adv_14d=adv_14d.quantize(Decimal("1")),
            volume_contraction_ratio=vol_contraction_ratio.quantize(Decimal("0.01")),
            oi_change_4h=oi_delta_4h_val,
            oi_change_7d=oi_change_7d,
            pullback_entry=bracket.retest_entry,
            breakout_trigger=bracket.breakout_trigger,
            checklist=checklist,
            cvd_24h=cvd_metrics.cvd_24h_change.quantize(Decimal("1")),
            cvd_z_score=cvd_metrics.cvd_z_score,
            orderflow_absorption=cvd_metrics.is_bullish_absorption,
            max_recommended_size_usd=max_size_usd,
            candles=recent_candles,
            is_discovery_tier=is_discovery_tier,
        )

    def _score_distribution_setup(
        self,
        inst: Instrument,
        quote: Quote,
        snap_1h: IndicatorSnapshot,
        closed_1h: Sequence[Candle],
        closed_4h: Sequence[Candle],
        derivatives: DerivativesSnapshot | None,
        macro_context: MacroSentimentContext,
        is_btc_cascade: bool = False,
        btc_ret_1h: Decimal = ZERO,
        beta: Decimal = Decimal("1.0"),
        residual_24h: Decimal = ZERO,
        candles_1d: Sequence[Candle] | None = None,
        candles_1w: Sequence[Candle] | None = None,
        is_discovery_tier: bool = False,
    ) -> CryptoOpportunity | None:
        # Disabled operation retains the exact original evaluator and signature.
        if not self._settings.bearish_continuation_enabled:
            return self._score_reversal_distribution_setup(
                inst=inst,
                quote=quote,
                snap_1h=snap_1h,
                closed_1h=closed_1h,
                closed_4h=closed_4h,
                derivatives=derivatives,
                macro_context=macro_context,
                is_btc_cascade=is_btc_cascade,
                btc_ret_1h=btc_ret_1h,
                beta=beta,
                residual_24h=residual_24h,
                candles_1d=candles_1d,
                candles_1w=candles_1w,
                is_discovery_tier=is_discovery_tier,
            )
        # The old reversal scorer needs 210 hourly bars. That must not become
        # an accidental admission requirement for the independent continuation path.
        reversal = (
            self._score_reversal_distribution_setup(
                inst=inst,
                quote=quote,
                snap_1h=snap_1h,
                closed_1h=closed_1h,
                closed_4h=closed_4h,
                derivatives=derivatives,
                macro_context=macro_context,
                is_btc_cascade=is_btc_cascade,
                btc_ret_1h=btc_ret_1h,
                beta=beta,
                residual_24h=residual_24h,
                candles_1d=candles_1d,
                candles_1w=candles_1w,
                is_discovery_tier=is_discovery_tier,
            )
            if len(closed_1h) >= 210 and inst.id.symbol not in self._continuation_current
            else None
        )
        if reversal is not None:
            return reversal
        if derivatives is not None and self._continuation_context is not None and inst.id.symbol not in self._continuation_current:
            return None
        context = self._continuation_current.get(inst.id.symbol, {})
        if context.get("status", "current") != "current":
            self._note(inst.id.symbol, "continuation_rejection", "refresh_unavailable")
            return None
        return score_continuation(
            inst,
            context.get("quote", quote),
            context.get("hourly", closed_1h),
            context.get("four_hour", closed_4h),
            now=context.get("decision_at", self._evaluated_at or datetime.now(UTC)),
            derivatives=derivatives,
            note=self._note,
            macro_narrative="Experimental bearish continuation",
            beta=beta,
            residual=residual_24h,
            is_discovery_tier=is_discovery_tier,
        )

    def _score_reversal_distribution_setup(
        self,
        inst: Instrument,
        quote: Quote,
        snap_1h: IndicatorSnapshot,
        closed_1h: Sequence[Candle],
        closed_4h: Sequence[Candle],
        derivatives: DerivativesSnapshot | None,
        macro_context: MacroSentimentContext,
        is_btc_cascade: bool = False,
        btc_ret_1h: Decimal = ZERO,
        beta: Decimal = Decimal("1.0"),
        residual_24h: Decimal = ZERO,
        candles_1d: Sequence[Candle] | None = None,
        candles_1w: Sequence[Candle] | None = None,
        is_discovery_tier: bool = False,
    ) -> CryptoOpportunity | None:
        """Deep institutional short screening engine according to AGENT.md V2.5:

        Evaluates:
        1. 30-Day 1H Triangular Kernel VPVR (720 x 1H bars)
        2. Multi-Timeframe RSI Overbought & Bearish Divergences (4H & Daily)
        3. Multi-Timeframe MACD Bearish Momentum & Deceleration
        4. Setup Archetype Classification (UTAD_DIVERGENCE_SHORT, EXHAUSTION_REVERSAL_SHORT, DISTRIBUTION_SHORT)
        5. Mandatory Screening Gates S1-S5
        6. 5-Level Execution Bracket Construction with Tick-Size Normalization
        7. Regime-Adaptive 5-Factor Scoring, MOEA Conviction, and 3-Tier EV_R
        8. 5-Point Institutional Checklist badges
        """
        close = snap_1h.close
        atr14 = snap_1h.atr14
        closes_4h = [c.close for c in closed_4h]
        if len(closes_4h) < 20:
            self._note(inst.id.symbol, "distribution_rejection", "insufficient_4h_bars", bars=len(closes_4h))
            return None

        ema20_4h = ema(closes_4h, 20)[-1]
        ema50_4h = ema(closes_4h, 50)[-1] if len(closes_4h) >= 50 else ema20_4h
        atr14_4h = atr(closed_4h, 14)[-1]

        # 1. 30-Day VPVR Window (180 4H bars = 720 hours = 30 days)
        vpvr_window = closed_4h[-180:] if len(closed_4h) >= 180 else (closed_4h if closed_4h else closed_1h[-720:])
        vp = volume_profile(vpvr_window, bins=50, tick_size=inst.price_tick)
        poc_price = vp.poc_price
        vah_price = vp.vah_price
        val_price = vp.val_price
        high_30d = max(c.high for c in vpvr_window)
        low_30d = min(c.low for c in vpvr_window)
        if low_30d <= ZERO or high_30d <= low_30d:
            self._note(inst.id.symbol, "distribution_rejection", "invalid_30d_range")
            return None
        range_height_30d = (high_30d - low_30d) / max(low_30d, Decimal("1e-8"))

        # 2. Multi-Timeframe Candle Resampling & RSI
        d_bars = (
            [c for c in candles_1d if c.closed]
            if (candles_1d and len(candles_1d) >= 15)
            else (resample_candles(closed_4h, "1d") if closed_4h else [])
        )
        closed_1d = d_bars
        w_bars = candles_1w if (candles_1w and len(candles_1w) >= 15) else (resample_candles(closed_1d, "1w") if closed_1d else [])
        closes_1d = [c.close for c in closed_1d]
        closes_1w = [c.close for c in w_bars]

        rsi_4h_series = rsi(closes_4h, 14)
        rsi_4h = rsi_4h_series[-1] if rsi_4h_series else Decimal("50")

        rsi_1d_series = rsi(closes_1d, 14) if len(closes_1d) >= 15 else []
        rsi_1d = rsi_1d_series[-1] if rsi_1d_series else rsi_4h

        rsi_1w_series = rsi(closes_1w, 14) if len(closes_1w) >= 15 else []
        rsi_1w = rsi_1w_series[-1] if rsi_1w_series else (rsi_1d if rsi_1d else rsi_4h)

        # 3. Bearish Divergence Algorithms (RSI & MACD)
        rsi_divs_4h = confirmed_rsi_divergences(closed_4h, lookback=48, min_rsi_delta=Decimal("2.0"))
        has_bearish_rsi_div_4h = any(d.kind == "bearish" for d in rsi_divs_4h)
        macd_divs_4h = confirmed_macd_divergences(closed_4h, lookback=48)
        has_bearish_macd_div_4h = any(d.kind == "bearish" for d in macd_divs_4h)

        rsi_divs_1d = confirmed_rsi_divergences(closed_1d, lookback=30, min_rsi_delta=Decimal("2.0")) if len(closed_1d) >= 20 else ()
        has_bearish_rsi_div_1d = any(d.kind == "bearish" for d in rsi_divs_1d)
        macd_divs_1d = confirmed_macd_divergences(closed_1d, lookback=30) if len(closed_1d) >= 30 else ()
        has_bearish_macd_div_1d = any(d.kind == "bearish" for d in macd_divs_1d)

        has_bearish_divergence = (
            has_bearish_rsi_div_4h or has_bearish_macd_div_4h or has_bearish_rsi_div_1d or has_bearish_macd_div_1d
        )

        # 4. Multi-Timeframe MACD
        macd_line_4h, macd_sig_4h, macd_hist_4h_series = macd(closes_4h)
        macd_hist_4h = macd_hist_4h_series[-1] if macd_hist_4h_series else ZERO
        macd_hist_4h_prev = macd_hist_4h_series[-2] if len(macd_hist_4h_series) >= 2 else macd_hist_4h
        is_4h_macd_bearish_cross = len(macd_line_4h) >= 2 and (macd_line_4h[-1] <= macd_sig_4h[-1])
        is_4h_hist_negative = macd_hist_4h < ZERO
        is_4h_hist_decelerating = len(macd_hist_4h_series) >= 2 and (macd_hist_4h < macd_hist_4h_prev)
        is_1h_macd_bearish = snap_1h.macd_hist < ZERO or snap_1h.macd_line <= snap_1h.macd_signal_line

        # 5. Volatility & Volume Contraction
        bb_upper_4h, bb_mid_4h, bb_lower_4h, bbw_4h = bollinger_bands(closes_4h, 20, Decimal("2.0"))
        kc_upper_4h, kc_mid_4h, kc_lower_4h = keltner_channels(closed_4h, 20, Decimal("1.5"))
        bb_inside_kc = (bb_lower_4h[-1] >= kc_lower_4h[-1]) and (bb_upper_4h[-1] <= kc_upper_4h[-1])

        avg_vol_20 = (
            sum(c.volume for c in closed_4h[-20:]) / Decimal("20")
            if len(closed_4h) >= 20
            else Decimal("1")
        )
        vol_drying = closed_4h[-1].volume < (avg_vol_20 * Decimal("0.95"))
        recent_bars_4h = closed_4h[-8:]
        has_climax_wick = any(
            b.volume > (avg_vol_20 * Decimal("1.3"))
            and (b.high - max(b.open, b.close)) >= ((b.high - b.low) * Decimal("0.35"))
            for b in recent_bars_4h
        )
        upper_wick_ratio_4h = max(
            ((b.high - max(b.open, b.close)) / max(b.high - b.low, Decimal("1e-8")))
            for b in recent_bars_4h
        ) if recent_bars_4h else Decimal("0")
        adv_7d, adv_14d, vol_contraction_ratio = volume_contraction_metrics(closed_1h, 7, 14)

        # 6. Returns, Swings, and Dates
        ret_24h = _return_over(closed_1h, 24)
        ret_7d = _return_over(closed_1h, 168) if len(closed_1h) >= 169 else ZERO
        ret_14d = _return_over(closed_1h, 336) if len(closed_1h) >= 337 else ret_7d
        high_24h = max(c.high for c in closed_1h[-24:]) if len(closed_1h) >= 24 else close
        high_7d = max(c.high for c in closed_1h[-168:]) if len(closed_1h) >= 168 else high_30d

        high_idx = max(range(len(vpvr_window)), key=lambda i: vpvr_window[i].high)
        bars_since_high = len(vpvr_window) - 1 - high_idx
        days_since_30d_high = Decimal(str(bars_since_high)) / Decimal("24")

        local_consolidation_low_4h = min(c.low for c in closed_4h[-12:]) if len(closed_4h) >= 12 else close
        swing_high_4h = max(c.high for c in (closed_4h[-42:] if len(closed_4h) >= 42 else closed_4h))

        # 7. Derivatives positioning & Taker flow
        funding = derivatives.funding_rate if derivatives else None
        oi_change = derivatives.open_interest_change_1h if derivatives else None
        oi_change_7d = derivatives.open_interest_change_7d if derivatives else None
        # Fix 2: Hard veto on Short setups when Stage 2 derivatives has missing 7d OI ("N/A")
        if derivatives is not None and oi_change_7d is None:
            self._note(inst.id.symbol, "distribution_rejection", "missing_7d_oi", enriched=True)
            return None
        taker_ratio_calc = taker_buy_ratio_from_candles(closed_1h, hours=24)
        taker_ratio: Decimal | None
        if derivatives and derivatives.taker_buy_sell_ratio_24h is not None:
            taker_ratio = derivatives.taker_buy_sell_ratio_24h
        else:
            taker_ratio = taker_ratio_calc
        taker_buy_ratio_24h = taker_ratio
        taker_ratio_1h = derivatives.taker_buy_sell_ratio if derivatives else None
        taker_buy_ratio_4h = (
            derivatives.taker_buy_sell_ratio_4h
            if derivatives and derivatives.taker_buy_sell_ratio_4h is not None
            else taker_buy_ratio_from_candles(closed_1h, hours=4)
        )

        # Position in range & run-up
        range_span_30d = high_30d - low_30d
        pos_in_range = (close - low_30d) / max(range_span_30d, Decimal("1e-8"))
        runup_30d = (high_30d - low_30d) / max(low_30d, Decimal("1e-8"))

        open_4h = closed_4h[-1].open if closed_4h else close
        high_4h = closed_4h[-1].high if closed_4h else high_24h
        low_4h = closed_4h[-1].low if closed_4h else close
        low_72h = min(c.low for c in closed_1h[-72:]) if len(closed_1h) >= 72 else low_30d

        basis_bps = (
            derivatives.basis_rate * Decimal("10000.0")
            if (derivatives and derivatives.basis_rate is not None)
            else Decimal("0")
        )

        # 8. Setup Archetype Classification (Priority 1 to 3)
        short_features = ShortArchetypeFeatures(
            close=close,
            high_24h=high_24h,
            high_30d=high_30d,
            ema50_4h=ema50_4h,
            poc_30d=poc_price,
            atr14_4h=atr14_4h,
            has_bearish_div=has_bearish_divergence,
            rsi_4h=rsi_4h,
            rsi_1d=rsi_1d,
            rsi_1w=rsi_1w,
            oi_delta_7d=oi_change_7d,
            upper_wick_ratio_4h=upper_wick_ratio_4h,
            max_ret_30d=range_height_30d,
            taker_buy_ratio_24h=taker_buy_ratio_24h,
            macd_hist_4h=macd_hist_4h,
            pos_in_range_30d=pos_in_range,
            macd_hist_4h_prev=macd_hist_4h_prev,
            runup_30d=runup_30d,
            ret_14d=ret_14d,
        )
        archetype = classify_short_archetype(short_features)
        if archetype is None:
            self._note(
                inst.id.symbol,
                "distribution_rejection",
                "no_short_archetype",
                enriched=derivatives is not None,
                pos_in_range_30d=pos_in_range,
                ret_14d=ret_14d,
                ret_24h=ret_24h,
                rsi_4h=rsi_4h,
                rsi_1d=rsi_1d,
                has_bearish_div=has_bearish_divergence,
                taker_buy_ratio_24h=taker_buy_ratio_24h,
            )
            return None

        # Stage 2 Gate S5 Trapped Longs Guard: Missing Stage 2 derivatives telemetry cannot falsely satisfy crowding gate
        if derivatives is not None and getattr(derivatives, "degraded_telemetry", False):
            if funding is None and oi_change_7d is None:
                self._note(inst.id.symbol, "distribution_rejection", "degraded_stage2_telemetry", enriched=True)
                return None

        # 9. Mandatory Domain Screening Gates S1-S5 (Two-Track Precision Spec)
        gate_inputs = ShortGateInputs(
            close=close,
            ema50_4h=ema50_4h,
            high_7d=high_7d,
            range_height_30d=range_height_30d,
            ret_7d=ret_7d,
            ret_14d=ret_14d,
            high_30d=high_30d,
            low_30d=low_30d,
            days_since_30d_high=days_since_30d_high,
            ema20_4h=ema20_4h,
            atr14_4h=atr14_4h,
            ret_24h=ret_24h,
            rsi_1h=snap_1h.rsi14,
            rsi_4h=rsi_4h,
            has_bearish_div=has_bearish_divergence,
            has_climax_blowoff=(rsi_1d >= Decimal("76.0")) and (upper_wick_ratio_4h >= Decimal("0.45")),
            poc_30d=poc_price,
            macd_hist_4h=macd_hist_4h,
            taker_buy_ratio_24h=taker_buy_ratio_24h,
            funding_rate_8h=funding,
            oi_delta_7d=oi_change_7d,
            oi_delta_1h=oi_change,
            taker_buy_ratio_1h=taker_ratio_1h,
            low_72h=low_72h,
            high_24h=high_24h,
            open_4h=open_4h,
            high_4h=high_4h,
            low_4h=low_4h,
            rsi_1d=rsi_1d,
            macd_hist_4h_prev=macd_hist_4h_prev,
            basis_bps=basis_bps,
            runup_30d=runup_30d,
        )
        gates_passed, gate_details = evaluate_short_gates(gate_inputs, archetype)
        if not gates_passed:
            failed_gates = tuple(name for name, passed in gate_details.items() if not passed)
            anti_squeeze = len(failed_gates) == 5
            self._note(
                inst.id.symbol,
                "distribution_rejection",
                "anti_squeeze_veto" if anti_squeeze else "short_gates_failed",
                enriched=derivatives is not None,
                archetype=archetype.value,
                failed_gates=failed_gates,
                funding_rate_8h=funding,
                oi_delta_7d=oi_change_7d,
                taker_buy_ratio_24h=taker_buy_ratio_24h,
                pos_in_range_30d=pos_in_range,
                **gate_details,
            )
            return None
        self._note(
            inst.id.symbol,
            "distribution_gates",
            "passed",
            enriched=derivatives is not None,
            archetype=archetype.value,
            **gate_details,
        )

        # 10. 5-Level Execution Bracket Construction with Tick-Size Normalization
        try:
            bracket = build_short_bracket(
                close=close,
                ema50_4h=ema50_4h,
                poc_30d=poc_price,
                atr14_4h=atr14_4h,
                local_consolidation_low_4h=local_consolidation_low_4h,
                swing_high_4h=swing_high_4h,
                low_30d=low_30d,
                vah_30d=vah_price,
                val_30d=val_price,
                tick_size=inst.price_tick,
            )
        except InvalidExecutionBracket as exc:
            self._note(inst.id.symbol, "distribution_rejection", "invalid_execution_bracket", detail=str(exc))
            return None

        # 11. Multi-Factor Scoring (0 to 100 via Continuous Short Factor Engine)
        adx_subscore = calculate_adx_subscore(
            archetype, snap_1h.adx14, snap_1h.momentum_reference_adx14, snap_1h.minus_di, snap_1h.plus_di
        )
        closes_4h_calc = [c.close for c in closed_4h]
        ema200_4h = ema(closes_4h_calc, 200)[-1] if len(closes_4h_calc) >= 200 else ema(closes_4h_calc, len(closes_4h_calc))[-1]
        dist_to_trigger = (close - bracket.breakout_trigger) / max(close, Decimal("1e-8"))
        dist_to_entry = abs(close - bracket.suggested_entry) / max(close, Decimal("1e-8"))
        if dist_to_entry > Decimal("0.045"):
            self._note(
                inst.id.symbol,
                "distribution_rejection",
                "dist_to_entry_exceeded",
                enriched=derivatives is not None,
                archetype=archetype.value,
                dist_to_entry=dist_to_entry,
            )
            return None
        if bracket.asymmetric_rr < Decimal("1.40"):
            self._note(
                inst.id.symbol,
                "distribution_rejection",
                "rr_below_floor",
                enriched=derivatives is not None,
                archetype=archetype.value,
                asymmetric_rr=bracket.asymmetric_rr,
            )
            return None
        cvd_val = Decimal(str(quote.cvd_zscore)) if hasattr(quote, "cvd_zscore") and quote.cvd_zscore is not None else Decimal("0.0")

        factor_scores = calculate_continuous_short_factor_scores(
            bandwidth_4h=bbw_4h[-1] if bbw_4h else Decimal("0.20"),
            bb_inside_kc=bb_inside_kc,
            vol_contraction_ratio=vol_contraction_ratio,
            close=close,
            poc_30d=poc_price,
            val_30d=val_price,
            vah_30d=vah_price,
            pos_in_range_30d=pos_in_range,
            ema50_4h=ema50_4h,
            ema200_4h=ema200_4h,
            has_bearish_div=has_bearish_divergence,
            cvd_zscore=cvd_val,
            oi_change_7d=oi_change_7d,
            oi_change_4h=derivatives.open_interest_change_4h if derivatives else None,
            taker_buy_ratio_4h=taker_buy_ratio_4h,
            funding_rate=funding,
            ema20_4h=ema20_4h,
            macd_hist_4h=macd_hist_4h,
            macd_hist_4h_prev=macd_hist_4h_prev,
            adx_subscore=adx_subscore,
            btc_residual_alpha=residual_24h,
            rvol_4h=snap_1h.relative_volume,
            asymmetric_rr=bracket.asymmetric_rr,
            dist_to_trigger=dist_to_trigger,
            macro_multiplier=macro_context.multiplier_for(Direction.SHORT),
            is_btc_cascade=is_btc_cascade,
            upper_wick_ratio_4h=upper_wick_ratio_4h,
            dist_to_entry=dist_to_entry,
            oi_change_1h=derivatives.open_interest_change_1h if derivatives else None,
        )

        final_score = factor_scores.final_composite_score

        # 12. 5-Point Institutional Checklist Badges (Section 8)
        primary_ceiling = max(ema50_4h, poc_price)
        dist_to_ceiling = (primary_ceiling - close) / max(close, Decimal("1e-8"))
        is_active_retest = Decimal("-0.015") <= dist_to_ceiling <= Decimal("0.050")

        track_a_pass = (
            (pos_in_range >= Decimal("0.65"))
            and (close <= high_24h - Decimal("0.45") * atr14)
            and (
                (rsi_1d >= Decimal("72.0") and upper_wick_ratio_4h >= Decimal("0.35"))
                or (has_bearish_divergence and macd_hist_4h < macd_hist_4h_prev)
            )
        )
        track_b_pass = (
            (close <= primary_ceiling * Decimal("1.01"))
            and is_active_retest
            and (macd_hist_4h < ZERO and macd_hist_4h <= macd_hist_4h_prev)
            and taker_buy_ratio_24h is not None and (taker_buy_ratio_24h <= Decimal("0.92"))
        )
        trapped_longs_check = (
            (funding is not None and funding >= Decimal("0.00005"))
            or (basis_bps >= Decimal("4.0"))
        ) and ((oi_change_7d or ZERO) >= Decimal("0.10") or (taker_buy_ratio_24h is not None and taker_buy_ratio_24h <= Decimal("0.92")))
        squeeze_flush_check = (
            (funding is not None and funding <= Decimal("-0.0003"))
            and ((oi_change_7d or ZERO) >= Decimal("0.25"))
            and ((oi_change or ZERO) <= Decimal("-0.015"))
            and taker_ratio_1h is not None and (taker_ratio_1h <= Decimal("0.85"))
        )

        is_utad_or_climax = archetype in (SetupLabel.UTAD_DIVERGENCE_SHORT, SetupLabel.EXHAUSTION_REVERSAL_SHORT)
        if is_utad_or_climax:
            item1_title = "MTF Overbought Exhaustion"
            is_item1_valid = bool(
                rsi_4h >= Decimal("65.0") or rsi_1d >= Decimal("68.0") or (rsi_4h >= Decimal("58.0") and has_bearish_divergence)
            )
            item1_desc = (
                f"4H: {float(rsi_4h):.1f} | 1D: {float(rsi_1d):.1f} (Exhaustion confirmed)"
                if is_item1_valid
                else f"4H: {float(rsi_4h):.1f} | 1D: {float(rsi_1d):.1f} (Not Overbought)"
            )
        else:
            item1_title = "Resistance Retest Ceiling"
            is_item1_valid = bool(is_active_retest)
            item1_desc = (
                f"Retesting 30d POC (${float(poc_price):.4f}) / EMA50 (${float(ema50_4h):.4f}) ceiling (within {float(dist_to_ceiling*100):.1f}%)"
                if is_item1_valid
                else f"Ceiling distance {float(dist_to_ceiling*100):.1f}% outside retest corridor"
            )

        if archetype is SetupLabel.UTAD_DIVERGENCE_SHORT:
            item2_title = "Bearish Divergence"
            is_div_valid = bool(has_bearish_divergence)
            div_desc = (
                "Confirmed 4H/1D Bearish Divergence (RSI & MACD)"
                if is_div_valid
                else "No Confirmed Divergence"
            )
        elif archetype is SetupLabel.EXHAUSTION_REVERSAL_SHORT:
            item2_title = "Divergence / Climax Rejection"
            has_climax_rej = bool(
                upper_wick_ratio_4h >= Decimal("0.35")
                and close <= (high_24h - Decimal("0.45") * atr14)
                and (rsi_4h >= Decimal("70.0") or rsi_1d >= Decimal("70.0"))
            )
            is_div_valid = bool(has_bearish_divergence or has_climax_rej)
            div_desc = (
                "Confirmed 4H/1D Bearish Divergence (RSI & MACD)"
                if has_bearish_divergence
                else (
                    f"Overbought climax rejection ({float(upper_wick_ratio_4h * 100):.0f}% wick)"
                    if has_climax_rej
                    else "No Divergence or Climax Rejection"
                )
            )
        else:
            item2_title = "Divergence / Breakdown Flow"
            has_breakdown_flow = bool(
                close <= ema50_4h
                and macd_hist_4h <= macd_hist_4h_prev
                and taker_buy_ratio_24h is not None
                and taker_buy_ratio_24h <= Decimal("0.95")
            )
            is_div_valid = bool(has_bearish_divergence or has_breakdown_flow)
            div_desc = (
                "Confirmed 4H/1D Bearish Divergence (RSI & MACD)"
                if has_bearish_divergence
                else (
                    "EMA50 breakdown with seller taker dominance"
                    if has_breakdown_flow
                    else "No Divergence or Confirmed Breakdown Flow"
                )
            )
        is_macd_valid = bool(is_4h_macd_bearish_cross or is_4h_hist_negative or is_1h_macd_bearish)
        is_vol_valid = bool(vol_drying or has_climax_wick or is_4h_hist_decelerating)
        is_deriv_valid = bool(trapped_longs_check or squeeze_flush_check or (funding is not None and funding >= Decimal("0.00005")))

        checklist_verification = ChecklistVerification(
            value_acceptance=bool(close <= (high_24h - Decimal("0.45") * atr14) or (close <= primary_ceiling * Decimal("1.01") and pos_in_range >= Decimal("0.45"))),
            volatility_structure=bool(track_a_pass or track_b_pass),
            momentum_alignment=bool(macd_hist_4h < macd_hist_4h_prev or macd_hist_4h < ZERO),
            volume_microstructure=bool(upper_wick_ratio_4h >= Decimal("0.35") or (taker_buy_ratio_24h is not None and taker_buy_ratio_24h <= Decimal("0.92"))),
            derivatives_positioning=is_deriv_valid,
        )

        # 13. Composite Conviction, 3-Tier EV_R, and Opportunity Grade
        coi = self._effective_coi
        p_win, conviction = compute_p_win_and_conviction(
            direction=Direction.SHORT,
            archetype=archetype,
            quantitative_score=final_score,
            coi=coi,
            checklist_passed=checklist_verification.passed_count,
        )
        ev_r = compute_3tier_ev_r(
            p_win=p_win,
            r_t1=bracket.r_t1,
            r_t2=bracket.r_t2,
            r_t3=bracket.r_t3,
        )
        grade = classify_opportunity_grade(
            ev_r=ev_r,
            conviction=conviction,
            asymmetric_rr=bracket.asymmetric_rr,
            checklist_passed=checklist_verification.passed_count,
        )

        # 14. Rationale Construction
        rationale: list[str] = [
            f"Archetype: {archetype.value} | Conviction: {float(conviction):.1f} | Grade: {grade.value}",
            f"MTF RSI: 1W {float(rsi_1w):.1f} | 1D {float(rsi_1d):.1f} | 4H {float(rsi_4h):.1f}",
            f"Distribution Ceiling: 30d POC (${float(poc_price):.4f}) | VAH: ${float(vah_price):.4f}",
        ]
        if has_bearish_divergence:
            rationale.append("Confirmed 4H/1D Regular Bearish Divergence (RSI/MACD)")
        if is_4h_macd_bearish_cross:
            rationale.append("4H MACD Bearish Crossover Below Signal Line")
        if is_btc_cascade:
            rationale.append(f"Macro Tailwind: BTC Flash Dump Active ({float(btc_ret_1h*100):.1f}%)")

        macd_desc = "4H MACD crossed below signal line | Hist decelerating" if is_4h_macd_bearish_cross else ("MACD histogram negative" if is_4h_hist_negative else "Bearish MACD momentum active")
        vol_desc = "Effort vs Result: Volume drying on push, seller dominance" if (vol_drying or has_climax_wick) else f"Volume ratio {float(vol_contraction_ratio):.2f}"
        deriv_desc = (
            f"7d OI {float((oi_change_7d or Decimal('0'))*100):+.1f}%, funding {float((funding or Decimal('0'))*10000):+.2f} bps"
            if derivatives
            else "Derivatives positioning neutral"
        )

        checklist = (
            (item1_title, is_item1_valid, item1_desc),
            (item2_title, is_div_valid, div_desc),
            ("MACD Bearish Crossover", is_macd_valid, macd_desc),
            ("Volume & Momentum Exhaustion", is_vol_valid, vol_desc),
            ("Trapped Longs / Funding", is_deriv_valid, deriv_desc),
        )
        failed_checklist_items = tuple(title for title, passed, _ in checklist if not passed)
        checklist_passed_count = sum(1 for _, passed, _ in checklist if passed)
        self._note(
            inst.id.symbol,
            "distribution_candidate",
            "evaluated",
            enriched=derivatives is not None,
            archetype=archetype.value,
            score=final_score,
            conviction=conviction,
            checklist_passed=checklist_passed_count,
            failed_checklist_items=failed_checklist_items,
            entry=bracket.suggested_entry,
            stop=bracket.invalidation_stop,
            trigger=bracket.breakout_trigger,
            rr=bracket.r_t2,
            pos_in_range_30d=pos_in_range,
        )

        breakdown = CryptoScreenerScoreBreakdown(
            trend_score=factor_scores.trend_breakdown_score,
            momentum_score=factor_scores.momentum_score,
            derivatives_score=factor_scores.derivatives_score,
            alpha_score=factor_scores.alpha_score,
            volume_score=factor_scores.volume_score,
            structure_score=factor_scores.value_rejection_score,
            macro_multiplier=factor_scores.macro_multiplier,
            final_composite_score=factor_scores.final_composite_score,
        )

        cvd_metrics = cumulative_volume_delta_metrics(closed_1h, lookback_window=24)
        max_size_usd = min(Decimal("250000"), (adv_7d * close * Decimal("0.010")).quantize(Decimal("1000")))
        if cvd_metrics.is_bearish_distribution:
            rationale.append(f"Institutional Distribution Footprint: 24h CVD negative ({cvd_metrics.cvd_z_score:+.1f}z) with price compressed")

        recent_candles = tuple(
            {
                "time": int(c.closed_at.timestamp()),
                "open": float(c.open),
                "high": float(c.high),
                "low": float(c.low),
                "close": float(c.close),
                "volume": float(c.volume),
            }
            for c in closed_1h[-200:]
        )

        return CryptoOpportunity(
            evaluated_at=self._evaluated_at or datetime.now(UTC),
            instrument=inst,
            direction=Direction.SHORT,
            execution_mode=bracket.execution_mode,
            regime=CryptoMarketRegime.VOLATILITY_SQUEEZE if bb_inside_kc else CryptoMarketRegime.MEAN_REVERTING_RANGE,
            setup_label=archetype,
            score=final_score,
            score_breakdown=breakdown,
            current_price=close,
            atr14=atr14,
            suggested_entry=bracket.suggested_entry,
            suggested_stop=bracket.invalidation_stop,
            retest_stop=bracket.retest_stop if bracket.retest_stop > 0 else None,
            breakout_stop=bracket.breakout_stop if bracket.breakout_stop > 0 else None,
            suggested_targets=bracket.targets,
            risk_reward_ratio=bracket.r_t2,
            estimated_win_rate_pct=(p_win * Decimal("100.0")).quantize(Decimal("0.1")),
            expected_value_r=ev_r,
            conviction=conviction,
            grade=grade.value,
            checklist_verification=checklist_verification,
            btc_beta=beta.quantize(Decimal("0.01")),
            residual_return_24h=residual_24h.quantize(Decimal("0.0001")),
            funding_rate=funding,
            oi_change_1h=oi_change,
            taker_ratio=taker_ratio,
            taker_ratio_1h=taker_ratio_1h,
            taker_ratio_4h=taker_buy_ratio_4h,
            taker_ratio_24h=taker_buy_ratio_24h,
            taker_ratio_window_hours=24,
            rationale=tuple(rationale),
            macro_narrative=macro_context.narrative(),
            poc_price=poc_price,
            vah_price=vah_price,
            val_price=val_price,
            adv_7d=adv_7d.quantize(Decimal("1")),
            adv_14d=adv_14d.quantize(Decimal("1")),
            volume_contraction_ratio=vol_contraction_ratio.quantize(Decimal("0.01")),
            oi_change_4h=derivatives.open_interest_change_4h if derivatives else None,
            oi_change_7d=oi_change_7d,
            pullback_entry=bracket.retest_entry,
            breakout_trigger=bracket.breakout_trigger,
            checklist=checklist,
            cvd_24h=cvd_metrics.cvd_24h_change.quantize(Decimal("1")),
            cvd_z_score=cvd_metrics.cvd_z_score,
            orderflow_absorption=cvd_metrics.is_bearish_distribution,
            max_recommended_size_usd=max_size_usd,
            candles=recent_candles,
            is_discovery_tier=is_discovery_tier,
        )

    def _calc_residual_alpha(
        self,
        asset_candles: Sequence[Candle],
        btc_candles: Sequence[Candle],
    ) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
        """Compute rolling 7-day beta and 6h, 24h, 7d residual returns against BTC."""
        if len(asset_candles) < 25 or len(btc_candles) < 25:
            return Decimal("1.0"), Decimal("0.8"), ZERO, ZERO, ZERO

        lookback = min(len(asset_candles) - 1, len(btc_candles) - 1, 168)
        beta, corr = beta_correlation(asset_candles, btc_candles, lookback=lookback)
        if beta is None:
            beta = Decimal("1.0")
        if corr is None:
            corr = Decimal("0.8")

        ret_6h = _return_over(asset_candles, 6) if len(asset_candles) >= 7 else ZERO
        ret_24h = _return_over(asset_candles, 24) if len(asset_candles) >= 25 else ZERO
        ret_7d = _return_over(asset_candles, 168) if len(asset_candles) >= 169 else ret_24h

        btc_6h = _return_over(btc_candles, 6) if len(btc_candles) >= 7 else ZERO
        btc_24h = _return_over(btc_candles, 24) if len(btc_candles) >= 25 else ZERO
        btc_7d = _return_over(btc_candles, 168) if len(btc_candles) >= 169 else btc_24h

        res_6h = ret_6h - beta * btc_6h
        res_24h = ret_24h - beta * btc_24h
        res_7d = ret_7d - beta * btc_7d

        return beta, corr, res_24h, res_6h, res_7d

    def _classify_regime(
        self,
        snap: IndicatorSnapshot,
        ema20_4h: Decimal,
        ema50_4h: Decimal,
    ) -> CryptoMarketRegime:
        """Classify crypto market regime using multi-TF EMAs, ADX, and Choppiness."""
        close = snap.close
        chop = snap.choppiness
        adx14 = snap.adx14

        # 1. Squeeze / Low Volatility Compression
        if chop >= Decimal("62") and adx14 < Decimal("20"):
            return CryptoMarketRegime.VOLATILITY_SQUEEZE

        # 2. Strong Trend Up
        if (
            snap.ema9 > snap.ema20 > snap.ema50 > snap.ema200
            and close > snap.ema20
            and adx14 >= Decimal("25")
            and snap.plus_di > snap.minus_di
            and chop < Decimal("50")
            and ema20_4h > ema50_4h
        ):
            return CryptoMarketRegime.STRONG_TREND_UP

        # 3. Strong Trend Down
        if (
            snap.ema9 < snap.ema20 < snap.ema50 < snap.ema200
            and close < snap.ema20
            and adx14 >= Decimal("25")
            and snap.minus_di > snap.plus_di
            and chop < Decimal("50")
            and ema20_4h < ema50_4h
        ):
            return CryptoMarketRegime.STRONG_TREND_DOWN

        # 4. Emerging Trend Up
        if (
            snap.ema20 > snap.ema50
            and close > snap.ema20
            and snap.plus_di > snap.minus_di
            and (adx14 >= Decimal("18") or snap.momentum_normalized > ZERO)
        ):
            return CryptoMarketRegime.EMERGING_TREND_UP

        # 5. Emerging Trend Down
        if (
            snap.ema20 < snap.ema50
            and close < snap.ema20
            and snap.minus_di > snap.plus_di
            and (adx14 >= Decimal("18") or snap.momentum_normalized < ZERO)
        ):
            return CryptoMarketRegime.EMERGING_TREND_DOWN

        # 6. Mean-Reverting Range
        if adx14 < Decimal("20") and chop >= Decimal("55"):
            return CryptoMarketRegime.MEAN_REVERTING_RANGE

        return CryptoMarketRegime.CHOPPY_NOISE

    def _score_setup(
        self,
        direction: Direction,
        inst: Instrument,
        quote: Quote,
        snap_1h: IndicatorSnapshot,
        ema20_4h: Decimal,
        ema50_4h: Decimal,
        rsi_4h: Decimal,
        regime: CryptoMarketRegime,
        support: Decimal | None,
        resistance: Decimal | None,
        struct_trend: str,
        beta: Decimal,
        residual_24h: Decimal,
        residual_6h: Decimal,
        residual_7d: Decimal,
        derivatives: DerivativesSnapshot | None,
        macro_context: MacroSentimentContext,
        closed_1h: Sequence[Candle],
        closed_4h: Sequence[Candle] = (),
        is_discovery_tier: bool = False,
    ) -> CryptoOpportunity | None:
        """Score a specific directional setup and identify setup label and execution bracket."""
        is_long = direction is Direction.LONG
        close = snap_1h.close
        atr14 = snap_1h.atr14
        rationale: list[str] = []

        # --- Anti-Chasing & Value Acceptance Hard Gates ---
        if is_long:
            # 1. Reject already-exploded parabolic blow-off pumps (e.g. WUSDT +55%, GTCUSDT +73%)
            ret_24h = _return_over(closed_1h, 24)
            if ret_24h > Decimal("0.20") or close > (snap_1h.ema20 * Decimal("1.10")):
                return None
            if len(closed_1h) >= 72:
                last_72h = closed_1h[-72:]
                high_72h = max(c.high for c in last_72h)
                low_72h = min(c.low for c in last_72h)
                if low_72h > ZERO and ((high_72h - low_72h) / low_72h) > Decimal("0.30"):
                    return None

            # 2. Mandatory Value Acceptance: Price MUST be accepted at or above 30d POC
            # Tokens trading below POC (e.g. NILUSDT) have trapped overhead supply -> reject!
            if closed_4h:
                base_window = closed_4h[-180:] if len(closed_4h) >= 180 else closed_4h
                vp = (
            hybrid_volume_profile(closed_1h, closed_4h, tick_size=inst.price_tick)
            if self._settings.kinetic_ignition_v33_enabled
            else volume_profile(base_window, bins=50, tick_size=inst.price_tick)
        )
                if close < (vp.poc_price * Decimal("0.985")):
                    return None
        else:
            # Short Anti-Chasing & Floor Blacklist Hard Gates:
            # 1. Reject already dumped tokens (> 18% in 24h or > 35% excursion in 72h)
            ret_24h = _return_over(closed_1h, 24)
            if ret_24h < Decimal("-0.18") or close < (snap_1h.ema20 * Decimal("0.90")):
                return None
            if len(closed_1h) >= 72:
                last_72h = closed_1h[-72:]
                high_72h = max(c.high for c in last_72h)
                low_72h = min(c.low for c in last_72h)
                if low_72h > ZERO and ((high_72h - low_72h) / low_72h) > Decimal("0.35"):
                    return None
            # 2. Macro Overextension & Upper Range: Never short tokens in the lower half of range or without prior run-up
            if closed_4h:
                base_window = closed_4h[-120:] if len(closed_4h) >= 120 else closed_4h
                high_30d = max(c.high for c in base_window)
                low_30d = min(c.low for c in base_window)
                if high_30d > low_30d:
                    pos_in_range = (close - low_30d) / (high_30d - low_30d)
                    range_height = (high_30d - low_30d) / low_30d
                    if pos_in_range < Decimal("0.50"):
                        return None
                    if range_height < Decimal("0.18"):
                        return None

        # --- 1. Trend Score (0-100) ---
        trend_score = ZERO
        if is_long:
            if close > snap_1h.ema20:
                trend_score += Decimal("20")
            if snap_1h.ema20 > snap_1h.ema50:
                trend_score += Decimal("20")
            if snap_1h.ema50 > snap_1h.ema200:
                trend_score += Decimal("20")
            if ema20_4h > ema50_4h:
                trend_score += Decimal("20")
            if snap_1h.plus_di > snap_1h.minus_di:
                trend_score += Decimal("10")
            if snap_1h.adx14 >= Decimal("25"):
                trend_score += Decimal("10")
        else:
            if close < snap_1h.ema20:
                trend_score += Decimal("20")
            if snap_1h.ema20 < snap_1h.ema50:
                trend_score += Decimal("20")
            if snap_1h.ema50 < snap_1h.ema200:
                trend_score += Decimal("20")
            if ema20_4h < ema50_4h:
                trend_score += Decimal("20")
            if snap_1h.minus_di > snap_1h.plus_di:
                trend_score += Decimal("10")
            if snap_1h.adx14 >= Decimal("25"):
                trend_score += Decimal("10")

        # --- 2. Momentum Score (0-100) ---
        mom_score = ZERO
        if is_long:
            if snap_1h.momentum_normalized > ZERO:
                mom_score += Decimal("30")
            if snap_1h.macd_hist > snap_1h.momentum_reference_macd_hist:
                mom_score += Decimal("25")
            if Decimal("50") <= snap_1h.rsi14 <= Decimal("68"):
                mom_score += Decimal("25")
            elif snap_1h.rsi14 > Decimal("68") and snap_1h.rsi14 <= Decimal("75"):
                mom_score += Decimal("10")
            if snap_1h.macd_line > snap_1h.macd_signal_line:
                mom_score += Decimal("20")
        else:
            if snap_1h.momentum_normalized < ZERO:
                mom_score += Decimal("30")
            if snap_1h.macd_hist < snap_1h.momentum_reference_macd_hist:
                mom_score += Decimal("25")
            if Decimal("32") <= snap_1h.rsi14 <= Decimal("50"):
                mom_score += Decimal("25")
            elif snap_1h.rsi14 < Decimal("32") and snap_1h.rsi14 >= Decimal("25"):
                mom_score += Decimal("10")
            if snap_1h.macd_line < snap_1h.macd_signal_line:
                mom_score += Decimal("20")

        # --- 3. Derivatives Score (0-100) ---
        deriv_score = Decimal("50")  # neutral baseline if no derivatives data
        funding_rate = derivatives.funding_rate if derivatives else None
        oi_change = derivatives.open_interest_change_1h if derivatives else None
        taker_ratio = derivatives.taker_buy_sell_ratio if derivatives else None

        if derivatives is not None:
            deriv_score = ZERO
            # Funding rate contrarian dynamics:
            # Negative funding (< 0) in long = shorts paying longs, massive squeeze fuel
            if derivatives.funding_rate is not None:
                if is_long:
                    if derivatives.funding_rate < Decimal("-0.0001"):
                        deriv_score += Decimal("35")
                        rationale.append(f"Shorts paying longs: funding {float(derivatives.funding_rate*10000):.1f} bps (Squeeze fuel)")
                    elif derivatives.funding_rate <= Decimal("0.0001"):
                        deriv_score += Decimal("25")
                    elif derivatives.funding_rate > Decimal("0.0005"):
                        # Heavy long crowdedness
                        deriv_score += Decimal("5")
                    else:
                        deriv_score += Decimal("15")
                else:
                    if derivatives.funding_rate > Decimal("0.0005"):
                        deriv_score += Decimal("35")
                        rationale.append(f"Longs paying shorts: funding {float(derivatives.funding_rate*10000):.1f} bps (Long trap)")
                    elif derivatives.funding_rate >= Decimal("0"):
                        deriv_score += Decimal("25")
                    elif derivatives.funding_rate < Decimal("-0.0003"):
                        deriv_score += Decimal("5")
                    else:
                        deriv_score += Decimal("15")

            # Open Interest velocity
            if derivatives.open_interest_change_1h is not None:
                oi_chg = derivatives.open_interest_change_1h
                if is_long:
                    if oi_chg > Decimal("0.02") and close > snap_1h.ema20:
                        deriv_score += Decimal("30")
                        rationale.append(f"OI expanding with price (+{float(oi_chg*100):.1f}% 1h)")
                    elif oi_chg < Decimal("-0.02"):
                        deriv_score += Decimal("15")
                else:
                    if oi_chg > Decimal("0.02") and close < snap_1h.ema20:
                        deriv_score += Decimal("30")
                        rationale.append(f"OI expanding into downtrend (+{float(oi_chg*100):.1f}% 1h)")
                    elif oi_chg < Decimal("-0.02"):
                        deriv_score += Decimal("15")

            # Taker Buy/Sell ratio
            if is_long and taker_ratio is not None:
                if taker_ratio >= Decimal("1.15"):
                    deriv_score += Decimal("20")
                    rationale.append(f"Taker buy aggression ({float(taker_ratio):.2f})")
                elif taker_ratio >= Decimal("1.0"):
                    deriv_score += Decimal("10")
            elif not is_long and taker_ratio is not None:
                if taker_ratio <= Decimal("0.85"):
                    deriv_score += Decimal("20")
                    rationale.append(f"Taker sell aggression ({float(taker_ratio):.2f})")
                elif taker_ratio <= Decimal("1.0"):
                    deriv_score += Decimal("10")

            # Depth imbalance
            if is_long and derivatives.depth_imbalance > Decimal("0.10") or not is_long and derivatives.depth_imbalance < Decimal("-0.10"):
                deriv_score += Decimal("15")
            else:
                deriv_score += Decimal("5")

        # --- 4. Alpha Score (BTC-Residual Alpha) (0-100) ---
        alpha_score = ZERO
        if is_long:
            if residual_24h > Decimal("0.03"):
                alpha_score += Decimal("40")
                rationale.append(f"Strong 24h BTC-residual alpha (+{float(residual_24h*100):.1f}%)")
            elif residual_24h > ZERO:
                alpha_score += Decimal("25")
            if residual_6h > Decimal("0.01"):
                alpha_score += Decimal("30")
            elif residual_6h > ZERO:
                alpha_score += Decimal("15")
            if residual_7d > ZERO:
                alpha_score += Decimal("20")
            if beta < Decimal("1.2"):
                alpha_score += Decimal("10")
        else:
            if residual_24h < Decimal("-0.03"):
                alpha_score += Decimal("40")
                rationale.append(f"Severe 24h underperformance vs BTC ({float(residual_24h*100):.1f}%)")
            elif residual_24h < ZERO:
                alpha_score += Decimal("25")
            if residual_6h < Decimal("-0.01"):
                alpha_score += Decimal("30")
            elif residual_6h < ZERO:
                alpha_score += Decimal("15")
            if residual_7d < ZERO:
                alpha_score += Decimal("20")
            if beta > Decimal("1.0"):
                alpha_score += Decimal("10")

        # --- 5. Volume Score (0-100) ---
        vol_score = ZERO
        part_ratio = _participation_ratio(closed_1h)
        if snap_1h.relative_volume >= Decimal("1.5"):
            vol_score += Decimal("50")
            rationale.append(f"Volume surge ({float(snap_1h.relative_volume):.1f}x 20-bar avg)")
        elif snap_1h.relative_volume >= Decimal("1.1"):
            vol_score += Decimal("30")
        if part_ratio >= Decimal("1.25"):
            vol_score += Decimal("30")
        if quote.quote_volume_24h > Decimal("5000000"):
            vol_score += Decimal("20")

        # --- 6. Structure Score & Key Levels (0-100) ---
        struct_score = Decimal("50")
        opposing_level = resistance if is_long else support
        if opposing_level is not None and atr14 > ZERO:
            dist_to_opposing = (
                (opposing_level - close) if is_long else (close - opposing_level)
            ) / atr14
            if dist_to_opposing >= Decimal("2.5"):
                struct_score = Decimal("90")
                rationale.append(f"Ample room to run ({float(dist_to_opposing):.1f} ATR to opposing level)")
            elif dist_to_opposing >= Decimal("1.5"):
                struct_score = Decimal("70")
            else:
                struct_score = Decimal("30")

        # --- Setup Label Identification ---
        setup = SetupLabel.NO_SETUP
        if is_long:
            # 1. Squeeze Long
            if (
                funding_rate is not None
                and funding_rate < Decimal("-0.0001")
                and oi_change is not None
                and oi_change > Decimal("0.01")
                and close > snap_1h.ema20
            ):
                setup = SetupLabel.SQUEEZE_LONG
                rationale.append("High-probability Short Squeeze Setup")
            # 2. Breakout Long
            elif (
                regime in (CryptoMarketRegime.STRONG_TREND_UP, CryptoMarketRegime.VOLATILITY_SQUEEZE)
                and close > snap_1h.ema9
                and snap_1h.relative_volume >= Decimal("1.25")
                and snap_1h.momentum_normalized > ZERO
            ):
                setup = SetupLabel.BREAKOUT_LONG
                rationale.append("Trend Breakout with volume expansion")
            # 3. Continuation Long
            elif (
                regime is CryptoMarketRegime.STRONG_TREND_UP
                and close >= snap_1h.ema20
                and snap_1h.rsi14 >= Decimal("48")
                and residual_24h > ZERO
            ):
                setup = SetupLabel.CONTINUATION_LONG
                rationale.append("Trend Continuation on EMA20 pullback")
            # 4. Momentum Emerging Long
            elif (
                regime is CryptoMarketRegime.EMERGING_TREND_UP
                and snap_1h.momentum_normalized > ZERO
                and snap_1h.macd_hist > ZERO
            ):
                setup = SetupLabel.MOMENTUM_EMERGING_LONG
                rationale.append("Early phase momentum transition")
            # 5. Range Fade Long
            elif (
                regime is CryptoMarketRegime.MEAN_REVERTING_RANGE
                and snap_1h.rsi14 <= Decimal("35")
                and support is not None
                and abs(close - support) <= Decimal("0.8") * atr14
            ):
                setup = SetupLabel.RANGE_FADE_LONG
                rationale.append("Mean-reversion bounce off key support")
        else:
            # Short setups
            if (
                funding_rate is not None
                and funding_rate > Decimal("0.0005")
                and oi_change is not None
                and oi_change > Decimal("0.01")
                and close < snap_1h.ema20
            ):
                setup = SetupLabel.SQUEEZE_SHORT
                rationale.append("High-probability Long Liquidation Flush Setup")
            elif (
                regime in (CryptoMarketRegime.STRONG_TREND_DOWN, CryptoMarketRegime.VOLATILITY_SQUEEZE)
                and close < snap_1h.ema9
                and snap_1h.relative_volume >= Decimal("1.25")
                and snap_1h.momentum_normalized < ZERO
            ):
                setup = SetupLabel.BREAKOUT_SHORT
                rationale.append("Downtrend Breakdown with volume expansion")
            elif (
                regime is CryptoMarketRegime.STRONG_TREND_DOWN
                and close <= snap_1h.ema20
                and snap_1h.rsi14 <= Decimal("52")
                and residual_24h < ZERO
            ):
                setup = SetupLabel.CONTINUATION_SHORT
                rationale.append("Downtrend Continuation on EMA20 rally")
            elif (
                regime is CryptoMarketRegime.EMERGING_TREND_DOWN
                and snap_1h.momentum_normalized < ZERO
                and snap_1h.macd_hist < ZERO
            ):
                setup = SetupLabel.MOMENTUM_EMERGING_SHORT
                rationale.append("Early phase bearish acceleration")
            elif (
                regime is CryptoMarketRegime.MEAN_REVERTING_RANGE
                and snap_1h.rsi14 >= Decimal("65")
                and resistance is not None
                and abs(resistance - close) <= Decimal("0.8") * atr14
            ):
                setup = SetupLabel.RANGE_FADE_SHORT
                rationale.append("Mean-reversion rejection at key resistance")

        if setup is SetupLabel.NO_SETUP:
            return None

        # --- Composite Scoring (0-100) ---
        raw_score = (
            trend_score * Decimal("0.25")
            + mom_score * Decimal("0.20")
            + deriv_score * Decimal("0.20")
            + alpha_score * Decimal("0.20")
            + vol_score * Decimal("0.10")
            + struct_score * Decimal("0.05")
        )

        macro_multiplier = macro_context.multiplier_for(direction)
        composite_score = raw_score * macro_multiplier
        if composite_score > HUNDRED:
            composite_score = HUNDRED
        if composite_score < ZERO:
            composite_score = ZERO

        composite_score = composite_score.quantize(Decimal("0.1"))

        # --- Invalidation Stop & Targets Calculation ---
        stop_dist = atr14 * Decimal("1.5")
        if is_long:
            suggested_stop = close - stop_dist
            if support is not None and support < close and (close - support) < (Decimal("2.0") * atr14):
                suggested_stop = min(suggested_stop, support - (Decimal("0.2") * atr14))
            target_1r = close + stop_dist
            target_2r = close + stop_dist * Decimal("2.0")
            target_3r = close + stop_dist * Decimal("3.0")
            targets = tuple(normalize_price(target, inst.price_tick) for target in (target_1r, target_2r, target_3r))
        else:
            suggested_stop = close + stop_dist
            if resistance is not None and resistance > close and (resistance - close) < (Decimal("2.0") * atr14):
                suggested_stop = max(suggested_stop, resistance + (Decimal("0.2") * atr14))
            target_1r = max(close * Decimal("0.70"), close - stop_dist)
            target_2r = max(close * Decimal("0.50"), min(target_1r * Decimal("0.95"), close - stop_dist * Decimal("2.0")))
            target_3r = max(close * Decimal("0.30"), min(target_2r * Decimal("0.90"), close - stop_dist * Decimal("3.0")))
            targets = tuple(normalize_price(target, inst.price_tick) for target in (target_1r, target_2r, target_3r))

        suggested_entry = normalize_price(close, inst.price_tick)
        suggested_stop = normalize_price(suggested_stop, inst.price_tick)
        valid_levels = (
            ZERO < suggested_stop < suggested_entry < targets[0] < targets[1] < targets[2]
            if is_long else ZERO < targets[2] < targets[1] < targets[0] < suggested_entry < suggested_stop
        )
        if not valid_levels:
            return None
        risk = suggested_entry - suggested_stop if is_long else suggested_stop - suggested_entry
        reward = targets[1] - suggested_entry if is_long else suggested_entry - targets[1]
        if risk <= ZERO or reward <= ZERO:
            return None
        actual_rr = reward / risk
        if actual_rr < (Decimal("2.0") if is_long else Decimal("1.5")):
            return None
        rr = actual_rr.quantize(Decimal("0.01"))

        breakdown = CryptoScreenerScoreBreakdown(
            trend_score=trend_score.quantize(Decimal("0.1")),
            momentum_score=mom_score.quantize(Decimal("0.1")),
            derivatives_score=deriv_score.quantize(Decimal("0.1")),
            alpha_score=alpha_score.quantize(Decimal("0.1")),
            volume_score=vol_score.quantize(Decimal("0.1")),
            structure_score=struct_score.quantize(Decimal("0.1")),
            macro_multiplier=macro_multiplier.quantize(Decimal("0.01")),
            final_composite_score=composite_score,
        )

        adv_7d, adv_14d, vol_contraction_ratio = volume_contraction_metrics(closed_1h, 7, 14)
        vp_window = closed_4h[-180:] if len(closed_4h) >= 180 else closed_4h
        vp = volume_profile(vp_window, bins=50, tick_size=inst.price_tick)
        oi_change_7d = derivatives.open_interest_change_7d if derivatives else None

        if is_long:
            pullback_entry = (close - (atr14 * Decimal("0.4"))).quantize(close)
            breakout_trigger = (close + (atr14 * Decimal("0.2"))).quantize(close)
        else:
            pullback_entry = (close + (atr14 * Decimal("0.4"))).quantize(close)
            breakout_trigger = (close - (atr14 * Decimal("0.2"))).quantize(close)

        is_breakout_mode = (
            setup == SetupLabel.BREAKOUT_LONG
            if isinstance(setup, SetupLabel)
            else str(setup) == "BREAKOUT_LONG"
        )
        if is_long:
            va_pass = bool(
                (close >= vp.poc_price * Decimal("0.97"))
                if is_breakout_mode
                else (
                    (close >= vp.val_price * Decimal("0.96"))
                    or (close >= vp.poc_price * Decimal("0.975"))
                )
            )
            va_badge_desc = (
                f"Accepted above POC: ${float(vp.poc_price):.4f}"
                if close >= vp.poc_price
                else f"Value Base: VAL ${float(vp.val_price):.4f}"
            )
        else:
            va_pass = bool(close <= vp.poc_price * Decimal("1.025") or close <= vp.vah_price * Decimal("1.04"))
            va_badge_desc = (
                f"Accepted below POC: ${float(vp.poc_price):.4f}"
                if close <= vp.poc_price
                else f"Value Ceiling: VAH ${float(vp.vah_price):.4f}"
            )

        breakout_checklist = (
            ("Trend Baseline", trend_score >= Decimal("50"), f"Trend Score {trend_score:.0f}/100"),
            ("Momentum Impulse", mom_score >= Decimal("50"), f"Momentum Score {mom_score:.0f}/100"),
            ("Value Acceptance", va_pass, va_badge_desc),
            ("Volume Expansion", vol_score >= Decimal("50"), f"Volume Score {vol_score:.0f}/100"),
            ("Derivatives Flow", deriv_score >= Decimal("40"), f"Derivatives Score {deriv_score:.0f}/100"),
        )

        pass_count = sum(1 for item in breakout_checklist if item[1])
        cvd_metrics = cumulative_volume_delta_metrics(closed_1h, lookback_window=24)
        max_size_usd = min(Decimal("250000"), (adv_7d * close * Decimal("0.010")).quantize(Decimal("1000")))

        win_rate, ev_r = calculate_opportunity_win_rate_and_ev(
            setup_label=setup,
            score=composite_score,
            checklist_passed=pass_count,
            checklist_total=len(breakout_checklist),
            risk_reward_ratio=rr,
            taker_ratio=taker_ratio,
            macro_multiplier=macro_multiplier,
        )
        _, conviction = compute_p_win_and_conviction(
            direction=direction,
            archetype=setup,
            quantitative_score=composite_score,
            checklist_passed=pass_count,
        )
        checklist_verification = ChecklistVerification(
            value_acceptance=va_pass,
            volatility_structure=bool(trend_score >= Decimal("50")),
            momentum_alignment=bool(mom_score >= Decimal("50")),
            volume_microstructure=bool(vol_score >= Decimal("50")),
            derivatives_positioning=bool(deriv_score >= Decimal("40")),
        )
        grade = classify_opportunity_grade(
            ev_r=ev_r,
            conviction=conviction,
            asymmetric_rr=rr,
            checklist_passed=pass_count,
        )

        recent_candles = tuple(
            {
                "time": int(c.closed_at.timestamp()),
                "open": float(c.open),
                "high": float(c.high),
                "low": float(c.low),
                "close": float(c.close),
                "volume": float(c.volume),
            }
            for c in closed_1h[-200:]
        )

        return CryptoOpportunity(
            evaluated_at=self._evaluated_at or datetime.now(UTC),
            instrument=inst,
            direction=direction,
            regime=regime,
            setup_label=setup,
            score=composite_score,
            score_breakdown=breakdown,
            current_price=close,
            atr14=atr14,
            suggested_entry=suggested_entry,
            suggested_stop=suggested_stop,
            suggested_targets=targets,
            risk_reward_ratio=rr,
            estimated_win_rate_pct=win_rate,
            expected_value_r=ev_r,
            conviction=conviction,
            grade=grade.value if hasattr(grade, "value") else str(grade),
            checklist_verification=checklist_verification,
            execution_mode="BREAKOUT_EXPANSION" if is_long else "BREAKDOWN_EXPANSION",
            btc_beta=beta.quantize(Decimal("0.01")),
            residual_return_24h=residual_24h.quantize(Decimal("0.0001")),
            funding_rate=funding_rate,
            oi_change_1h=oi_change,
            taker_ratio=taker_ratio,
            taker_ratio_1h=taker_ratio,
            taker_ratio_4h=derivatives.taker_buy_sell_ratio_4h if derivatives else None,
            taker_ratio_24h=derivatives.taker_buy_sell_ratio_24h if derivatives else None,
            taker_ratio_window_hours=1,
            rationale=tuple(rationale),
            macro_narrative=macro_context.narrative(),
            poc_price=vp.poc_price,
            vah_price=vp.vah_price,
            val_price=vp.val_price,
            adv_7d=adv_7d.quantize(Decimal("1")),
            adv_14d=adv_14d.quantize(Decimal("1")),
            volume_contraction_ratio=vol_contraction_ratio.quantize(Decimal("0.01")),
            oi_change_4h=derivatives.open_interest_change_4h if derivatives else None,
            oi_change_7d=oi_change_7d,
            pullback_entry=pullback_entry,
            breakout_trigger=breakout_trigger,
            checklist=breakout_checklist,
            cvd_24h=cvd_metrics.cvd_24h_change.quantize(Decimal("1")),
            cvd_z_score=cvd_metrics.cvd_z_score,
            orderflow_absorption=cvd_metrics.is_bullish_absorption if direction is Direction.LONG else cvd_metrics.is_bearish_distribution,
            max_recommended_size_usd=max_size_usd,
            candles=recent_candles,
            is_discovery_tier=is_discovery_tier,
        )
