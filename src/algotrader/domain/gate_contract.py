"""Canonical cross-layer archetype & checklist gate contract.

Single source of truth shared across:
- `radar_lifecycle.py` (multi-hour 5/5 retention re-verification)
- `auto_watchlist.py` (soft order-flow Watchlist demotion vs. structural hard invalidation)
- `tests/test_cross_layer_lifecycle_parity.py` (CI parity guard preventing split-brain drift)
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from algotrader.domain.bearish_continuation import (
    TITLES as CONTINUATION_GATE_TITLES,
)
from algotrader.domain.early_recovery import (
    FLOW_TITLE as RECOVERY_FLOW_TITLE,
)
from algotrader.domain.early_recovery import (
    STRUCTURAL_TITLES as RECOVERY_STRUCTURAL_TITLES,
)

# Short archetypes that intentionally originate above 30d VAH / POC and 4H EMA50
# during parabolic overbought blow-offs or Wyckoff Phase C Upthrusts:
CLIMAX_SHORT_ARCHETYPES: frozenset[str] = frozenset(
    {
        "EXHAUSTION_REVERSAL_SHORT",
        "UTAD_DIVERGENCE_SHORT",
    }
)

# Short archetypes anchored to 4H EMA50 resistance in `archetypes.py:414-423`
# even when 30d POC sits lower (`poc_30d < close <= ema50_4h`):
EMA50_ANCHORED_SHORT_ARCHETYPES: frozenset[str] = frozenset(
    {
        "VCP_DISTRIBUTION_SHORT",
    }
)

# Long archetypes permitted to base below 30d POC while holding 4H EMA50 / VAL / entry shelf:
BELOW_POC_LONG_ARCHETYPES: frozenset[str] = frozenset(
    {
        "MOMENTUM_EMERGING_LONG",
        "RECOVERY_RECLAIM_LONG",
        "RANGE_BOTTOM_ACCUMULATION_LONG",
        "SHORT_SQUEEZE_ABSORPTION_LONG",
    }
)

# Long archetypes permitted at T=0 (`screening_gates.py:224` & `kinetic_readiness.py`) to
# originate below 4H EMA50 when reclaiming local base / 4H EMA20 above invalidation stop:
EMERGING_SUB_EMA50_LONG_ARCHETYPES: frozenset[str] = frozenset(
    {
        "MOMENTUM_EMERGING_LONG",
        "SHORT_SQUEEZE_ABSORPTION_LONG",
    }
)

# Long archetypes permitted at T=0 (`screening_gates.py` / `kinetic_readiness.py`) to originate
# from a compressed base below 4H EMA50 while holding 4H/1H EMA20 & base stop shelf:
BELOW_EMA50_BASE_LONG_ARCHETYPES: frozenset[str] = frozenset(
    {
        "MOMENTUM_EMERGING_LONG",
        "SHORT_SQUEEZE_ABSORPTION_LONG",
        "FUNDING_SQUEEZE_SPRING_LONG",
    }
)

# Core base-consolidation archetypes explicitly admitted below 4H EMA50 at T=0
# (`screening_gates.py:195-207` allows >= 0.960 * ema50_4h; `archetypes.py:153,164,201`
# allows >= 0.975 for RANGE_BOTTOM/OI_ACCUM and >= 0.980 for VCP). Mirroring that floor
# in the shared Trend Baseline contract prevents Watchlist/Radar from killing a newly
# enrolled base (e.g. CAPUSDT admitted at 0.9826 * EMA50) at an unchanged price.
BASE_CONSOLIDATION_EMA_TOLERANCE: dict[str, Decimal] = {
    "RANGE_BOTTOM_ACCUMULATION_LONG": Decimal("0.960"),
    "OI_ACCUMULATION_LONG": Decimal("0.960"),
    "VCP_COMPRESSION_LONG": Decimal("0.975"),
}

# Canonical soft derivatives / order-flow gate titles across T=0 Screener & T+1h Lifecycle:
# - Long Accumulation & T+1h Retention: "Smart Money Absorption"
# - T=0 Distribution / Climax Shorts (`crypto_screener.py:3024`): "Trapped Longs / Funding"
# - T=0 Breakout Screener (`crypto_screener.py:3675`): "Derivatives Flow"
# - Early Recovery Family (`early_recovery.py`): "Positioning Confirmation"
# - Bearish Continuation Short (`bearish_continuation.py`): CONTINUATION_GATE_TITLES[4]
CONTINUATION_FLOW_TITLE: str = CONTINUATION_GATE_TITLES[4]
CONTINUATION_STRUCTURAL_TITLES: frozenset[str] = frozenset(CONTINUATION_GATE_TITLES[:4])

CANONICAL_SOFT_FLOW_TITLES: frozenset[str] = frozenset(
    {
        "Smart Money Absorption",
        "Trapped Longs / Funding",
        "Derivatives Flow",
    }
)


def is_soft_only_checklist_failure(
    failed_titles: set[str] | frozenset[str],
    *,
    setup_label: str = "",
) -> bool:
    """Return True iff failed_titles consists solely of the family's soft order-flow/derivatives gate."""
    if not failed_titles or len(failed_titles) != 1:
        return False
    lbl = setup_label.upper().strip()
    if lbl == "RECOVERY_RECLAIM_LONG":
        return failed_titles == {RECOVERY_FLOW_TITLE} and not (
            failed_titles & RECOVERY_STRUCTURAL_TITLES
        )
    if lbl == "BREAKDOWN_RETEST_SHORT":
        return failed_titles == {CONTINUATION_FLOW_TITLE} and not (
            failed_titles & CONTINUATION_STRUCTURAL_TITLES
        )
    only_title = next(iter(failed_titles))
    return only_title in CANONICAL_SOFT_FLOW_TITLES


@dataclass(frozen=True, slots=True)
class LongTrendBaselineDecision:
    """Shared family-aware Trend Baseline result across Radar retention and Watchlist guards."""

    passed: bool
    is_sub_ema50_base: bool
    base_floor: Decimal | None
    ema_floor: Decimal


def evaluate_long_trend_baseline(
    *,
    setup_label: str,
    current_price: Decimal,
    ema50_4h: Decimal,
    discovery_price: Decimal | None,
    stop_price: Decimal | None,
    ema_tolerance: Decimal = Decimal("0.992"),
    discovery_ema_threshold: Decimal = Decimal("0.992"),
) -> LongTrendBaselineDecision:
    """Single source of truth for Long Trend Baseline across `radar_lifecycle` & `auto_watchlist`.

    Eliminates the cross-layer split-brain where an emerging/squeeze setup admitted below
    4H EMA50 passed Radar retention's base shelf (`discovery_price * 0.975`) but was
    immediately killed at the exact same unchanged price upon soft demotion to Watchlist.
    """
    lbl = setup_label.upper().strip()
    base_tol = BASE_CONSOLIDATION_EMA_TOLERANCE.get(lbl)
    originated_in_base_band = bool(
        base_tol is not None
        and ema50_4h > Decimal("0")
        and discovery_price is not None
        and discovery_price > Decimal("0")
        and ema50_4h * base_tol <= discovery_price < ema50_4h * ema_tolerance
    )
    effective_ema_tolerance = (
        min(ema_tolerance, base_tol)
        if originated_in_base_band and base_tol is not None
        else ema_tolerance
    )
    ema_floor = ema50_4h * effective_ema_tolerance
    is_sub_ema50_base = bool(
        lbl in BELOW_EMA50_BASE_LONG_ARCHETYPES
        and ema50_4h > Decimal("0")
        and discovery_price is not None
        and discovery_price > Decimal("0")
        and discovery_price < ema50_4h * discovery_ema_threshold
    )
    if is_sub_ema50_base and discovery_price is not None:
        base_floor = discovery_price * Decimal("0.975")
        if stop_price is not None and stop_price > Decimal("0"):
            base_floor = max(base_floor, stop_price * Decimal("1.005"))
        passed = current_price >= ema_floor or current_price >= base_floor
        return LongTrendBaselineDecision(
            passed=passed,
            is_sub_ema50_base=True,
            base_floor=base_floor,
            ema_floor=ema_floor,
        )
    return LongTrendBaselineDecision(
        passed=current_price >= ema_floor,
        is_sub_ema50_base=False,
        base_floor=None,
        ema_floor=ema_floor,
    )


