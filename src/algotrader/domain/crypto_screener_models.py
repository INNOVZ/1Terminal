from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

from algotrader.domain.models import Direction, Instrument
from algotrader.domain.plan_diagnostics import BracketContext, describe_plan


class CryptoMarketRegime(StrEnum):
    """Microstructure & trend regime classification."""

    STRONG_TREND_UP = "strong_trend_up"
    STRONG_TREND_DOWN = "strong_trend_down"
    EMERGING_TREND_UP = "emerging_trend_up"
    EMERGING_TREND_DOWN = "emerging_trend_down"
    MEAN_REVERTING_RANGE = "mean_reverting_range"
    VOLATILITY_SQUEEZE = "volatility_squeeze"
    CHOPPY_NOISE = "choppy_noise"


class ScreenerMode(StrEnum):
    """Screening objective: pre-breakout early accumulation coil, distribution breakdown, or active expansion."""

    ACCUMULATION = "accumulation"
    DISTRIBUTION = "distribution"
    BREAKOUT = "breakout"
    ALL = "all"


class SetupLabel(StrEnum):
    """High-conviction institutional crypto setup labels."""

    # Pre-Breakout & Accumulation Setups (BEFORE the pump)
    SHORT_SQUEEZE_ABSORPTION_LONG = "SHORT_SQUEEZE_ABSORPTION_LONG"
    FUNDING_SQUEEZE_SPRING_LONG = "FUNDING_SQUEEZE_SPRING_LONG"
    WYCKOFF_SQUEEZE_SPRING = "FUNDING_SQUEEZE_SPRING_LONG"
    COIL_SPRING_LONG = "COIL_SPRING_LONG"
    OI_ACCUMULATION_LONG = "OI_ACCUMULATION_LONG"
    STEALTH_OI_ACCUMULATION = "STEALTH_OI_ACCUMULATION"
    VCP_COMPRESSION_LONG = "VCP_COMPRESSION_LONG"
    RANGE_BOTTOM_ACCUMULATION_LONG = "RANGE_BOTTOM_ACCUMULATION_LONG"
    RECOVERY_RECLAIM_LONG = "RECOVERY_RECLAIM_LONG"

    # Pre-Breakdown & Distribution Setups (BEFORE the dump)
    COIL_BREAKDOWN_SHORT = "COIL_BREAKDOWN_SHORT"
    BREAKDOWN_RETEST_SHORT = "BREAKDOWN_RETEST_SHORT"
    DISTRIBUTION_SHORT = "DISTRIBUTION_SHORT"
    VCP_DISTRIBUTION_SHORT = "VCP_DISTRIBUTION_SHORT"
    UTAD_DIVERGENCE_SHORT = "UTAD_DIVERGENCE_SHORT"
    EXHAUSTION_REVERSAL_SHORT = "EXHAUSTION_REVERSAL_SHORT"

    # Active Expansion / Trend Setups (AFTER ignition)
    BREAKOUT_LONG = "BREAKOUT_LONG"
    BREAKOUT_SHORT = "BREAKOUT_SHORT"
    CONTINUATION_LONG = "CONTINUATION_LONG"
    CONTINUATION_SHORT = "CONTINUATION_SHORT"
    SQUEEZE_LONG = "SQUEEZE_LONG"
    SQUEEZE_SHORT = "SQUEEZE_SHORT"
    MOMENTUM_EMERGING_LONG = "MOMENTUM_EMERGING_LONG"
    MOMENTUM_EMERGING_SHORT = "MOMENTUM_EMERGING_SHORT"
    RANGE_FADE_LONG = "RANGE_FADE_LONG"
    RANGE_FADE_SHORT = "RANGE_FADE_SHORT"
    NO_SETUP = "NO_SETUP"


@dataclass(frozen=True, slots=True)
class ChecklistVerification:
    """Deterministic 5-point Institutional Checklist badges (Section 8 of AGENT.md)."""

    value_acceptance: bool
    volatility_structure: bool
    momentum_alignment: bool
    volume_microstructure: bool
    derivatives_positioning: bool

    @property
    def passed_count(self) -> int:
        return sum(
            [
                self.value_acceptance,
                self.volatility_structure,
                self.momentum_alignment,
                self.volume_microstructure,
                self.derivatives_positioning,
            ]
        )

    def failed_factors(self) -> tuple[str, ...]:
        mapping = (
            ("value_acceptance", self.value_acceptance),
            ("volatility_structure", self.volatility_structure),
            ("momentum_alignment", self.momentum_alignment),
            ("volume_microstructure", self.volume_microstructure),
            ("derivatives_positioning", self.derivatives_positioning),
        )
        return tuple(name for name, ok in mapping if not ok)

    def as_dict(self) -> dict[str, Any]:
        return {
            "value_acceptance": self.value_acceptance,
            "volatility_structure": self.volatility_structure,
            "momentum_alignment": self.momentum_alignment,
            "volume_microstructure": self.volume_microstructure,
            "derivatives_positioning": self.derivatives_positioning,
            "passed_count": self.passed_count,
            "failed_factors": list(self.failed_factors()),
        }


@dataclass(frozen=True, slots=True)
class CryptoScreenerScoreBreakdown:
    """Component factor scores (each 0 to 100) and macro multiplier."""

    trend_score: Decimal
    momentum_score: Decimal
    derivatives_score: Decimal
    alpha_score: Decimal
    volume_score: Decimal
    structure_score: Decimal
    macro_multiplier: Decimal
    final_composite_score: Decimal


@dataclass(frozen=True, slots=True)
class CoilGraduationEvidence:
    """Typed, verified proof of bounded 15m coil graduation (controls explicit net-R:R policy)."""

    verified: bool
    mode: Literal["futures_hold", "spot_cross"]
    require_hold: bool
    frozen_trigger: Decimal
    entry_price: Decimal
    breakout_stop: Decimal
    stop_anchor: Literal["15m_breakout_shelf", "frozen_breakout_stop"]
    shelf_low: Decimal
    target_1: Decimal
    target_2: Decimal
    net_rr_t2: Decimal
    gross_rr_t2: Decimal
    spot_aligned: bool
    confirmed_at: datetime
    staging_episode_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "mode": self.mode,
            "require_hold": self.require_hold,
            "frozen_trigger": str(self.frozen_trigger),
            "entry_price": str(self.entry_price),
            "breakout_stop": str(self.breakout_stop),
            "stop_anchor": self.stop_anchor,
            "shelf_low": str(self.shelf_low),
            "target_1": str(self.target_1),
            "target_2": str(self.target_2),
            "net_rr_t2": str(self.net_rr_t2),
            "gross_rr_t2": str(self.gross_rr_t2),
            "spot_aligned": self.spot_aligned,
            "confirmed_at": self.confirmed_at.isoformat(),
            "staging_episode_id": self.staging_episode_id,
        }


@dataclass(frozen=True, slots=True)
class CryptoOpportunity:
    """A ranked, actionable trade opportunity discovered by the multi-factor crypto screener."""

    instrument: Instrument
    direction: Direction
    regime: CryptoMarketRegime
    setup_label: SetupLabel
    score: Decimal
    score_breakdown: CryptoScreenerScoreBreakdown
    current_price: Decimal
    atr14: Decimal
    suggested_entry: Decimal
    suggested_stop: Decimal
    suggested_targets: tuple[Decimal, ...]
    risk_reward_ratio: Decimal
    btc_beta: Decimal
    residual_return_24h: Decimal
    funding_rate: Decimal | None
    oi_change_1h: Decimal | None
    taker_ratio: Decimal | None
    rationale: tuple[str, ...]
    macro_narrative: str
    poc_price: Decimal | None = None
    vah_price: Decimal | None = None
    val_price: Decimal | None = None
    adv_7d: Decimal | None = None
    adv_14d: Decimal | None = None
    volume_contraction_ratio: Decimal | None = None
    oi_change_4h: Decimal | None = None
    oi_change_7d: Decimal | None = None
    pullback_entry: Decimal | None = None
    breakout_trigger: Decimal | None = None
    checklist: tuple[tuple[str, bool, str], ...] = field(default_factory=tuple)
    checklist_verification: ChecklistVerification | None = None
    evaluated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    estimated_win_rate_pct: Decimal = Decimal("65.0")
    expected_value_r: Decimal = Decimal("2.10")
    conviction: Decimal | None = None
    grade: str = "Grade B"
    cvd_24h: Decimal | None = None
    cvd_z_score: Decimal | None = None
    orderflow_absorption: bool = False
    max_recommended_size_usd: Decimal | None = None
    execution_mode: str = "RETEST_ACCUMULATION"
    resistance_absorption_score: Decimal | None = None
    breakout_readiness_status: str = "RETEST_ONLY_WAIT_FOR_DIP"
    candles: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    is_discovery_tier: bool = False
    taker_ratio_1h: Decimal | None = None
    taker_ratio_4h: Decimal | None = None
    taker_ratio_24h: Decimal | None = None
    taker_ratio_window_hours: int | None = None
    risk_reward_target_index: int = 2
    retest_stop: Decimal | None = None
    breakout_stop: Decimal | None = None
    continuation_evidence: dict[str, Any] | None = None
    recovery_evidence: dict[str, Any] | None = None
    research_policy_version: str | None = None
    bracket_context: BracketContext | None = None
    publication_lane: str = "ON_RADAR"
    kinetic_reason: str | None = None
    transition_snapshot: dict[str, Any] | None = None
    activation_evidence: dict[str, Any] | None = None
    trigger_distance_pct: Decimal | None = None
    next_overhead_resistance: Decimal | None = None
    room_to_next_resistance_pct: Decimal | None = None
    room_limited: bool | None = None
    overhead_vpvr_status: str | None = None
    resistance_state: str | None = None
    coil_graduation_evidence: CoilGraduationEvidence | None = None
    t10_admission_receipt: dict[str, Any] | None = None
    leadership_flow: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, object]:
        tick = self.instrument.price_tick
        import math
        try:
            decimals = max(2, -int(math.floor(math.log10(float(tick))))) if tick > Decimal("0") else 4
        except Exception:
            decimals = 4

        def _fmt(val: Decimal | None) -> str:
            if val is None:
                return "N/A"
            return f"{float(val):.{decimals}f}"

        result: dict[str, object] = {
            "symbol": self.instrument.id.symbol,
            "validation_status": "uncalibrated_research",
            "order_execution_enabled": False,
            "score_semantics": "Heuristic ranking; win-rate and EV fields are uncalibrated model assumptions.",
            "base_asset": self.instrument.base_asset,
            "quote_asset": self.instrument.quote_asset,
            "direction": self.direction.value,
            "regime": self.regime.value,
            "setup_label": self.setup_label.value,
            "execution_mode": self.execution_mode,
            "resistance_absorption_score": str(self.resistance_absorption_score) if self.resistance_absorption_score is not None else "N/A",
            "breakout_readiness_status": self.breakout_readiness_status,
            "score": str(self.score),
            "tick_size": str(tick),
            "current_price": _fmt(self.current_price),
            "suggested_entry": _fmt(self.suggested_entry),
            "pullback_entry": _fmt(self.pullback_entry) if self.pullback_entry is not None else _fmt(self.suggested_entry),
            "breakout_trigger": _fmt(self.breakout_trigger) if self.breakout_trigger is not None else "N/A",
            "suggested_stop": _fmt(self.suggested_stop),
            "retest_stop": _fmt(self.retest_stop),
            "breakout_stop": _fmt(self.breakout_stop),
            "suggested_targets": [_fmt(t) for t in self.suggested_targets],
            "risk_reward_ratio": str(self.risk_reward_ratio),
            "risk_reward_target_index": self.risk_reward_target_index,
            "estimated_win_rate_pct": str(self.estimated_win_rate_pct),
            "expected_value_r": str(self.expected_value_r),
            "conviction": str(self.conviction) if self.conviction is not None else str(self.score),
            "grade": self.grade,
            "checklist_verification": self.checklist_verification.as_dict() if self.checklist_verification is not None else {},
            "conviction_factors": self.checklist_verification.as_dict() if self.checklist_verification is not None else {},
            "selection_gates": [
                {"title": item[0], "passed": item[1], "detail": item[2]}
                for item in self.checklist
            ],
            "btc_beta": str(self.btc_beta),
            "residual_return_24h_pct": f"{float(self.residual_return_24h * 100):+.2f}%",
            "funding_rate_bps": f"{float((self.funding_rate or Decimal('0')) * 10000):+.2f} bps",
            "oi_change_1h_pct": f"{float((self.oi_change_1h or Decimal('0')) * 100):+.2f}%" if self.oi_change_1h is not None else "N/A",
            "oi_change_4h_pct": f"{float((self.oi_change_4h or Decimal('0')) * 100):+.2f}%" if self.oi_change_4h is not None else "N/A",
            "oi_change_7d_pct": f"{float((self.oi_change_7d or Decimal('0')) * 100):+.2f}%" if self.oi_change_7d is not None else "N/A",
            "taker_buy_sell_ratio": f"{float(self.taker_ratio):.4f}" if self.taker_ratio is not None else "N/A",
            "taker_buy_sell_ratio_window_hours": self.taker_ratio_window_hours,
            "taker_buy_sell_ratio_1h": f"{float(self.taker_ratio_1h):.4f}" if self.taker_ratio_1h is not None else "N/A",
            "taker_buy_sell_ratio_4h": f"{float(self.taker_ratio_4h):.4f}" if self.taker_ratio_4h is not None else "N/A",
            "taker_buy_sell_ratio_24h": f"{float(self.taker_ratio_24h):.4f}" if self.taker_ratio_24h is not None else "N/A",
            "cvd_24h": str(self.cvd_24h) if self.cvd_24h is not None else "N/A",
            "cvd_z_score": str(self.cvd_z_score) if self.cvd_z_score is not None else "N/A",
            "orderflow_absorption": self.orderflow_absorption,
            "max_recommended_size_usd": str(self.max_recommended_size_usd) if self.max_recommended_size_usd is not None else "N/A",
            "poc_price": str(self.poc_price) if self.poc_price is not None else "N/A",
            "vah_price": str(self.vah_price) if self.vah_price is not None else "N/A",
            "val_price": str(self.val_price) if self.val_price is not None else "N/A",
            "adv_7d": str(self.adv_7d) if self.adv_7d is not None else "N/A",
            "adv_14d": str(self.adv_14d) if self.adv_14d is not None else "N/A",
            "volume_contraction_ratio": str(self.volume_contraction_ratio) if self.volume_contraction_ratio is not None else "N/A",
            "checklist": [
                {"title": item[0], "passed": item[1], "detail": item[2]}
                for item in self.checklist
            ],
            "score_breakdown": {
                "trend": str(self.score_breakdown.trend_score),
                "momentum": str(self.score_breakdown.momentum_score),
                "derivatives": str(self.score_breakdown.derivatives_score),
                "alpha": str(self.score_breakdown.alpha_score),
                "volume": str(self.score_breakdown.volume_score),
                "structure": str(self.score_breakdown.structure_score),
                "macro_multiplier": str(self.score_breakdown.macro_multiplier),
            },
            "rationale": list(self.rationale),
            "macro_narrative": self.macro_narrative,
            "evaluated_at": self.evaluated_at.isoformat(),
            "candles": list(self.candles),
            "is_discovery_tier": self.is_discovery_tier,
        }
        if self.kinetic_reason is not None or self.publication_lane != "ON_RADAR":
            result["publication_lane"] = self.publication_lane
            result["kinetic_reason"] = self.kinetic_reason
        if self.trigger_distance_pct is not None:
            result["trigger_distance_pct"] = f"{float(self.trigger_distance_pct):+.2f}%"
        if self.next_overhead_resistance is not None:
            result["next_overhead_resistance"] = _fmt(self.next_overhead_resistance)
        if self.room_to_next_resistance_pct is not None:
            result["room_to_next_resistance_pct"] = f"{float(self.room_to_next_resistance_pct):+.2f}%"
        if self.room_limited is not None:
            result["room_limited"] = self.room_limited
        if self.overhead_vpvr_status is not None:
            result["overhead_vpvr_status"] = self.overhead_vpvr_status
        if self.resistance_state is not None:
            result["resistance_state"] = self.resistance_state
        if self.leadership_flow is not None:
            result["leadership_flow"] = dict(self.leadership_flow)
        result["plan_diagnostics"] = describe_plan(
            direction=self.direction, execution_mode=self.execution_mode,
            entry=self.suggested_entry, stop=self.suggested_stop, targets=self.suggested_targets,
            reference_price=self.current_price, evaluated_at=self.evaluated_at,
            rr_target_index=self.risk_reward_target_index, context=self.bracket_context,
            fallback_levels=tuple((label, price) for label, price in (
                ("30d POC", self.poc_price), ("30d VAH", self.vah_price), ("30d VAL", self.val_price)
            ) if price is not None),
        )
        if self.continuation_evidence is not None:
            result["continuation_evidence"] = self.continuation_evidence
        if self.recovery_evidence is not None:
            result["recovery_evidence"] = self.recovery_evidence
            result["score_semantics"] = (
                "Heuristic ranking; early-recovery family carries no calibrated win-rate or EV claim."
            )
        if self.research_policy_version is not None:
            result["research_policy_version"] = self.research_policy_version
        if self.transition_snapshot is not None:
            result["transition_snapshot"] = self.transition_snapshot
        if self.activation_evidence is not None:
            result["activation_evidence"] = self.activation_evidence
        if self.coil_graduation_evidence is not None:
            result["coil_graduation_evidence"] = self.coil_graduation_evidence.as_dict()
        if self.t10_admission_receipt is not None:
            result["t10_admission_receipt"] = dict(self.t10_admission_receipt)
        return result


def calculate_opportunity_win_rate_and_ev(
    setup_label: SetupLabel | str,
    score: Decimal,
    checklist_passed: int,
    checklist_total: int,
    risk_reward_ratio: Decimal,
    taker_ratio: Decimal | None = None,
    macro_multiplier: Decimal | None = None,
) -> tuple[Decimal, Decimal]:
    """Calculate institutional estimated win rate % and mathematical expectancy (+R).

    Formulation:
    1. Base rate calibrated from historical Wyckoff/auction market edge.
    2. Quality Gate adjustment (0 to 100% checklist compliance).
    3. Multi-factor screener score confidence tier.
    4. Taker aggression flow confirmation.
    5. Macro liquidity tailwind / headwind multiplier.
    6. Expectancy calculation: E = (P_win * RR) - ((1 - P_win) * 1.0).
    """
    label_str = setup_label.value if hasattr(setup_label, "value") else str(setup_label)

    # 1. Setup base rate
    if "Spring" in label_str or "SPRING" in label_str or "Shakeout" in label_str:
        base_win = Decimal("68.5")
    elif "VCP" in label_str or "COMPRESSION" in label_str or "Compression" in label_str:
        base_win = Decimal("66.0")
    elif "UTAD" in label_str:
        base_win = Decimal("67.0")
    elif "Breakdown Coil" in label_str or "BREAKDOWN" in label_str:
        base_win = Decimal("63.0")
    elif "DISTRIBUTION" in label_str or "Distribution" in label_str:
        base_win = Decimal("65.0")
    elif "POC" in label_str:
        base_win = Decimal("62.5")
    elif "BREAKOUT" in label_str or "Breakout" in label_str:
        base_win = Decimal("62.0")
    else:
        base_win = Decimal("61.0")

    # 2. Quality Gate adjustment
    if checklist_total > 0:
        ratio = checklist_passed / checklist_total
        if ratio >= 1.0:
            base_win += Decimal("3.5")
        elif ratio >= 0.8:
            base_win += Decimal("1.5")
        elif ratio < 0.6:
            base_win -= Decimal("5.0")

    # 3. Composite Screener Score tier
    if score >= Decimal("75.0"):
        base_win += Decimal("2.5")
    elif score >= Decimal("65.0"):
        base_win += Decimal("1.0")
    elif score < Decimal("55.0"):
        base_win -= Decimal("3.0")

    # 4. Taker aggression adjustment
    if taker_ratio is not None:
        if taker_ratio >= Decimal("1.25"):
            base_win += Decimal("2.0")
        elif taker_ratio <= Decimal("0.85"):
            base_win -= Decimal("2.5")

    # 5. Macro multiplier adjustment
    if macro_multiplier is not None:
        if macro_multiplier >= Decimal("1.05"):
            base_win += Decimal("1.5")
        elif macro_multiplier <= Decimal("0.95"):
            base_win -= Decimal("3.0")

    # Institutional bounded range [45.0%, 78.0%]
    win_rate = max(Decimal("45.0"), min(Decimal("78.0"), base_win)).quantize(Decimal("0.1"))

    # Mathematical Expectancy (+R multiples)
    p_win = win_rate / Decimal("100.0")
    p_loss = Decimal("1.0") - p_win
    rr = max(Decimal("1.0"), risk_reward_ratio)
    ev = (p_win * rr) - (p_loss * Decimal("1.0"))
    ev_r = ev.quantize(Decimal("0.01"))

    return win_rate, ev_r
