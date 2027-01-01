"""Shared publication rules for the public API, CLI and scheduled screener."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from algotrader.domain.bearish_continuation import POLICY_VERSION as CONTINUATION_POLICY_VERSION
from algotrader.domain.coil_graduation import (
    MIN_G2_TRIGGER_TO_T1_ROOM_PCT,
    MIN_GRADUATION_NET_RR_T2,
    RECOVERY_GRADUATION_FAMILIES,
    has_verified_coil_graduation,
)
from algotrader.domain.crypto_screener_models import CryptoOpportunity, SetupLabel
from algotrader.domain.early_recovery import (
    EARLY_RECOVERY_SCREENING_POLICY_VERSION,
)
from algotrader.domain.early_recovery import (
    POLICY_VERSION as EARLY_RECOVERY_POLICY_VERSION,
)
from algotrader.domain.execution_brackets import valid_execution_prices
from algotrader.domain.models import Direction, Quote
from algotrader.domain.scoring import OpportunityGrade

SCREENING_POLICY_VERSION = "atlas-v3.8-publication-safety-1"
ALFA_V33_SCREENING_POLICY_VERSION = "alfa-v3.8.1-core-kinetic-1"
ALFA_V38_LOCAL_BASE_POLICY_VERSION = "alfa-v3.8-kinetic-local-base-1"
COI_OVEREXTENDED_THRESHOLD = 75.0
COI_OVERSOLD_THRESHOLD = 25.0
COI_TIGHTENED_CONVICTION_FLOOR = Decimal("70.0")
COI_STANDARD_CONVICTION_FLOOR = Decimal("65.0")


def screening_policy_version_for(settings: Any = None) -> str:
    """Return exact baseline policy identity when upgrade flags are off."""
    local_base_suffix = (
        "-local-base"
        if settings is not None and getattr(settings, "kinetic_local_base_enabled", False) is True
        else ""
    )
    futures_hold_suffix = (
        "-futures-hold"
        if settings is not None and getattr(settings, "coil_trigger_15m_futures_hold_enabled", False) is True
        else ""
    )
    shelf_stop_suffix = (
        "-shelf-stop"
        if settings is not None and getattr(settings, "coil_trigger_15m_shelf_stop_enabled", False) is True
        else ""
    )
    recovery_grad_suffix = (
        "-recovery-grad"
        if settings is not None and getattr(settings, "coil_trigger_15m_recovery_graduation_enabled", False) is True
        else ""
    )
    if settings is not None and getattr(settings, "family_activation_enabled", False) is True:
        return "alfa-v3.10-family-activation-3" + local_base_suffix + ("-monitor2" if getattr(settings,"emerging_monitoring_enabled",False) else "") + ("-spot-coil" if getattr(settings,"coil_trigger_15m_enabled",False) else "") + futures_hold_suffix + shelf_stop_suffix + recovery_grad_suffix
    if settings is not None and getattr(settings, "emerging_monitoring_enabled", False) is True:
        return "alfa-v3.9-bounded-emerging-requalification-2" + local_base_suffix + ("-spot-coil" if getattr(settings,"coil_trigger_15m_enabled",False) else "") + futures_hold_suffix + shelf_stop_suffix + recovery_grad_suffix
    if settings is not None and getattr(settings, "coil_trigger_15m_futures_hold_enabled", False) is True:
        return "alfa-v3.8.1-futures-hold-coil-1" + local_base_suffix + shelf_stop_suffix + recovery_grad_suffix
    if settings is not None and getattr(settings, "coil_trigger_15m_enabled", False) is True:
        return "alfa-v3.8.1-spot-confirmed-coil-1" + local_base_suffix
    if settings is not None and getattr(settings, "kinetic_ignition_v33_enabled", False) is True:
        if getattr(settings, "kinetic_local_base_enabled", False) is True:
            return ALFA_V38_LOCAL_BASE_POLICY_VERSION
        return ALFA_V33_SCREENING_POLICY_VERSION
    if settings is not None and getattr(settings, "early_recovery_enabled", False) is True:
        return EARLY_RECOVERY_SCREENING_POLICY_VERSION
    return SCREENING_POLICY_VERSION


def publication_rejection_reasons(
    opportunity: CryptoOpportunity,
    *,
    coi_score: float | None = None,
    top_gainer_symbols: set[str] | frozenset[str] | None = None,
    quote: Quote | None = None,
    reference_at: datetime | None = None,
) -> tuple[str, ...]:
    """Evaluate the existing tiered quality policy without changing its thresholds."""
    reasons: list[str] = []
    if quote is not None and opportunity.kinetic_reason and opportunity.publication_lane == "ON_RADAR":
        if reference_at is None or not quote.is_valid_book or not quote.is_fresh_at(
            reference_at, max_age_seconds=60, max_future_seconds=5
        ):
            return ("kinetic_publication_quote_unavailable",)
        entry, stop = opportunity.suggested_entry, opportunity.suggested_stop
        price = quote.mid
        sign = Decimal("1") if opportunity.direction is Direction.LONG else Decimal("-1")
        risk = sign * (price - stop)
        targets = opportunity.suggested_targets
        if entry <= 0 or abs(price - entry) / entry > Decimal("0.02"):
            reasons.append("kinetic_live_entry_extension")
        friction = price * Decimal("0.002")
        if (risk <= 0 or not targets or sign * (targets[0] - price) <= 0
                or len(targets) < 2 or (sign * (targets[1] - price) - friction) / (risk + friction) < Decimal("1.35")):
            reasons.append("kinetic_live_payoff_unavailable")
    if not valid_execution_prices(
        opportunity.direction, opportunity.suggested_entry,
        opportunity.suggested_stop, opportunity.suggested_targets,
    ):
        return ("invalid_execution_prices",)
    if opportunity.setup_label is SetupLabel.BREAKDOWN_RETEST_SHORT:
        evidence = opportunity.continuation_evidence or {}
        if (evidence.get("policy_version") != CONTINUATION_POLICY_VERSION
                or evidence.get("derivatives_confirmed") is not True
                or len(opportunity.checklist) != 5
                or not all(item[1] is True for item in opportunity.checklist)):
            reasons.append("continuation_requires_five_current_gates")
    if opportunity.setup_label is SetupLabel.RECOVERY_RECLAIM_LONG:
        rec_ev = opportunity.recovery_evidence
        if rec_ev is not None:
            if (
                rec_ev.get("policy_version") != EARLY_RECOVERY_POLICY_VERSION
                or rec_ev.get("derivatives_confirmed") is not True
                or len(opportunity.checklist) != 5
                or not all(item[1] is True for item in opportunity.checklist)
            ):
                return ("recovery_requires_five_current_gates",)
        elif len(opportunity.checklist) != 5 or not all(item[1] is True for item in opportunity.checklist):
            return ("recovery_confirmation_unavailable",)
    score_floor = Decimal("71.0") if opportunity.is_discovery_tier else Decimal("68.0")
    conviction_floor = Decimal("69.0") if opportunity.is_discovery_tier else COI_STANDARD_CONVICTION_FLOOR
    effective_score = opportunity.conviction if opportunity.conviction is not None else opportunity.score
    grade = getattr(opportunity.grade, "value", opportunity.grade)
    if grade == OpportunityGrade.BELOW_THRESHOLD.value:
        reasons.append("grade_below_threshold")
    # Score and conviction have independently specified floors; version this
    # policy rather than silently claiming exact historical v3.1 semantics.
    if opportunity.score < score_floor:
        reasons.append("score_floor")
    if opportunity.conviction is not None and opportunity.conviction < conviction_floor:
        reasons.append("conviction_floor")
    if opportunity.checklist_verification is not None and opportunity.checklist_verification.passed_count < 3:
        reasons.append("checklist_consensus")
    if opportunity.direction is Direction.LONG:
        if top_gainer_symbols and opportunity.instrument.id.symbol in top_gainer_symbols:
            reasons.append("already_in_top10_gainers_exhaustion_guard")
        if getattr(opportunity, "execution_mode", None) == "WAIT_FOR_RETEST_ONLY":
            reasons.append("wait_for_retest_only_non_actionable")
        if (
            not has_verified_coil_graduation(opportunity)
            and opportunity.breakout_trigger is not None
            and opportunity.breakout_trigger.is_finite()
            and opportunity.breakout_trigger > Decimal("0")
            and opportunity.suggested_targets
        ):
            t1_px = opportunity.suggested_targets[0]
            if (
                t1_px - opportunity.breakout_trigger
            ) / opportunity.breakout_trigger < MIN_G2_TRIGGER_TO_T1_ROOM_PCT:
                reasons.append("insufficient_trigger_to_t1_room")
        rec_ev = opportunity.recovery_evidence or {}
        is_early_recovery_v1 = (
            opportunity.setup_label is SetupLabel.RECOVERY_RECLAIM_LONG
            and rec_ev.get("policy_version") == EARLY_RECOVERY_POLICY_VERSION
            and rec_ev.get("derivatives_confirmed") is True
            and rec_ev.get("family_policy_mode", "family_v1") == "family_v1"
        )
        oi_7d = getattr(opportunity, "oi_change_7d", None)
        oi_1h = getattr(opportunity, "oi_change_1h", None)
        funding = getattr(opportunity, "funding_rate", None)
        taker_4h = getattr(opportunity, "taker_ratio_4h", None)
        if taker_4h is None:
            taker_4h = getattr(opportunity, "taker_buy_ratio_4h", None)
        taker_1h = getattr(opportunity, "taker_ratio_1h", None)
        is_aggressive_spot_led_emergence = (
            oi_1h is not None
            and Decimal(str(oi_1h)) >= Decimal("-0.010")
            and (funding is None or Decimal(str(funding)) < Decimal("0.00015"))
            and (
                (
                    opportunity.setup_label is SetupLabel.MOMENTUM_EMERGING_LONG
                    and taker_4h is not None
                    and (
                        Decimal(str(taker_4h)) >= Decimal("1.20")
                        or (
                            Decimal(str(taker_4h)) >= Decimal("1.09")
                            and taker_1h is not None
                            and Decimal(str(taker_1h)) >= Decimal("1.28")
                        )
                    )
                )
                or (
                    opportunity.setup_label
                    in (SetupLabel.COIL_SPRING_LONG, SetupLabel.RANGE_BOTTOM_ACCUMULATION_LONG)
                    and taker_4h is not None
                    and Decimal(str(taker_4h)) >= Decimal("1.18")
                    and (taker_1h is None or Decimal(str(taker_1h)) >= Decimal("1.12"))
                )
            )
        )
        if oi_7d is not None and Decimal(str(oi_7d)) < Decimal("-0.010"):
            if not is_early_recovery_v1 and not is_aggressive_spot_led_emergence:
                if (oi_1h is None or Decimal(str(oi_1h)) <= Decimal("0")) or (
                    funding is not None and Decimal(str(funding)) >= Decimal("0.00015")
                ):
                    reasons.append("bleeding_7d_oi_without_fresh_inflow")
            elif funding is not None and Decimal(str(funding)) >= Decimal("0.00015"):
                reasons.append("bleeding_7d_oi_without_fresh_inflow")
        if taker_4h is not None:
            oi_4h = getattr(opportunity, "oi_change_4h", None)
            is_high_conviction_short_squeeze = (
                opportunity.setup_label is SetupLabel.SHORT_SQUEEZE_ABSORPTION_LONG
                and oi_7d is not None
                and Decimal(str(oi_7d)) >= Decimal("0.10")
                and (
                    (oi_4h is not None and Decimal(str(oi_4h)) >= Decimal("0.030"))
                    or (oi_1h is not None and Decimal(str(oi_1h)) >= Decimal("0.005"))
                )
                and funding is not None
                and Decimal(str(funding)) <= Decimal("-0.00005")
                and opportunity.poc_price is not None
                and opportunity.current_price >= opportunity.poc_price
            )
            is_verified_squeeze_absorption = (
                opportunity.setup_label is SetupLabel.SHORT_SQUEEZE_ABSORPTION_LONG
                and oi_7d is not None
                and Decimal(str(oi_7d)) >= Decimal("0.10")
                and oi_1h is not None
                and Decimal(str(oi_1h)) > Decimal("0")
                and funding is not None
                and Decimal(str(funding)) <= Decimal("-0.00005")
                and opportunity.poc_price is not None
                and opportunity.current_price >= opportunity.poc_price
            )
            min_taker = (
                Decimal("0.80")
                if is_high_conviction_short_squeeze
                else Decimal("1.00")
                if is_verified_squeeze_absorption
                else Decimal("1.02")
                if (
                    opportunity.setup_label is SetupLabel.MOMENTUM_EMERGING_LONG
                    or is_early_recovery_v1
                )
                else Decimal("1.05")
            )
            if Decimal(str(taker_4h)) < min_taker:
                reasons.append("insufficient_taker_buyer_absorption")
        if (
            opportunity.is_discovery_tier
            and opportunity.checklist_verification is not None
            and opportunity.checklist_verification.passed_count < 5
        ):
            high_oi_override = (
                oi_7d is not None
                and Decimal(str(oi_7d)) >= Decimal("0.20")
                and (oi_1h is None or Decimal(str(oi_1h)) >= Decimal("-0.005"))
            )
            emerging_override = (
                opportunity.setup_label is SetupLabel.MOMENTUM_EMERGING_LONG
                and opportunity.checklist_verification.passed_count >= 4
                and opportunity.checklist_verification.derivatives_positioning is True
            )
            staged_coil_override = (
                opportunity.publication_lane == "WATCHLIST_COIL"
                and opportunity.setup_label in RECOVERY_GRADUATION_FAMILIES
                and opportunity.checklist_verification.passed_count >= 4
                and opportunity.checklist_verification.derivatives_positioning is True
            )
            if not high_oi_override and not emerging_override and not staged_coil_override:
                reasons.append("checklist_consensus_below_5_of_5")
    if opportunity.direction is Direction.SHORT:
        if opportunity.setup_label is SetupLabel.VCP_DISTRIBUTION_SHORT:
            reasons.append("vcp_distribution_short_withheld")
        if opportunity.risk_reward_ratio < Decimal("1.50"):
            reasons.append("reward_risk_floor")
    elif has_verified_coil_graduation(opportunity):
        grad_ev = opportunity.coil_graduation_evidence
        if grad_ev is None or grad_ev.net_rr_t2 < MIN_GRADUATION_NET_RR_T2:
            reasons.append("reward_risk_floor")
    elif opportunity.risk_reward_ratio < Decimal("2.00"):
        reasons.append("reward_risk_floor")
    if opportunity.expected_value_r < Decimal("0.20"):
        reasons.append("model_ev_floor")

    tightened = coi_score is not None and (
        (coi_score >= COI_OVEREXTENDED_THRESHOLD and opportunity.direction is Direction.LONG)
        or (coi_score <= COI_OVERSOLD_THRESHOLD and opportunity.direction is Direction.SHORT)
    )
    regime_floor = COI_TIGHTENED_CONVICTION_FLOOR if tightened else conviction_floor
    if tightened and opportunity.is_discovery_tier:
        regime_floor += Decimal("4.0")
    if effective_score < regime_floor:
        reasons.append("regime_conviction_floor")
    return tuple(reasons)
