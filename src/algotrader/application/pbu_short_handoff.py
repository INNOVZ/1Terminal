"""Offline PBU handoff evaluation against the existing short screener."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from algotrader.adapters.external.models import MacroSentimentContext
from algotrader.application.bearish_continuation import publication_inputs_current
from algotrader.application.crypto_screener import CryptoOpportunityScreener
from algotrader.application.scan_replay import ReplayMarket, ReplayTape
from algotrader.application.symbol_insights import _closed_history
from algotrader.config import Settings
from algotrader.domain.crypto_screener_models import CryptoOpportunity, SetupLabel
from algotrader.domain.models import (
    Candle,
    DerivativesSnapshot,
    Direction,
    Instrument,
    MarketKind,
    Quote,
    Venue,
)
from algotrader.domain.post_blowoff_unwind_watch import (
    BREAKDOWN_RULE_VERSION,
    DEFAULT_PBU_POLICY,
    PbuBreakdownSourceBar,
    PbuBreakdownTrigger,
    has_verified_pbu_prior_pump,
)
from algotrader.domain.precision import ceil_to_increment
from algotrader.domain.scan_observations import ScanDecisionJournal
from algotrader.domain.screener_policy import publication_rejection_reasons

MAX_SIGNAL_AGE = timedelta(minutes=90)
MAX_REJECTION_ENROLLMENT_DELAY = timedelta(minutes=15)
MAX_CHECKS_PER_FRAME = 4
POLICY = "pbu-short-handoff-shadow-v1"
ROUND_TRIP_FRICTION = Decimal("0.002")
MIN_NET_RR = Decimal("1.50")
MAX_ENTRY_DEVIATION = Decimal("0.02")


def utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("handoff timestamps must be timezone-aware")
    return parsed.astimezone(UTC)


@dataclass(frozen=True)
class PbuHandoffSignal:
    episode_id: str
    symbol: str
    base_asset: str
    enrolled_at: datetime
    expires_at: datetime
    observed_at: datetime
    trigger: Decimal
    stop: Decimal
    target: Decimal
    confirming_bar_at: datetime
    confirming_close: Decimal

    entry_basis: Literal["breakdown", "rejection"] = "breakdown"
    rejection_source_bars: tuple[PbuBreakdownSourceBar, ...] = ()

    @classmethod
    def from_episode(
        cls, episode: Mapping[str, Any], *, entry_basis: Literal["breakdown", "rejection"] = "breakdown",
    ) -> PbuHandoffSignal | None:
        evidence = episode.get("breakdown_trigger")
        if not evidence or evidence.get("rule_version") != BREAKDOWN_RULE_VERSION:
            return None
        plan = PbuBreakdownTrigger.from_dict(evidence)
        enrolled_at, expires_at = utc(episode["enrolled_at"]), utc(episode["expires_at"])
        frozen_at = utc(evidence["frozen_at"])
        trigger, stop, target = plan.price, Decimal(str(episode["stop_price"])), Decimal(str(episode["target_price"]))
        if (
            episode.get("shadow_only") is not True or episode.get("direction") != "short"
            or not enrolled_at <= frozen_at < expires_at
            or not all(value.is_finite() for value in (trigger, stop, target))
            or not 0 < target < trigger < stop
        ):
            return None
        bars = plan.source_bars
        if (
            not 2 <= len(bars) <= 4 or not plan.price_tick.is_finite() or plan.price_tick <= 0
            or not plan.retest_ema20.is_finite() or plan.retest_ema20 <= 0
            or any(
                bar.opened_at.utcoffset() is None or bar.closed_at.utcoffset() is None
                or not timedelta(0) <= timedelta(hours=1) - (bar.closed_at - bar.opened_at) <= timedelta(seconds=1)
                or bar.closed_at > frozen_at
                or not all(value.is_finite() for value in (bar.low, bar.open, bar.close, bar.high))
                or not 0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
                for bar in bars
            )
            or any(b.opened_at - a.opened_at != timedelta(hours=1) for a, b in zip(bars, bars[1:], strict=False))
            or bars[0].close <= bars[0].open or bars[-1].close >= bars[-1].open
            or trigger != ceil_to_increment(min(bar.low for bar in bars), plan.price_tick) - plan.price_tick
        ):
            return None
        if entry_basis == "rejection":
            retest, rejection = bars[0], bars[-1]
            if (
                episode.get("conviction_tier") != "tier_a"
                or not has_verified_pbu_prior_pump(episode.get("pre_peak_pump_pct"))
                or not timedelta(0) <= enrolled_at - rejection.closed_at <= MAX_REJECTION_ENROLLMENT_DELAY
                or retest.high < plan.retest_ema20 * DEFAULT_PBU_POLICY.retest_ema20_tolerance
                or rejection.close >= bars[-2].close
                or not target < rejection.close < stop
            ):
                return None
            closed_at, observed_at, close = rejection.closed_at, frozen_at, rejection.close
        else:
            observation = episode.get("breakdown_observation")
            if not observation:
                return None
            closed_at, observed_at = utc(observation["bar_closed_at"]), utc(observation["observed_at"])
            close = Decimal(observation["close_price"])
            if not (
                frozen_at < closed_at <= observed_at < expires_at
                and close.is_finite() and target < close <= trigger
            ):
                return None
        return cls(
            episode["episode_id"], episode["symbol"], episode["base_asset"],
            enrolled_at, expires_at, observed_at, trigger, stop, target, closed_at, close,
            entry_basis, bars if entry_basis == "rejection" else (),
        )


@dataclass(frozen=True)
class HandoffInputs:
    instrument: Instrument
    quote: Quote
    derivatives: DerivativesSnapshot
    candles: tuple[Sequence[Candle], Sequence[Candle], Sequence[Candle]]
    btc_candles: Sequence[Candle]
    macro: MacroSentimentContext
    is_discovery_tier: bool
    coi_score: float | None = None


@dataclass(frozen=True)
class RadarFrame:
    """Point-in-time publication context, including the production watchlist vetoes."""

    active_directions: Mapping[str, Direction]
    blocked_short_symbols: frozenset[str]
    available_short_slots: int


def _decision_history(
    bars: Sequence[Candle], now: datetime, hours: int, minimum: int,
) -> list[Candle]:
    if any(bar.opened_at.utcoffset() is None or bar.closed_at.utcoffset() is None for bar in bars):
        return []
    closed = _closed_history(bars, now, hours)
    origin = datetime(1970, 1, 5 if hours == 168 else 1, tzinfo=UTC)
    width = timedelta(hours=hours)
    boundary = origin + (now - origin) // width * width
    if len(closed) < minimum or not timedelta(0) <= boundary - closed[-1].closed_at <= timedelta(seconds=1):
        return []
    if any(not timedelta(0) <= width - (bar.closed_at - bar.opened_at) <= timedelta(seconds=1)
           for bar in closed):
        return []
    return closed


def _short_payoff(
    setup: CryptoOpportunity,
    quote: Quote,
    *,
    min_net_rr: Decimal = MIN_NET_RR,
) -> tuple[Decimal | None, str | None]:
    entry, stop, targets = setup.suggested_entry, setup.suggested_stop, setup.suggested_targets
    target_index = setup.risk_reward_target_index - 1
    if not 0 <= target_index < len(targets) or entry <= 0 or not targets[0] < quote.bid <= quote.ask < stop:
        return None, "remaining_bracket_invalid"
    bid = quote.bid
    if abs(bid - entry) / entry > MAX_ENTRY_DEVIATION:
        return None, "entry_outside_reference_zone"
    friction = bid * ROUND_TRIP_FRICTION
    net_rr = (bid - targets[target_index] - friction) / (stop - bid + friction)
    return net_rr, None if net_rr >= min_net_rr else "remaining_net_rr_below_floor"


async def evaluate_pbu_short_handoff(
    signal: PbuHandoffSignal,
    *,
    decision_at: datetime,
    inputs: HandoffInputs | None,
    settings: Settings,
    feature_contract: str,
    radar: RadarFrame | None = None,
    min_net_rr: Decimal = MIN_NET_RR,
) -> dict[str, Any]:
    """Recheck one frozen signal. Return an audit result, with no publication or store writes."""
    if decision_at.utcoffset() is None:
        raise ValueError("handoff decision time must be timezone-aware")
    now = decision_at.astimezone(UTC)

    def result(status: str, *reasons: str, **details: Any) -> dict[str, Any]:
        return {
            "status": status, "reasons": list(reasons), "episode_id": signal.episode_id,
            "symbol": signal.symbol, "decision_at": now.isoformat(), "entry_basis": signal.entry_basis, **details,
        }

    if now < signal.observed_at:
        return result("unavailable", f"{signal.entry_basis}_not_known_at_decision")
    if now >= signal.expires_at or now - signal.observed_at > MAX_SIGNAL_AGE:
        return result("expired", "handoff_window_ended")
    if radar is not None:
        prior = radar.active_directions.get(signal.base_asset)
        if prior is Direction.SHORT:
            return result("already_on_radar", "active_short_for_base")
        if prior is not None or signal.symbol in radar.blocked_short_symbols:
            return result("withheld", "radar_base_or_watchlist_conflict")
        if radar.available_short_slots < 1:
            return result("withheld", "radar_capacity")
    if inputs is None:
        return result("unavailable", "matched_market_inputs_missing")

    inst, quote, derivatives = inputs.instrument, inputs.quote, inputs.derivatives
    if (
        not inst.trading or inst.market_kind is not MarketKind.FUTURES or inst.id.venue is not Venue.BINANCE_USDM
        or (inst.id.symbol, inst.base_asset) != (signal.symbol, signal.base_asset)
        or inst.base_asset in settings.excluded_base_assets or inst.base_asset in {"BTC", "ETH"}
        or inst.quote_asset not in {"USDT", "USDC"} or not inst.price_tick.is_finite() or inst.price_tick <= 0
    ):
        return result("withheld", "ineligible_instrument")
    stamps = (quote.received_at, quote.exchange_observed_at, quote.book_observed_at, quote.ticker_observed_at)
    if (
        quote.instrument_id != inst.id or not quote.is_valid_book
        or any(stamp is None or stamp.utcoffset() is None or stamp > now for stamp in stamps)
        or (quote.received_at is not None and quote.received_at < signal.observed_at)
        or not quote.is_fresh_at(now, max_age_seconds=60, max_future_seconds=0)
    ):
        return result("unavailable", "quote_components_unavailable")
    if quote.quote_volume_24h < Decimal("20000000") or quote.spread_bps > 50:
        return result("withheld", "insufficient_liquidity")
    if quote.ask >= signal.stop or quote.bid <= signal.target:
        return result("invalidated", "pbu_bracket_no_longer_intact")
    if signal.entry_basis == "breakdown" and quote.bid > signal.trigger:
        return result("withheld", "price_reclaimed_breakdown_trigger")
    if signal.entry_basis == "rejection" and quote.bid > signal.confirming_close:
        return result("withheld", "price_reclaimed_rejection_close")

    numbers = (
        derivatives.funding_rate, derivatives.basis_rate, derivatives.open_interest,
        derivatives.open_interest_change_1h, derivatives.open_interest_change_4h,
        derivatives.open_interest_change_24h, derivatives.open_interest_change_7d,
        derivatives.taker_buy_sell_ratio, derivatives.taker_buy_sell_ratio_4h,
        derivatives.taker_buy_sell_ratio_24h, derivatives.bid_depth_notional, derivatives.ask_depth_notional,
    )
    components = derivatives.component_observed_at
    if (
        not components or not derivatives.is_fresh_at(now) or derivatives.observed_at > now
        or any(stamp is None or stamp.utcoffset() is None or stamp > now for stamp in components.values())
        or any(value is None or not value.is_finite() for value in numbers)
    ):
        return result("unavailable", "derivatives_components_unavailable")
    if (
        min(derivatives.bid_depth_notional, derivatives.ask_depth_notional) < Decimal("750")
        or derivatives.bid_depth_notional + derivatives.ask_depth_notional < Decimal("2500")
    ):
        return result("withheld", "thin_depth")
    macro_at = inputs.macro.observed_at
    if macro_at.utcoffset() is None or not timedelta(0) <= now - macro_at <= timedelta(hours=1):
        return result("unavailable", "macro_context_unavailable")

    histories = tuple(
        _decision_history(bars, now, interval, minimum)
        for bars, interval, minimum in zip(inputs.candles, (1, 4, 168), (210, 40, 4), strict=True)
    )
    hourly, four_hour, weekly = histories
    btc = _decision_history(inputs.btc_candles, now, 1, 200)
    if not hourly or not four_hour or not weekly or not btc:
        return result("unavailable", "closed_history_unavailable")
    confirmation = next((bar for bar in hourly if bar.closed_at == signal.confirming_bar_at), None)
    if confirmation is None or confirmation.close != signal.confirming_close:
        return result("unavailable", "confirming_close_unverified")
    if signal.entry_basis == "rejection":
        sources = {bar.closed_at: bar for bar in hourly}
        if any(
            not (bar := sources.get(source.closed_at))
            or (bar.opened_at, bar.open, bar.high, bar.low, bar.close)
            != (source.opened_at, source.open, source.high, source.low, source.close)
            for source in signal.rejection_source_bars
        ) or not signal.rejection_source_bars:
            return result("unavailable", "rejection_source_bars_unverified")
    for bar in hourly:
        if bar.closed_at > signal.enrolled_at and (bar.high >= signal.stop or bar.low <= signal.target):
            if bar.opened_at < signal.enrolled_at:
                return result("unavailable", "enrollment_barrier_order_unknown")
            return result("invalidated", "pbu_barrier_touched_before_handoff")

    journal = ScanDecisionJournal()
    screener = CryptoOpportunityScreener(
        settings, evaluated_at=now, feature_contract=feature_contract, journal=journal,
    )
    candidates = await screener.evaluate_symbol_inspection(
        instrument=inst, quote=quote, market=ReplayMarket(ReplayTape(())),
        candles=(hourly, four_hour, weekly), btc_candles=btc, macro_context=inputs.macro,
        derivatives=derivatives, decision_at=now, short_only=True,
        is_discovery_tier=inputs.is_discovery_tier, coi_score=inputs.coi_score,
    )
    # Keep the reasons from the actual production evaluator available to the replay.
    events = [
        {"stage": item["stage"], "reason": item["reason"], "failed_gates": item.get("failed_gates", [])}
        for item in journal.snapshot()
    ]
    if not candidates:
        return result("withheld", "short_engine_no_setup", evaluations=events)
    setup = candidates[0]
    details: dict[str, Any] = {"setup": setup.setup_label.value, "evaluations": events}
    if setup.direction is not Direction.SHORT or setup.publication_lane != "ON_RADAR":
        return result("withheld", "non_radar_short_setup", **details)
    if len(setup.checklist) != 5 or not all(item[1] is True for item in setup.checklist):
        return result("withheld", "five_current_checks_required", **details)
    if setup.setup_label is SetupLabel.BREAKDOWN_RETEST_SHORT and (
        not settings.bearish_continuation_enabled or not publication_inputs_current(setup.continuation_evidence, now)
    ):
        return result("withheld", "continuation_policy_or_inputs_unverified", **details)
    rejection = publication_rejection_reasons(setup, coi_score=inputs.coi_score, quote=quote, reference_at=now)
    if rejection:
        return result("withheld", *rejection, **details)
    net_rr, reason = _short_payoff(setup, quote, min_net_rr=min_net_rr)
    if net_rr is not None:
        details["remaining_net_rr"] = str(net_rr)
    if reason:
        return result("withheld", reason, **details)
    details.update(
        reference_bid=str(quote.bid), stop=str(setup.suggested_stop),
        targets=[str(target) for target in setup.suggested_targets],
        **{f"minutes_since_{signal.entry_basis}": (now - signal.observed_at).total_seconds() / 60},
    )
    return result(
        "qualified_radar_context_unknown" if radar is None else "would_publish",
        **details,
    )
