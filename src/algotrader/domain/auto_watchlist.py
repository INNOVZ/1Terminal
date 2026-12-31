"""Domain logic for the disjoint 5/5 Radar -> 48h Potential Watchlist -> Resolved Ledger state machine.

Institutional design & measurement guarantees:
- ZERO DUPLICATION: Live 5/5 Radar candidates stay in `ON_RADAR` state and never appear
  in the Watchlist while live on the Radar.
- STRUCTURAL FILTERING ON EVICTION: When a candidate leaves the strict 5/5 Radar, it is
  promoted to `WATCHLIST` (for the remaining 48h window from publication) ONLY IF all 4
  structural gates (Trend Baseline, Anti-Chasing, Value Acceptance, Volatility Compression)
  remain positively verified and the eviction was caused solely by a mild soft-flow dip
  (not stop breach, structural break, acute liquidation, or severe orderflow dump).
- IMMEDIATE PRUNING: Any `WATCHLIST` (or `ON_RADAR`) episode that hits `TARGET_REACHED`,
  `STOP_BREACHED`, or reaches its 48-hour clock (`EXPIRED_48H`) is removed immediately from
  the active Watchlist and frozen into the Resolved Performance Ledger.
- CERTIFIED MEASUREMENT INTEGRITY (W1-W5):
  - Never fabricates an expiry endpoint price from stale/missing candles.
  - Only certifies `barrier_order_certified = True` when post-publication candle coverage
    is contiguous from `published_at` up to the barrier hit.
  - Excludes uncertified barrier hits, zero-observation expiries, and legacy unverified
    rows from measured denominators (`measured_resolved`, `target_hit_rate_pct`, `avg_return_pct`).
  - Requires explicit fresh in-window `live_observed_at` timestamps for live quotes.
  - Conservative stop priority applies if both stop and target touch in the same bar.
"""

from __future__ import annotations

import hashlib
import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from algotrader.domain.gate_contract import (
    BELOW_POC_LONG_ARCHETYPES,
    evaluate_long_trend_baseline,
    is_soft_only_checklist_failure,
)
from algotrader.domain.indicators import ema
from algotrader.domain.models import Candle

AUTO_WATCH_WINDOW_HOURS = 48
MEASUREMENT_SCHEMA_VERSION = "auto-watch-measurement-v2"
DEFAULT_G2_WATCH_FAMILIES = frozenset(
    {
        "COIL_SPRING_LONG",
        "VCP_COMPRESSION_LONG",
        "OI_ACCUMULATION_LONG",
        "SHORT_SQUEEZE_ABSORPTION_LONG",
    }
)
POST_TRIGGER_T1_PAYOFF_DIAGNOSTIC_MIN_RR = Decimal("1.25")
ROUND_TRIP_FRICTION_RATE = Decimal("0.0024")
BREAKOUT_ONLY_MODES = frozenset(
    {
        "CEILING_BREAKOUT",
        "BREAKOUT_TRIGGER",
        "BREAKDOWN_TRIGGER",
        "BREAKOUT_EXPANSION",
        "BREAKDOWN_EXPANSION",
    }
)
STRUCTURAL_GATE_TITLES = frozenset(
    {
        "Trend Baseline",
        "Anti-Chasing Validated",
        "Value Acceptance",
        "Volatility Compression",
    }
)
HARD_TERMINATION_STATES = frozenset(
    {
        "COMPLETED_TARGET",
        "SUPERSEDED",
        "POLICY_CHANGED",
    }
)
HARD_INVALIDATION_REASONS = frozenset(
    {
        "long_stop_loss_breached",
        "short_stop_loss_breached",
        "long_value_area_breakdown",
        "short_reclaimed_above_value",
        "radar_data_unavailable",
        "invalid_discovery_timestamp",
        "missing_price_or_stop",
    }
)


class AutoWatchStatus(StrEnum):
    ON_RADAR = "ON_RADAR"  # Live on 5/5 Radar — NOT duplicated in Watchlist
    WATCHLIST = "WATCHLIST"  # Soft-evicted from Radar, 4/4 structure intact, inside 48h window
    TARGET_REACHED = "TARGET_REACHED"
    STOP_BREACHED = "STOP_BREACHED"
    EXPIRED_48H = "EXPIRED_48H"
    HARD_INVALIDATED = "HARD_INVALIDATED"


class RadarPresence(StrEnum):
    ON_RADAR = "ON_RADAR"
    EVICTED_FROM_RADAR = "EVICTED_FROM_RADAR"


def _to_dec(value: Any) -> Decimal | None:
    if value is None or value == "" or value == "N/A":
        return None
    try:
        cleaned = (
            str(value)
            .replace("%", "")
            .replace("bps", "")
            .replace("$", "")
            .replace("+", "")
            .strip()
        )
        d = Decimal(cleaned)
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _parse_iso(ts: Any) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None or dt.utcoffset() is None:
            return None
        return dt.astimezone(UTC)
    except ValueError:
        return None


def directional_return_pct(
    *,
    direction: str,
    reference_price: Decimal,
    price: Decimal,
) -> Decimal:
    if reference_price <= 0 or price <= 0:
        return Decimal("0")
    sign = Decimal("-1") if direction.lower() == "short" else Decimal("1")
    return (sign * (price - reference_price) / reference_price * Decimal("100")).quantize(
        Decimal("0.01")
    )


def _clean_checklist(raw: Any) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ()
    out: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, Mapping):
            out.append(
                {
                    "title": str(item.get("title", "")),
                    "passed": bool(item.get("passed") is True),
                    "status": str(
                        item.get("status")
                        or ("passed" if item.get("passed") is True else "failed")
                    ),
                    "detail": str(item.get("detail", "")),
                }
            )
    return tuple(out)


@dataclass(frozen=True, slots=True)
class AutoWatchEpisode:
    """One 48-hour tracked Radar episode across ON_RADAR -> WATCHLIST -> RESOLVED."""

    episode_id: str
    symbol: str
    direction: str
    setup_label: str
    execution_mode: str
    score: Decimal
    tick_size: Decimal
    published_at: datetime
    expires_at: datetime
    signal_price: Decimal
    entry_price: Decimal
    trigger_price: Decimal | None
    stop_price: Decimal
    target_1: Decimal
    target_2: Decimal | None
    target_3: Decimal | None
    poc_price: Decimal | None
    vah_price: Decimal | None
    val_price: Decimal | None
    status: AutoWatchStatus = AutoWatchStatus.ON_RADAR
    radar_presence: RadarPresence = RadarPresence.ON_RADAR
    radar_status_label: str = "FRESH COIL"
    eviction_reason: str | None = None
    soft_gate_summary: str | None = None
    checklist: tuple[dict[str, Any], ...] = ()
    last_price: Decimal = Decimal("0")
    last_observed_price: Decimal | None = None
    last_checked_at: datetime | None = None
    current_return_pct: Decimal | None = None
    peak_mfe_pct: Decimal | None = None
    peak_mfe_at: datetime | None = None
    worst_mae_pct: Decimal | None = None
    worst_mae_at: datetime | None = None
    retest_touched: bool = False
    breakout_touched: bool = False
    was_promoted_to_watchlist: bool = False
    graduation_count: int = 0
    has_observations: bool = False
    coverage_complete: bool = False
    coverage_gaps: int = 0
    barrier_order_certified: bool = False
    endpoint_observed_at: datetime | None = None
    measurement_status: str = "pending"
    resolved_at: datetime | None = None
    resolved_price: Decimal | None = None
    resolved_return_pct: Decimal | None = None
    resolution_reason: str | None = None
    source_scan_id: str | None = None
    policy_version: str | None = None
    radar_episode_id: str | None = None
    radar_activation: dict[str, Any] | None = None
    unknown_telemetry_streak: int = 0
    post_t1_continuation: dict[str, Any] | None = None
    invalidation_followthrough: dict[str, Any] | None = None
    origin_lane: str | None = None
    leadership_flow: dict[str, Any] | None = None
    scan_gate_fail_streak: int = 0
    last_gate_audit_scan_id: str | None = None
    last_gate_audit_observed_at: datetime | None = None

    @property
    def is_live_tracked(self) -> bool:
        """True while the episode is either live ON_RADAR or in the 48h WATCHLIST."""
        return self.status in (AutoWatchStatus.ON_RADAR, AutoWatchStatus.WATCHLIST)

    @property
    def is_active(self) -> bool:
        """Compatibility alias for live tracked (not yet resolved) episodes."""
        return self.is_live_tracked

    @property
    def is_watchlist(self) -> bool:
        """True ONLY when soft-evicted from 5/5 Radar and actively monitored in 48h Watchlist."""
        return self.status is AutoWatchStatus.WATCHLIST

    @property
    def is_resolved(self) -> bool:
        return not self.is_live_tracked

    @property
    def plan_entry_triggered(self) -> bool:
        """True when price actually reached the episode's breakout or retest entry trigger."""
        return bool(
            self.breakout_touched
            or (self.execution_mode not in BREAKOUT_ONLY_MODES and self.retest_touched)
        )

    @property
    def is_untriggered_watchlist_cancellation(self) -> bool:
        """True when a staged Watchlist coil resolved before ever triggering or graduating."""
        return bool(
            self.is_resolved
            and self.effective_origin_lane == "WATCHLIST_COIL"
            and self.graduation_count == 0
            and self.radar_activation is None
            and not self.plan_entry_triggered
            and self.status is not AutoWatchStatus.TARGET_REACHED
        )

    @property
    def is_verified_g2_graduation(self) -> bool:
        """True when the episode graduated via typed G2 proof (or legacy pre-route graduation)."""
        if self.radar_activation is not None:
            route = self.radar_activation.get("activation_route")
            if route is not None:
                return str(route) == "G2_FUTURES_HOLD"
            return True
        return self.graduation_count >= 1

    @property
    def radar_lineage(self) -> str:
        """Historical Radar provenance for UI & ledger attribution."""
        if self.radar_presence is RadarPresence.ON_RADAR:
            return "ON_RADAR"
        if self.graduation_count >= 1 or self.radar_activation is not None:
            if self.is_verified_g2_graduation:
                return "GRADUATED_G2"
            return "DIRECT_FROM_WATCHLIST"
        if self.effective_origin_lane == "WATCHLIST_COIL":
            return "WATCHLIST_STAGED"
        return "EVICTED_FROM_RADAR"

    @property
    def effective_origin_lane(self) -> str:
        """Immutable admission origin lane (`ON_RADAR`, `WATCHLIST_COIL`, or `UNKNOWN`)."""
        if self.origin_lane in ("ON_RADAR", "WATCHLIST_COIL"):
            return self.origin_lane
        if (
            self.radar_activation is not None
            or self.radar_status_label == "PRE-IGNITION COIL"
            or self.eviction_reason == "awaiting_kinetic_ignition"
            or (self.eviction_reason or "").startswith("watchlist_")
            or (self.resolution_reason or "").startswith("watchlist_")
        ):
            return "WATCHLIST_COIL"
        if (
            self.radar_episode_id is not None
            or self.was_promoted_to_watchlist
            or self.status is AutoWatchStatus.ON_RADAR
        ):
            return "ON_RADAR"
        return "UNKNOWN"

    def watchlist_readiness(
        self,
        *,
        g2_supported_families: frozenset[str] = DEFAULT_G2_WATCH_FAMILIES,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Classify active Watchlist monitoring vs. G2 confirmation readiness (purely diagnostic)."""
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        is_long = self.direction.lower() == "long"
        g2_supported = is_long and self.setup_label in g2_supported_families

        post_trig_t1_rr_net: float | None = None
        if (
            self.trigger_price is not None
            and self.trigger_price > 0
            and self.stop_price > 0
            and self.target_1 > 0
        ):
            trig = self.trigger_price
            if is_long and self.stop_price < trig:
                gross_reward = (self.target_1 - trig) / trig
                gross_risk = (trig - self.stop_price) / trig
                net_reward = gross_reward - ROUND_TRIP_FRICTION_RATE
                net_risk = gross_risk + ROUND_TRIP_FRICTION_RATE
                if net_risk > 0:
                    post_trig_t1_rr_net = float((net_reward / net_risk).quantize(Decimal("0.01")))
            elif not is_long and trig < self.stop_price:
                gross_reward = (trig - self.target_1) / trig
                gross_risk = (self.stop_price - trig) / trig
                net_reward = gross_reward - ROUND_TRIP_FRICTION_RATE
                net_risk = gross_risk + ROUND_TRIP_FRICTION_RATE
                if net_risk > 0:
                    post_trig_t1_rr_net = float((net_reward / net_risk).quantize(Decimal("0.01")))

        low_payoff_diag = (
            post_trig_t1_rr_net is not None
            and Decimal(str(post_trig_t1_rr_net)) < POST_TRIGGER_T1_PAYOFF_DIAGNOSTIC_MIN_RR
        )

        if self.status is AutoWatchStatus.ON_RADAR:
            return {
                "watch_stage": "ON_RADAR",
                "g2_supported_family": g2_supported,
                "readiness_blocker": None,
                "readiness_blocker_label": "Live on 5/5 Radar",
                "post_trigger_t1_rr_net": post_trig_t1_rr_net,
                "low_post_trigger_payoff": low_payoff_diag,
            }
        if self.is_resolved:
            return {
                "watch_stage": "RESOLVED",
                "g2_supported_family": g2_supported,
                "readiness_blocker": None,
                "readiness_blocker_label": self.status.value,
                "post_trigger_t1_rr_net": post_trig_t1_rr_net,
                "low_post_trigger_payoff": low_payoff_diag,
            }

        blocker: str
        label: str
        stage: str = "MONITORING_ONLY"
        has_unknown_telemetry = (
            self.eviction_reason == "transient_unknown_telemetry_grace"
            or self.radar_status_label == "DATA GRACE WATCH"
            or (
                bool(self.checklist)
                and all(
                    isinstance(item, Mapping) and item.get("status") == "unknown"
                    for item in self.checklist
                )
            )
        )
        if has_unknown_telemetry:
            blocker = "telemetry_unavailable_grace"
            label = "Telemetry unavailable · private data-grace watch (monitoring only)"
        elif not is_long:
            blocker = "short_monitoring_only"
            label = "Short monitoring only (G2 applies to long coils)"
        elif self.graduation_count >= 1:
            blocker = "already_graduated"
            label = "Already graduated once (monitoring only)"
        elif not g2_supported:
            blocker = "family_outside_g2_graduation"
            label = "Family outside G2 graduation (monitoring only)"
        elif self.trigger_price is None or self.trigger_price <= 0:
            blocker = "missing_breakout_trigger"
            label = "Missing breakout trigger price"
        elif ref_now >= self.expires_at:
            blocker = "window_expired"
            label = "48h staging window elapsed"
        else:
            from algotrader.domain.coil_graduation import (
                MAX_ARMED_WATCH_EXTENSION_RATIO,
                MAX_HOLD_EXTENSION_RATIO,
                has_graduatable_trigger_room,
            )

            effective_px = (
                self.last_observed_price
                if self.last_observed_price is not None
                and self.last_observed_price.is_finite()
                and self.last_observed_price > Decimal("0")
                else self.last_price
            )
            has_g2_trig_room = has_graduatable_trigger_room(
                self.trigger_price,
                self.target_1,
                self.target_2,
                require_target_2=self.target_2 is not None,
            )
            has_retest_signal_room = (
                self.execution_mode not in BREAKOUT_ONLY_MODES
                and self.signal_price.is_finite()
                and self.signal_price > Decimal("0")
                and self.target_1.is_finite()
                and self.target_1 > Decimal("0")
                and (self.target_1 - self.signal_price) / self.signal_price >= Decimal("0.060")
            )
            cur_trig_dist = (
                (self.trigger_price - effective_px) / effective_px
                if self.trigger_price is not None
                and effective_px.is_finite()
                and effective_px > Decimal("0")
                else Decimal("0")
            )
            init_trig_dist = (
                (self.trigger_price - self.signal_price) / self.signal_price
                if self.trigger_price is not None
                and self.signal_price.is_finite()
                and self.signal_price > Decimal("0")
                else Decimal("0")
            )
            va6_opt: Decimal | None = None
            soft_summary = str(self.soft_gate_summary or "")
            if "va6=" in soft_summary:
                try:
                    va6_opt = Decimal(soft_summary.split("va6=")[1].split(")")[0].split(",")[0])
                except Exception:
                    va6_opt = None
            stalled_ceiling_bo = (
                self.execution_mode == "CEILING_BREAKOUT"
                and self.effective_origin_lane == "WATCHLIST_COIL"
                and not self.was_promoted_to_watchlist
                and not self.breakout_touched
                and (
                    cur_trig_dist > Decimal("0.030")
                    or (
                        init_trig_dist > Decimal("0.015")
                        and va6_opt is not None
                        and va6_opt < Decimal("0.70")
                    )
                )
            )

            if not has_g2_trig_room:
                if has_retest_signal_room:
                    blocker = "retest_plan_only_trigger_near_t1"
                    label = "Retest plan only · T1 too close to trigger for G2 (monitoring only)"
                else:
                    blocker = "insufficient_trigger_to_target_room"
                    label = "T1/T2 too close to trigger for G2 shelf floor (monitoring only)"
            elif (
                effective_px.is_finite()
                and effective_px > Decimal("0")
                and self.trigger_price is not None
                and effective_px > self.trigger_price * MAX_ARMED_WATCH_EXTENSION_RATIO
            ):
                blocker = "extended_above_trigger_without_hold"
                label = "Extended >6.0% above trigger without G2 5/5 hold (monitoring only)"
            elif stalled_ceiling_bo:
                blocker = "stalled_below_ceiling_breakout"
                label = "Stalled below unbroken ceiling resistance (monitoring only)"
            elif self.was_promoted_to_watchlist:
                stage = "ARMED_G2_CONFIRMATION"
                blocker = "demoted_awaiting_trigger_hold"
                label = "Demoted from Radar · awaiting 15m close & hold above trigger"
            elif (
                effective_px.is_finite()
                and effective_px > Decimal("0")
                and self.trigger_price is not None
                and effective_px > self.trigger_price * MAX_HOLD_EXTENSION_RATIO
            ):
                stage = "ARMED_G2_CONFIRMATION"
                blocker = "awaiting_pullback_into_hold_band"
                label = "Above trigger · armed for G2 on 15m hold <= +2.5% band"
            else:
                stage = "ARMED_G2_CONFIRMATION"
                blocker = "awaiting_15m_close_and_hold"
                label = "Armed for G2 · awaiting 15m close & hold + fresh 5/5"

        return {
            "watch_stage": stage,
            "g2_supported_family": g2_supported,
            "readiness_blocker": blocker,
            "readiness_blocker_label": label,
            "post_trigger_t1_rr_net": post_trig_t1_rr_net,
            "low_post_trigger_payoff": low_payoff_diag,
        }

    @property
    def invalidation_category(self) -> str | None:
        if self.status is not AutoWatchStatus.HARD_INVALIDATED:
            return None
        reason = self.resolution_reason or self.eviction_reason or ""
        if reason in {
            "replaced_by_new_thesis", "screening_policy_changed_requires_fresh_qualification",
            "max_retention_age_exceeded",
        } or "slate_reset" in reason:
            return "administrative"
        if reason in {
            "", "radar_data_unavailable", "unknown_telemetry_at_eviction", "eviction_telemetry_missing",
            "incomplete_gate_checklist", "invalid_discovery_timestamp", "missing_price_or_stop",
        }:
            return "missing_evidence"
        if reason.startswith(("severe_", "oi_", "acute_", "volume_blowoff_vcr_")) or reason in {
            "funding_crowded", "short_funding_squeeze_risk",
        }:
            return "risk_guard"
        if reason.startswith(("structural_gate_failed:", "watchlist_")) or reason in {
            "failed_breakout_rejection", "long_value_area_breakdown", "short_reclaimed_above_value",
        }:
            return "structural"
        return "other"

    @property
    def tracks_invalidation_followthrough(self) -> bool:
        reason = self.resolution_reason or self.eviction_reason or ""
        return (
            self.status is AutoWatchStatus.HARD_INVALIDATED
            and self.resolved_at is not None
            and self.published_at <= self.resolved_at < self.expires_at
            and (reason == "structural_gate_failed:Anti-Chasing Validated"
                 or (self.direction.lower() == "short" and reason.startswith("severe_short_squeeze_taker_")))
        )

    @property
    def is_measured_outcome(self) -> bool:
        """True only when a resolved episode has a certified, verified measurement."""
        if not self.is_resolved or self.measurement_status == "legacy_unverified":
            return False
        if self.resolved_return_pct is None:
            return False
        if self.status in (AutoWatchStatus.TARGET_REACHED, AutoWatchStatus.STOP_BREACHED):
            return self.barrier_order_certified
        if self.status is AutoWatchStatus.EXPIRED_48H:
            if self.resolution_reason == "max_retention_age_exceeded":
                return self.measurement_status == "retention_exit_measured" and self.endpoint_observed_at is not None
            return self.endpoint_observed_at is not None
        return False

    def measurement_dict(self) -> dict[str, Any]:
        return {
            "version": MEASUREMENT_SCHEMA_VERSION,
            "has_observations": self.has_observations,
            "coverage_complete": self.coverage_complete,
            "coverage_gaps": self.coverage_gaps,
            "barrier_order_certified": self.barrier_order_certified,
            "endpoint_observed_at": (
                self.endpoint_observed_at.isoformat() if self.endpoint_observed_at else None
            ),
            "last_observed_price": (
                str(self.last_observed_price) if self.last_observed_price is not None else None
            ),
            "measurement_status": self.measurement_status,
            "unknown_telemetry_streak": self.unknown_telemetry_streak,
            "post_t1_continuation": self.post_t1_continuation,
            **(
                {"origin_lane": self.origin_lane}
                if self.origin_lane in ("ON_RADAR", "WATCHLIST_COIL")
                else {}
            ),
            **(
                {"invalidation_followthrough": self.invalidation_followthrough}
                if self.invalidation_followthrough is not None else {}
            ),
            **(
                {"leadership_flow": dict(self.leadership_flow)}
                if self.leadership_flow is not None else {}
            ),
            **(
                {"scan_gate_fail_streak": int(self.scan_gate_fail_streak)}
                if self.scan_gate_fail_streak > 0 else {}
            ),
            **(
                {"last_gate_audit_scan_id": self.last_gate_audit_scan_id}
                if self.last_gate_audit_scan_id is not None else {}
            ),
            **(
                {"last_gate_audit_observed_at": self.last_gate_audit_observed_at.isoformat()}
                if self.last_gate_audit_observed_at is not None else {}
            ),
        }

    def as_dict(
        self,
        *,
        now: datetime | None = None,
        g2_supported_families: frozenset[str] = DEFAULT_G2_WATCH_FAMILIES,
    ) -> dict[str, Any]:
        ref_now = now or datetime.now(UTC)
        remaining_sec = max(0, int((self.expires_at - ref_now).total_seconds()))
        elapsed_sec = max(
            0,
            int(((self.resolved_at or ref_now) - self.published_at).total_seconds()),
        )

        is_legacy = self.measurement_status == "legacy_unverified"
        if is_legacy:
            wire_resolved_price: float | None = None
            wire_resolved_ret: float | None = None
            wire_cur_ret: float | None = None
            wire_mfe: float | None = None
            wire_mae: float | None = None
            wire_mfe_at: str | None = None
            wire_mae_at: str | None = None
            wire_last_obs: float | None = None
        else:
            wire_resolved_price = (
                float(self.resolved_price) if self.resolved_price is not None else None
            )
            wire_resolved_ret = (
                float(self.resolved_return_pct) if self.resolved_return_pct is not None else None
            )
            wire_cur_ret = (
                wire_resolved_ret
                if self.is_resolved
                else (float(self.current_return_pct) if self.current_return_pct is not None else None)
            )
            wire_mfe = float(self.peak_mfe_pct) if (self.has_observations and self.peak_mfe_pct is not None) else None
            wire_mae = float(self.worst_mae_pct) if (self.has_observations and self.worst_mae_pct is not None) else None
            wire_mfe_at = self.peak_mfe_at.isoformat() if (self.has_observations and self.peak_mfe_at) else None
            wire_mae_at = self.worst_mae_at.isoformat() if (self.has_observations and self.worst_mae_at) else None
            wire_last_obs = (
                float(self.last_observed_price) if self.last_observed_price is not None else None
            )

        effective_price_dec: Decimal | None
        if self.is_resolved:
            effective_price_dec = self.resolved_price if not is_legacy else None
        else:
            effective_price_dec = (
                self.last_observed_price
                if self.last_observed_price is not None and self.last_observed_price > 0
                else (self.last_price if self.last_price > 0 else None)
            )

        sign = Decimal("-1") if self.direction.lower() == "short" else Decimal("1")
        dist_t1_pct = (
            (sign * (self.target_1 - effective_price_dec) / effective_price_dec * Decimal("100")).quantize(
                Decimal("0.01")
            )
            if effective_price_dec is not None and effective_price_dec > 0 and self.target_1 > 0
            else None
        )
        dist_stop_pct = (
            (sign * (effective_price_dec - self.stop_price) / effective_price_dec * Decimal("100")).quantize(
                Decimal("0.01")
            )
            if effective_price_dec is not None and effective_price_dec > 0 and self.stop_price > 0
            else None
        )
        dist_trigger_pct = (
            (sign * (self.trigger_price - effective_price_dec) / effective_price_dec * Decimal("100")).quantize(
                Decimal("0.01")
            )
            if effective_price_dec is not None
            and effective_price_dec > 0
            and self.trigger_price is not None
            and self.trigger_price > 0
            else None
        )
        room_trigger_to_t1_pct = (
            (sign * (self.target_1 - self.trigger_price) / self.trigger_price * Decimal("100")).quantize(
                Decimal("0.01")
            )
            if self.trigger_price is not None and self.trigger_price > 0 and self.target_1 > 0
            else None
        )
        passed_gates = sum(1 for item in self.checklist if item.get("passed") is True)
        total_gates = len(self.checklist) if self.checklist else 5
        display_last_price = (
            float(effective_price_dec)
            if effective_price_dec is not None
            else (
                wire_last_obs
                if wire_last_obs is not None
                else float(self.signal_price)
            )
        )
        return {
            "episode_id": self.episode_id,
            "symbol": self.symbol,
            "direction": self.direction,
            "setup_label": self.setup_label,
            "execution_mode": self.execution_mode,
            "score": float(self.score),
            "tick_size": str(self.tick_size),
            "published_at": self.published_at.isoformat(),
            "published_date": self.published_at.strftime("%Y-%m-%d"),
            "expires_at": self.expires_at.isoformat(),
            "remaining_seconds": remaining_sec if self.is_live_tracked else 0,
            "elapsed_seconds": elapsed_sec,
            "signal_price": float(self.signal_price),
            "entry_price": float(self.entry_price),
            "trigger_price": float(self.trigger_price) if self.trigger_price is not None else None,
            "stop_price": float(self.stop_price),
            "target_1": float(self.target_1),
            "target_2": float(self.target_2) if self.target_2 is not None else None,
            "target_3": float(self.target_3) if self.target_3 is not None else None,
            "poc_price": float(self.poc_price) if self.poc_price is not None else None,
            "vah_price": float(self.vah_price) if self.vah_price is not None else None,
            "val_price": float(self.val_price) if self.val_price is not None else None,
            "status": self.status.value,
            "radar_presence": self.radar_presence.value,
            "radar_status_label": self.radar_status_label,
            "eviction_reason": self.eviction_reason,
            "soft_gate_summary": self.soft_gate_summary,
            "checklist": list(self.checklist),
            "gates_passed": passed_gates,
            "gates_total": total_gates,
            "last_price": display_last_price,
            "last_observed_price": wire_last_obs,
            "last_checked_at": self.last_checked_at.isoformat() if self.last_checked_at else None,
            "current_return_pct": wire_cur_ret,
            "peak_mfe_pct": wire_mfe,
            "peak_mfe_at": wire_mfe_at,
            "worst_mae_pct": wire_mae,
            "worst_mae_at": wire_mae_at,
            "retest_touched": self.retest_touched,
            "breakout_touched": self.breakout_touched,
            "was_promoted_to_watchlist": self.was_promoted_to_watchlist,
            "graduation_count": self.graduation_count,
            "has_observations": self.has_observations,
            "coverage_complete": self.coverage_complete,
            "coverage_gaps": self.coverage_gaps,
            "barrier_order_certified": self.barrier_order_certified,
            "endpoint_observed_at": (
                self.endpoint_observed_at.isoformat() if self.endpoint_observed_at else None
            ),
            "measurement_status": (
                "invalidation_mark"
                if self.status is AutoWatchStatus.HARD_INVALIDATED and not is_legacy
                else self.measurement_status
            ),
            "dist_to_t1_pct": float(dist_t1_pct) if dist_t1_pct is not None else None,
            "dist_to_stop_pct": float(dist_stop_pct) if dist_stop_pct is not None else None,
            "dist_to_trigger_pct": float(dist_trigger_pct) if dist_trigger_pct is not None else None,
            "room_trigger_to_t1_pct": (
                float(room_trigger_to_t1_pct) if room_trigger_to_t1_pct is not None else None
            ),
            "resolved_at": self.resolved_at.isoformat() if self.resolved_at else None,
            "resolved_price": wire_resolved_price,
            "resolved_return_pct": wire_resolved_ret,
            "resolution_reason": self.resolution_reason,
            **({"invalidation_category": self.invalidation_category} if self.status is AutoWatchStatus.HARD_INVALIDATED else {}),
            **({"tracks_invalidation_followthrough": True} if self.tracks_invalidation_followthrough else {}),
            "source_scan_id": self.source_scan_id,
            "policy_version": self.policy_version,
            "radar_episode_id": self.radar_episode_id,
            "origin_lane": self.effective_origin_lane,
            "is_untriggered_watchlist_cancellation": self.is_untriggered_watchlist_cancellation,
            "radar_lineage": self.radar_lineage,
            "watchlist_readiness": self.watchlist_readiness(
                g2_supported_families=g2_supported_families,
                now=ref_now,
            ),
            "staging_episode_id": (
                self.episode_id if self.radar_activation is not None else None
            ),
            "radar_activation": self._wire_radar_activation(
                observed_price=self.resolved_price if self.is_resolved else self.last_observed_price
            ),
            "post_t1_continuation": self.post_t1_continuation,
            **(
                {"invalidation_followthrough": self.invalidation_followthrough}
                if self.invalidation_followthrough is not None else {}
            ),
            **(
                {"leadership_flow": dict(self.leadership_flow)}
                if self.leadership_flow is not None else {}
            ),
            **(
                {"scan_gate_fail_streak": int(self.scan_gate_fail_streak)}
                if self.scan_gate_fail_streak > 0 else {}
            ),
            **(
                {"last_gate_audit_scan_id": self.last_gate_audit_scan_id}
                if self.last_gate_audit_scan_id is not None else {}
            ),
            **(
                {"last_gate_audit_observed_at": self.last_gate_audit_observed_at.isoformat()}
                if self.last_gate_audit_observed_at is not None else {}
            ),
        }

    def _wire_radar_activation(
        self, *, observed_price: Decimal | None
    ) -> dict[str, Any] | None:
        if not self.radar_activation:
            return None
        act = dict(self.radar_activation)
        out: dict[str, Any] = {
            "radar_episode_id": act.get("radar_episode_id") or self.radar_episode_id,
            "staging_episode_id": act.get("staging_episode_id") or self.episode_id,
            "activated_at": act.get("activated_at"),
            "scan_id": act.get("scan_id"),
            "execution_mode": act.get("execution_mode"),
            "score": float(act["score"]) if act.get("score") is not None else None,
            "signal_price": float(act["signal_price"]) if act.get("signal_price") is not None else None,
            "entry_price": float(act["entry_price"]) if act.get("entry_price") is not None else None,
            "trigger_price": float(act["trigger_price"]) if act.get("trigger_price") is not None else None,
            "stop_price": float(act["stop_price"]) if act.get("stop_price") is not None else None,
            "target_1": float(act["target_1"]) if act.get("target_1") is not None else None,
            "target_2": float(act["target_2"]) if act.get("target_2") is not None else None,
            "target_3": float(act["target_3"]) if act.get("target_3") is not None else None,
        }
        if act.get("activation_route") is not None:
            out["activation_route"] = str(act["activation_route"])
            out["g2_verified"] = bool(act.get("g2_verified"))
        act_sig = _to_dec(act.get("signal_price"))
        if act_sig is not None and act_sig > 0 and observed_price is not None and observed_price > 0:
            act_ret = directional_return_pct(
                direction=self.direction,
                reference_price=act_sig,
                price=observed_price,
            )
            out["activation_return_pct"] = float(act_ret)
        else:
            out["activation_return_pct"] = None
        return out


def has_verified_g2_graduation(candidate: Mapping[str, Any] | None) -> bool:
    """Return True ONLY when a Radar candidate carries typed verified G2 graduation proof."""
    if not isinstance(candidate, Mapping):
        return False
    ev = candidate.get("coil_graduation_evidence")
    if isinstance(ev, Mapping):
        return ev.get("verified") is True
    verified_attr = getattr(ev, "verified", None)
    if isinstance(verified_attr, bool):
        return verified_attr
    return False


def build_radar_activation_plan(
    *,
    staging_episode_id: str,
    radar_episode: AutoWatchEpisode,
    activated_at: datetime,
    scan_id: str | None = None,
    activation_route: str | None = None,
) -> dict[str, Any]:
    """Build an immutable activation-plan linkage snapshot when a staged coil reaches ON_RADAR."""
    plan: dict[str, Any] = {
        "radar_episode_id": radar_episode.episode_id,
        "staging_episode_id": staging_episode_id,
        "activated_at": activated_at.astimezone(UTC).isoformat(),
        "scan_id": scan_id or radar_episode.source_scan_id,
        "execution_mode": radar_episode.execution_mode,
        "score": str(radar_episode.score),
        "signal_price": str(radar_episode.signal_price),
        "entry_price": str(radar_episode.entry_price),
        "trigger_price": (
            str(radar_episode.trigger_price)
            if radar_episode.trigger_price is not None
            else None
        ),
        "stop_price": str(radar_episode.stop_price),
        "target_1": str(radar_episode.target_1),
        "target_2": str(radar_episode.target_2) if radar_episode.target_2 is not None else None,
        "target_3": str(radar_episode.target_3) if radar_episode.target_3 is not None else None,
    }
    if activation_route is not None:
        plan["activation_route"] = activation_route
        plan["g2_verified"] = activation_route == "G2_FUTURES_HOLD"
    return plan


def build_auto_watch_episode(
    candidate: Mapping[str, Any],
    *,
    published_at: datetime | None = None,
    scan_id: str | None = None,
    window_hours: int = AUTO_WATCH_WINDOW_HOURS,
) -> AutoWatchEpisode | None:
    """Create an AutoWatchEpisode in ON_RADAR state from a verified 5/5 Radar candidate."""
    symbol = str(candidate.get("symbol", "")).upper().strip()
    if not symbol:
        return None
    direction = str(candidate.get("direction", "long")).lower().strip()
    if direction not in ("long", "short"):
        return None

    checklist = _clean_checklist(candidate.get("checklist"))
    if len(checklist) != 5 or any(
        not item["passed"] or item["status"] != "passed" for item in checklist
    ):
        return None

    radar_signal = candidate.get("radar_signal")
    sig_map = radar_signal if isinstance(radar_signal, Mapping) else {}
    pub_dt = (
        _parse_iso(sig_map.get("published_at"))
        or published_at
        or _parse_iso(candidate.get("first_seen_at"))
        or _parse_iso(candidate.get("evaluated_at"))
    )
    if pub_dt is None:
        return None
    pub_dt = pub_dt.astimezone(UTC)

    signal_price = (
        _to_dec(sig_map.get("price"))
        or _to_dec(candidate.get("radar_trigger_entry"))
        or _to_dec(candidate.get("current_price"))
    )
    entry_price = _to_dec(candidate.get("suggested_entry")) or _to_dec(candidate.get("pullback_entry"))
    trigger_price = _to_dec(candidate.get("breakout_trigger"))
    stop_price = _to_dec(candidate.get("radar_trigger_stop")) or _to_dec(candidate.get("suggested_stop"))
    raw_targets = candidate.get("suggested_targets") or ()
    targets = [t for t in (_to_dec(x) for x in raw_targets) if t is not None and t > 0]

    if (
        signal_price is None
        or signal_price <= 0
        or entry_price is None
        or entry_price <= 0
        or stop_price is None
        or stop_price <= 0
        or not targets
    ):
        return None

    t1 = targets[0]
    t2 = targets[1] if len(targets) > 1 else None
    t3 = targets[2] if len(targets) > 2 else None

    if direction == "long" and not (stop_price < t1):
        return None
    if direction == "short" and not (t1 < stop_price):
        return None

    setup_label = str(candidate.get("setup_label", "UNKNOWN")).strip() or "UNKNOWN"
    execution_mode = str(candidate.get("execution_mode", "RETEST_ACCUMULATION")).upper().strip()
    score = _to_dec(candidate.get("score")) or Decimal("0")
    tick_size = _to_dec(candidate.get("tick_size")) or Decimal("0.0001")

    episode_id = str(sig_map.get("episode_id") or "").strip()
    if not episode_id:
        origin_iso = (
            (_parse_iso(candidate.get("first_seen_at")) or _parse_iso(candidate.get("evaluated_at")) or pub_dt)
            .astimezone(UTC)
            .isoformat()
        )
        raw_key = f"{symbol}|{direction}|{setup_label}|{origin_iso}"
        episode_id = hashlib.sha256(raw_key.encode()).hexdigest()[:32]

    return AutoWatchEpisode(
        episode_id=episode_id,
        symbol=symbol,
        direction=direction,
        setup_label=setup_label,
        execution_mode=execution_mode,
        score=score,
        tick_size=tick_size,
        published_at=pub_dt,
        expires_at=pub_dt + timedelta(hours=window_hours),
        signal_price=signal_price,
        entry_price=entry_price,
        trigger_price=trigger_price,
        stop_price=stop_price,
        target_1=t1,
        target_2=t2,
        target_3=t3,
        poc_price=_to_dec(candidate.get("poc_price")),
        vah_price=_to_dec(candidate.get("vah_price")),
        val_price=_to_dec(candidate.get("val_price")),
        status=AutoWatchStatus.ON_RADAR,
        radar_presence=RadarPresence.ON_RADAR,
        radar_status_label=str(candidate.get("radar_status_label") or "FRESH COIL"),
        origin_lane="ON_RADAR",
        checklist=checklist,
        last_price=signal_price,
        last_observed_price=None,
        last_checked_at=pub_dt,
        current_return_pct=None,
        peak_mfe_pct=None,
        peak_mfe_at=None,
        worst_mae_pct=None,
        worst_mae_at=None,
        has_observations=False,
        coverage_complete=False,
        coverage_gaps=0,
        barrier_order_certified=False,
        endpoint_observed_at=None,
        measurement_status="pending",
        source_scan_id=scan_id or str(sig_map.get("scan_id") or "") or None,
        policy_version=(
            str(candidate["screening_policy_version"]).strip()
            if candidate.get("screening_policy_version")
            else None
        ),
        leadership_flow=(
            dict(candidate["leadership_flow"])
            if isinstance(candidate.get("leadership_flow"), Mapping)
            else None
        ),
    )


def classify_radar_eviction(
    episode: AutoWatchEpisode,
    *,
    event: Mapping[str, Any] | None,
    now: datetime,
    unknown_telemetry_grace_cycles: int = 0,
) -> tuple[AutoWatchStatus, str, str | None, tuple[dict[str, Any], ...]]:
    """Decide whether a candidate evicted from 5/5 Radar qualifies for the 48h Potential Watchlist.

    Promotes to WATCHLIST ONLY when:
      1. Episode is still inside its 48h window.
      2. Eviction was NOT a hard termination (stop hit, target hit, expiry, value-area loss, unknown data),
         except when `unknown_telemetry_grace_cycles > 0` explicitly grants bounded private-watchlist
         grace for transient unknown/unavailable refresh telemetry (while still strictly evicting
         the candidate from public 5/5 ON_RADAR).
      3. All 4 structural gates (Trend, Anti-Chasing, Value Acceptance, Volatility Compression)
         are positively verified (`passed == True`).
      4. Only Smart Money Absorption failed AND the flow dip is soft (not acute liquidation or
         severe taker dump: Long taker >= 0.78, 1h OI > -5%, 7d OI >= -8%, funding < 15 bps;
         Short taker <= 1.32, funding > -5 bps).
      5. Price remains strictly intact between stop_price and target_1.
    """
    ref_now = now.astimezone(UTC)
    if ref_now >= episode.expires_at:
        return AutoWatchStatus.EXPIRED_48H, "window_48h_elapsed", None, episode.checklist

    if not event:
        return AutoWatchStatus.HARD_INVALIDATED, "eviction_telemetry_missing", None, episode.checklist

    state = str(event.get("state") or "").upper().strip()
    reason = str(event.get("reason") or state or "evicted_from_radar").strip()
    raw_cand = event.get("candidate")
    cand: Mapping[str, Any] = raw_cand if isinstance(raw_cand, Mapping) else {}
    checklist = _clean_checklist(cand.get("checklist")) or episode.checklist
    grace_limit = max(0, int(unknown_telemetry_grace_cycles))

    if state == "COMPLETED_TARGET" or "target_reached" in reason:
        return AutoWatchStatus.TARGET_REACHED, reason, None, checklist
    if "stop_loss_breached" in reason or state == "STOP_HIT":
        return AutoWatchStatus.STOP_BREACHED, reason, None, checklist
    if state == "EXPIRED" or reason == "max_retention_age_exceeded":
        return AutoWatchStatus.EXPIRED_48H, "max_retention_age_exceeded", None, checklist

    is_transient_unavailable = reason == "radar_data_unavailable" and grace_limit > 0
    if state in HARD_TERMINATION_STATES or (
        reason in HARD_INVALIDATION_REASONS and not is_transient_unavailable
    ):
        return AutoWatchStatus.HARD_INVALIDATED, reason, None, checklist

    cur_px = _to_dec(cand.get("current_price")) or episode.last_observed_price or episode.last_price
    is_short = episode.direction.lower() == "short"
    if cur_px is not None and cur_px > 0:
        if not is_short:
            if cur_px <= episode.stop_price:
                return AutoWatchStatus.STOP_BREACHED, "stop_breached_at_eviction", None, checklist
            if cur_px >= episode.target_1:
                return AutoWatchStatus.TARGET_REACHED, "target_1_reached_at_eviction", None, checklist
        else:
            if cur_px >= episode.stop_price:
                return AutoWatchStatus.STOP_BREACHED, "stop_breached_at_eviction", None, checklist
            if cur_px <= episode.target_1:
                return AutoWatchStatus.TARGET_REACHED, "target_1_reached_at_eviction", None, checklist

    if len(checklist) != 5:
        return AutoWatchStatus.HARD_INVALIDATED, "incomplete_gate_checklist", None, checklist

    failed_items = [item for item in checklist if not item["passed"] or item["status"] != "passed"]
    if not failed_items:
        if is_transient_unavailable:
            next_streak = episode.unknown_telemetry_streak + 1
            if next_streak <= grace_limit:
                return (
                    AutoWatchStatus.WATCHLIST,
                    "transient_unknown_telemetry_grace",
                    f"Telemetry unavailable ({next_streak}/{grace_limit}); monitoring privately",
                    checklist,
                )
            return AutoWatchStatus.HARD_INVALIDATED, "radar_data_unavailable", None, checklist
        return AutoWatchStatus.WATCHLIST, reason, "Structure 5/5 intact", checklist

    failed_titles = {item["title"] for item in failed_items}
    unknown_items = [item for item in checklist if item["status"] == "unknown"]
    if unknown_items or is_transient_unavailable:
        explicit_failed_titles = {
            item["title"]
            for item in failed_items
            if item["status"] != "unknown"
        }
        no_structural_failure = not explicit_failed_titles or is_soft_only_checklist_failure(
            explicit_failed_titles, setup_label=episode.setup_label
        )
        next_streak = episode.unknown_telemetry_streak + 1
        if grace_limit > 0 and no_structural_failure and next_streak <= grace_limit:
            return (
                AutoWatchStatus.WATCHLIST,
                "transient_unknown_telemetry_grace",
                f"Telemetry unavailable ({next_streak}/{grace_limit}); monitoring privately",
                checklist,
            )
        return (
            AutoWatchStatus.HARD_INVALIDATED,
            "radar_data_unavailable" if is_transient_unavailable and not unknown_items else "unknown_telemetry_at_eviction",
            None,
            checklist,
        )

    is_recovery_family = episode.setup_label == "RECOVERY_RECLAIM_LONG"
    if not is_soft_only_checklist_failure(failed_titles, setup_label=episode.setup_label):
        fail_str = ",".join(sorted(failed_titles))
        return AutoWatchStatus.HARD_INVALIDATED, f"structural_gate_failed:{fail_str}", None, checklist

    raw_metrics = cand.get("radar_metrics")
    metrics: Mapping[str, Any] = raw_metrics if isinstance(raw_metrics, Mapping) else {}
    taker = _to_dec(metrics.get("taker_buy_sell_ratio"))
    oi_1h = _to_dec(metrics.get("oi_change_1h_pct"))
    oi_4h = _to_dec(metrics.get("oi_change_4h_pct"))
    oi_7d = _to_dec(metrics.get("oi_change_7d_pct"))
    funding_bps = _to_dec(metrics.get("funding_rate_bps")) or _to_dec(metrics.get("funding_bps"))
    vcr = _to_dec(metrics.get("volume_contraction_ratio"))

    if not is_short:
        if oi_1h is not None and oi_1h <= Decimal("-5.0"):
            return AutoWatchStatus.HARD_INVALIDATED, "acute_1h_oi_liquidation", None, checklist
        if is_recovery_family:
            if oi_4h is not None and oi_4h <= Decimal("-4.0"):
                return AutoWatchStatus.HARD_INVALIDATED, "oi_4h_collapse", None, checklist
        else:
            has_fresh_oi_inflection = bool(
                (oi_4h is not None and oi_4h >= Decimal("1.0") and taker is not None and taker >= Decimal("1.08"))
                or (oi_4h is not None and oi_4h >= Decimal("0.1") and taker is not None and taker >= Decimal("1.17"))
            )
            if oi_7d is not None and oi_7d < Decimal("-8.0") and not has_fresh_oi_inflection:
                return AutoWatchStatus.HARD_INVALIDATED, "oi_7d_collapse", None, checklist
        if funding_bps is not None and funding_bps >= Decimal("15.0"):
            return AutoWatchStatus.HARD_INVALIDATED, "funding_crowded", None, checklist
        if taker is not None and taker < Decimal("0.78"):
            return AutoWatchStatus.HARD_INVALIDATED, f"severe_seller_dump_taker_{float(taker):.2f}", None, checklist
        is_constructive_prior_volume = (
            cur_px is not None
            and cur_px >= episode.signal_price * Decimal("0.985")
            and (taker is None or taker >= Decimal("0.90"))
            and vcr is not None
            and vcr <= Decimal("2.60")
        )
        if vcr is not None and vcr > Decimal("1.75") and not is_constructive_prior_volume:
            return AutoWatchStatus.HARD_INVALIDATED, f"volume_blowoff_vcr_{float(vcr):.2f}", None, checklist
    else:
        if taker is not None and taker > Decimal("1.32"):
            return AutoWatchStatus.HARD_INVALIDATED, f"severe_short_squeeze_taker_{float(taker):.2f}", None, checklist
        if funding_bps is not None and funding_bps <= Decimal("-5.0"):
            return AutoWatchStatus.HARD_INVALIDATED, "short_funding_squeeze_risk", None, checklist

    parts: list[str] = []
    if taker is not None:
        parts.append(f"Taker {float(taker):.2f}")
    if oi_7d is not None:
        parts.append(f"7d OI {float(oi_7d):+.1f}%")
    if funding_bps is not None:
        parts.append(f"Fund {float(funding_bps):+.1f}bps")
    summary = " · ".join(parts) if parts else failed_items[0]["detail"][:80]
    return AutoWatchStatus.WATCHLIST, reason, f"Soft flow dip ({summary})", checklist


def _is_valid_live_quote(
    *,
    live_price: Decimal | None,
    live_observed_at: datetime | None,
    episode: AutoWatchEpisode,
    ref_now: datetime,
) -> bool:
    if live_price is None or not live_price.is_finite() or live_price <= 0:
        return False
    if live_observed_at is None or live_observed_at.tzinfo is None:
        return False
    obs = live_observed_at.astimezone(UTC)
    if obs < episode.published_at:
        return False
    if obs > episode.expires_at:
        return False
    age = (ref_now - obs).total_seconds()
    return 0.0 <= age <= 300.0


def _resample_1h_to_4h_closes(closed_1h: Sequence[Candle]) -> list[Decimal]:
    """Aggregate contiguous complete 4-hour UTC buckets from closed 1H candles into 4H closes."""
    buckets: dict[datetime, list[Candle]] = {}
    for c in closed_1h:
        ts = c.opened_at.astimezone(UTC)
        key = ts.replace(hour=(ts.hour // 4) * 4, minute=0, second=0, microsecond=0)
        buckets.setdefault(key, []).append(c)
    closes_4h: list[Decimal] = []
    for bucket_start in sorted(buckets):
        grp = sorted(buckets[bucket_start], key=lambda x: x.opened_at)
        if len(grp) == 4:
            closes_4h.append(grp[-1].close)
    return closes_4h


def _check_watchlist_structural_invalidation(
    episode: AutoWatchEpisode,
    *,
    all_closed_1h: Sequence[Candle],
    post_bars: Sequence[Candle],
    effective_price: Decimal,
    breakout_touched: bool,
    retest_touched: bool = False,
    all_closed_4h: Sequence[Candle] = (),
    now: datetime | None = None,
    peak_mfe_pct: Decimal | None = None,
    emerging_monitoring: bool = False,
) -> tuple[str | None, tuple[dict[str, Any], ...]]:
    """ALFA v3.7 Watchlist live structural guard: evict broken 4H EMA50 bases, failed breakouts, and bleeding dead coils."""
    if (
        episode.status is not AutoWatchStatus.WATCHLIST
        or episode.direction.lower() == "short"
        or effective_price <= Decimal("0")
    ):
        return None, episode.checklist

    # ALFA v3.7 (P1-2): Prefer true 200-bar 4H candles (eliminating 55-bar EMA50 warmup bias);
    # fall back to 1H->4H UTC resampling only when explicit 4H candles are not supplied.
    monitoring_checklist = episode.checklist
    if episode.setup_label != "RECOVERY_RECLAIM_LONG":
        closes_4h: list[Decimal] = []
        if len(all_closed_4h) >= 50:
            closes_4h = [c.close for c in all_closed_4h]
        elif len(all_closed_1h) >= 200:
            closes_4h = _resample_1h_to_4h_closes(all_closed_1h)
        if len(closes_4h) >= 50:
            ema50_4h = ema(closes_4h, 50)[-1]
            if ema50_4h > Decimal("0"):
                # ALFA v3.8.1 (Phase 2): Share family-aware Trend Baseline contract with
                # `radar_lifecycle.py` so a below-EMA50 emerging/squeeze setup holding its
                # frozen base shelf is never killed at an unchanged price on soft demotion.
                tb_live = evaluate_long_trend_baseline(
                    setup_label=episode.setup_label,
                    current_price=effective_price,
                    ema50_4h=ema50_4h,
                    discovery_price=episode.signal_price,
                    stop_price=episode.stop_price,
                    ema_tolerance=Decimal("0.985"),
                )
                tb_close = evaluate_long_trend_baseline(
                    setup_label=episode.setup_label,
                    current_price=closes_4h[-1],
                    ema50_4h=ema50_4h,
                    discovery_price=episode.signal_price,
                    stop_price=episode.stop_price,
                    ema_tolerance=Decimal("0.985"),
                )
                if not tb_live.passed and not tb_close.passed:
                    fail_detail = (
                        f"Lost emerging base shelf (${float(tb_live.base_floor):.4f} | 4H EMA50 ${float(ema50_4h):.4f}) — Watchlist invalidated"
                        if tb_live.is_sub_ema50_base and tb_live.base_floor is not None
                        else f"Lost 4H EMA50 (${float(ema50_4h):.4f}) — Watchlist invalidated"
                    )
                    updated_chk = tuple(
                        (
                            {
                                **item,
                                "passed": False,
                                "status": "failed",
                                "detail": fail_detail,
                            }
                            if item.get("title") == "Trend Baseline"
                            else item
                        )
                        for item in episode.checklist
                    )
                    age_hours = (
                        (now - episode.published_at).total_seconds() / 3600
                        if now is not None
                        else -1
                    )
                    bounded_recovery = (
                        emerging_monitoring
                        and episode.setup_label == "MOMENTUM_EMERGING_LONG"
                        and 0 <= age_hours < 6
                        and episode.graduation_count == 0
                        and episode.was_promoted_to_watchlist
                        and effective_price > episode.stop_price
                        and effective_price >= episode.signal_price * Decimal("0.97")
                        and episode.val_price is not None
                        and effective_price >= episode.val_price * Decimal("0.99")
                    )
                    if not bounded_recovery:
                        return "watchlist_trend_baseline_lost", updated_chk
                    monitoring_checklist = updated_chk

    if (
        episode.trigger_price is not None
        and episode.trigger_price > Decimal("0")
        and post_bars
    ):
        peak_candidates = [episode.signal_price, *(b.high for b in post_bars)]
        if peak_mfe_pct is not None and peak_mfe_pct > Decimal("0") and episode.signal_price > Decimal("0"):
            peak_candidates.append(
                episode.signal_price * (Decimal("1") + peak_mfe_pct / Decimal("100"))
            )
        peak_high = max(peak_candidates)
        tested_breakout = breakout_touched or (peak_high >= episode.trigger_price * Decimal("0.992"))
        last_close = post_bars[-1].close
        live_rejected = (
            effective_price < episode.trigger_price
            and effective_price <= peak_high * Decimal("0.955")
            and effective_price <= episode.signal_price * Decimal("0.970")
        )
        closed_bar_rejected = (
            effective_price < episode.trigger_price
            and effective_price <= episode.signal_price * Decimal("0.985")
            and last_close < episode.trigger_price
            and last_close <= peak_high * Decimal("0.960")
            and last_close <= episode.signal_price * Decimal("0.970")
        )
        if tested_breakout and (live_rejected or closed_bar_rejected):
            return "failed_breakout_rejection", episode.checklist

    # Value Area / Deep POC structural gate (mirrors radar_lifecycle Value Acceptance
    # without evicting tight POC wiggles): requires 2 consecutive closed 1H bars AND
    # current effective_price confirmation. Verified 0/43 T1 winner loss on 14d replay.
    if (
        episode.setup_label != "RECOVERY_RECLAIM_LONG"
        and len(post_bars) >= 2
        and episode.signal_price > Decimal("0")
    ):
        c_prev2 = post_bars[-2].close
        c_prev1 = post_bars[-1].close
        val_px = episode.val_price
        poc_px = episode.poc_price
        below_poc_ok = episode.setup_label.upper() in BELOW_POC_LONG_ARCHETYPES or (
            poc_px is not None
            and poc_px > Decimal("0")
            and episode.signal_price < poc_px * Decimal("0.990")
        )
        val_hard_lost = (
            val_px is not None
            and val_px > Decimal("0")
            and c_prev2 < val_px * Decimal("0.990")
            and c_prev1 < val_px * Decimal("0.990")
            and effective_price < val_px * Decimal("0.990")
        )
        poc_deep_lost = (
            not below_poc_ok
            and poc_px is not None
            and poc_px > Decimal("0")
            and c_prev2 < poc_px * Decimal("0.975")
            and c_prev1 < poc_px * Decimal("0.975")
            and effective_price < poc_px * Decimal("0.975")
            and directional_return_pct(
                direction=episode.direction, reference_price=episode.signal_price, price=c_prev2
            ) <= Decimal("-1.5")
            and directional_return_pct(
                direction=episode.direction, reference_price=episode.signal_price, price=c_prev1
            ) <= Decimal("-1.5")
            and directional_return_pct(
                direction=episode.direction, reference_price=episode.signal_price, price=effective_price
            ) <= Decimal("-1.5")
        )
        if val_hard_lost or poc_deep_lost:
            val_detail = (
                f"Lost 30d VAL (${float(val_px):.4f}) on 2 consecutive 1H closes — Watchlist invalidated"
                if val_hard_lost and val_px is not None
                else f"Lost 30d POC (${float(poc_px):.4f}) >2.5% while underwater on 2 consecutive 1H closes — Watchlist invalidated"
                if poc_px is not None
                else "Lost Value Acceptance on 2 consecutive 1H closes — Watchlist invalidated"
            )
            updated_val_chk = tuple(
                (
                    {
                        **item,
                        "passed": False,
                        "status": "failed",
                        "detail": val_detail,
                    }
                    if item.get("title") == "Value Acceptance"
                    else item
                )
                for item in monitoring_checklist
            )
            return "watchlist_value_area_lost", updated_val_chk

    # ALFA v3.8.1 (Phase 2): Tightened Watchlist dead-coil bleeder pruning — strictly scoped
    # to UN-TRIGGERED staging coils so episodes with an observed trigger (breakout or retest
    # entry in retest-eligible modes) resolve through their stop/target/structural barriers.
    trigger_observed = (
        breakout_touched
        or episode.breakout_touched
        or (
            episode.execution_mode not in BREAKOUT_ONLY_MODES
            and (retest_touched or episode.retest_touched)
        )
    )
    if not trigger_observed and now is not None and episode.signal_price > Decimal("0"):
        age_hours = (now.astimezone(UTC) - episode.published_at.astimezone(UTC)).total_seconds() / 3600.0
        cur_ret = directional_return_pct(
            direction=episode.direction,
            reference_price=episode.signal_price,
            price=effective_price,
        )
        # Verified 0/43 T1 winner loss on 14d replay: closing the peak_mfe < 1% loophole
        # prevents broken untriggered bases from lingering until 48h after a brief early tick.
        fast_dead_bleed = age_hours >= 4.0 and cur_ret <= Decimal("-4.0")
        deep_unrecovered_bleed = (
            age_hours >= 6.0
            and cur_ret <= Decimal("-6.0")
            and (peak_mfe_pct is None or peak_mfe_pct < Decimal("3.0"))
        )
        has_2h_bars = len(post_bars) >= 2
        prev2_ret = (
            directional_return_pct(
                direction=episode.direction,
                reference_price=episode.signal_price,
                price=post_bars[-2].close,
            )
            if has_2h_bars
            else None
        )
        prev1_ret = (
            directional_return_pct(
                direction=episode.direction,
                reference_price=episode.signal_price,
                price=post_bars[-1].close,
            )
            if has_2h_bars
            else None
        )
        aged_bleed_12h = (
            age_hours >= 12.0
            and cur_ret <= Decimal("-3.0")
            and prev2_ret is not None
            and prev1_ret is not None
            and prev2_ret <= Decimal("-3.0")
            and prev1_ret <= Decimal("-3.0")
        )
        stale_bleed_18h = (
            age_hours >= 18.0
            and cur_ret <= Decimal("-1.5")
            and prev2_ret is not None
            and prev1_ret is not None
            and prev2_ret <= Decimal("-1.5")
            and prev1_ret <= Decimal("-1.5")
        )
        if fast_dead_bleed or deep_unrecovered_bleed or aged_bleed_12h or stale_bleed_18h:
            return "watchlist_dead_coil_drawdown", episode.checklist

    # Stale unbroken coil decay (>= 24h without touching breakout trigger, still bleeding
    # <= -2.5% across 2 consecutive closed 1H bars + live price): catches stalled retest
    # bleeders before 48h with 0/43 T1 winner loss and 0/6 winning-graduation loss.
    if (
        not (breakout_touched or episode.breakout_touched)
        and now is not None
        and episode.signal_price > Decimal("0")
        and len(post_bars) >= 2
    ):
        age_hours = (now.astimezone(UTC) - episode.published_at.astimezone(UTC)).total_seconds() / 3600.0
        if age_hours >= 24.0:
            cur_ret = directional_return_pct(
                direction=episode.direction,
                reference_price=episode.signal_price,
                price=effective_price,
            )
            prev2_ret = directional_return_pct(
                direction=episode.direction,
                reference_price=episode.signal_price,
                price=post_bars[-2].close,
            )
            prev1_ret = directional_return_pct(
                direction=episode.direction,
                reference_price=episode.signal_price,
                price=post_bars[-1].close,
            )
            if (
                cur_ret <= Decimal("-2.5")
                and prev2_ret <= Decimal("-2.5")
                and prev1_ret <= Decimal("-2.5")
            ):
                return "watchlist_stale_unbroken_coil", episode.checklist

    return None, monitoring_checklist


_SCAN_HARD_LONG_GATES: tuple[str, ...] = ("L1", "L3", "L4", "L5")
_SCAN_HARD_LONG_REJECTIONS: frozenset[str] = frozenset(
    {
        "below_value_area_low",
        "acute_oi_unwinding",
        "bearish_rsi_divergence_below_support",
        "bearish_macd_divergence_below_support",
    }
)
_SCAN_GATE_TO_CHECKLIST_TITLE: dict[str, str] = {
    "L1": "Trend Baseline",
    "L3": "Value Acceptance",
    "L4": "Volatility Compression",
    "L5": "Volatility Compression",
    "below_value_area_low": "Value Acceptance",
    "acute_oi_unwinding": "Smart Money Absorption",
    "bearish_rsi_divergence_below_support": "Trend Baseline",
    "bearish_macd_divergence_below_support": "Trend Baseline",
}


def extract_scan_long_gate_audit(
    decisions: Sequence[Mapping[str, Any]],
    opportunities: Sequence[Any],
) -> dict[str, dict[str, Any]]:
    """Summarize each scanned symbol's hard structural LONG gate health from a Core scan.

    Strictly zero extra exchange calls; distinguishes real structural gate breaks (`L1`,
    `L3`, `L4`, `L5`, `below_value_area_low`, `acute_oi_unwinding`, bearish divergence,
    liquidity failure) from soft `L6` dips, `L2` upside extension, `no_long_archetype`,
    and unavailable/rotated-out symbols (`selection_limit`, fetch/enrichment errors).
    """
    passed_longs: set[str] = set()
    for opp in opportunities:
        if isinstance(opp, Mapping):
            direction = str(opp.get("direction", "")).lower()
            sym = str(opp.get("symbol", "")).upper().strip()
        else:
            direction = str(getattr(getattr(opp, "direction", ""), "value", getattr(opp, "direction", ""))).lower()
            inst = getattr(opp, "instrument", None)
            sym = str(getattr(getattr(inst, "id", None), "symbol", "")).upper().strip()
        if direction == "long" and sym:
            passed_longs.add(sym)

    events_by_sym: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for dec in decisions:
        if not isinstance(dec, Mapping):
            continue
        sym = str(dec.get("symbol", "")).upper().strip()
        if sym and sym != "*":
            events_by_sym[sym].append(dec)

    audit: dict[str, dict[str, Any]] = {}
    for sym in passed_longs | set(events_by_sym):
        if sym in passed_longs:
            audit[sym] = {"status": "passed", "reasons": []}
            continue
        evs = events_by_sym.get(sym, ())
        gate_evs = [e for e in evs if e.get("stage") == "accumulation_gates"]
        enr_gates = [e for e in gate_evs if e.get("enriched") is True]
        chosen_gate = enr_gates[-1] if enr_gates else (gate_evs[-1] if gate_evs else None)
        hard_reasons: list[str] = []
        if chosen_gate is not None:
            gates_map = chosen_gate.get("gates")
            if isinstance(gates_map, Mapping):
                hard_reasons.extend(
                    g for g in _SCAN_HARD_LONG_GATES if gates_map.get(g) is False
                )
        for ev in evs:
            stage = ev.get("stage")
            reason = str(ev.get("reason", ""))
            if stage == "accumulation_rejection" and reason in _SCAN_HARD_LONG_REJECTIONS:
                if reason not in hard_reasons:
                    hard_reasons.append(reason)
            elif stage == "liquidity" and reason and reason != "eligible":
                liq_tag = f"liquidity:{reason}"
                if liq_tag not in hard_reasons:
                    hard_reasons.append(liq_tag)
        if hard_reasons:
            audit[sym] = {"status": "hard_gate_failed", "reasons": hard_reasons}
            continue
        is_unavailable = any(
            (e.get("stage") == "selection" and e.get("reason") == "selection_limit")
            or (e.get("stage") == "stage1" and e.get("reason") == "fetch_or_evaluation_failure")
            or (
                e.get("stage") == "stage2"
                and e.get("reason")
                in (
                    "derivatives_unavailable",
                    "enrichment_inputs_unavailable",
                    "derivatives_stale_or_degraded",
                    "enrichment_failed",
                )
            )
            for e in evs
        )
        if is_unavailable:
            audit[sym] = {"status": "unavailable", "reasons": []}
        else:
            audit[sym] = {"status": "soft_or_neutral", "reasons": []}
    return audit


def closed_watchlist_candle_grid(
    candles: Sequence[Candle], step: timedelta, cutoff: datetime,
) -> dict[datetime, Candle]:
    """Use timestamped closed candles with Binance's inclusive or exact close convention."""
    grid: dict[datetime, Candle] = {}
    conflicts: set[datetime] = set()
    for bar in candles:
        if bar.opened_at.utcoffset() is None or bar.closed_at.utcoffset() is None:
            continue
        opened = bar.opened_at.astimezone(UTC)
        end = opened + step
        if (
            not bar.closed
            or opened.timestamp() % step.total_seconds()
            or end > cutoff
            or bar.closed_at not in (end, end - timedelta(milliseconds=1))
            or not all(p.is_finite() and p > 0 for p in (bar.open, bar.high, bar.low, bar.close))
            or not bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
        ):
            continue
        if opened in grid and grid[opened] != bar:
            conflicts.add(opened)
        grid[opened] = bar
    return {opened: bar for opened, bar in grid.items() if opened not in conflicts}


def _barrier_free(bar: Candle, episode: AutoWatchEpisode) -> bool:
    low, high = sorted((episode.stop_price, episode.target_1))
    return low < bar.low <= bar.high < high


def _episode_candle_evidence(
    episode: AutoWatchEpisode,
    hourly: Mapping[datetime, Candle],
    minutes: Mapping[datetime, Candle],
    cutoff: datetime,
) -> list[tuple[datetime, datetime, Candle | None]]:
    """Build non-overlapping evidence. A spanning candle can prove absence only."""
    minute = timedelta(minutes=1)
    hour = timedelta(hours=1)
    published = episode.published_at.astimezone(UTC)
    start = published.replace(minute=0, second=0, microsecond=0)
    evidence: list[tuple[datetime, datetime, Candle | None]] = []
    while start < cutoff:
        end = start + hour
        bar = hourly.get(start)
        if bar is not None and start >= published and end <= cutoff:
            evidence.append((start, end, bar))
        else:
            fallback = bar is not None and _barrier_free(bar, episode)
            opened = max(start, published.replace(second=0, microsecond=0))
            while opened + minute <= min(end, cutoff):
                closed = opened + minute
                small = minutes.get(opened)
                if small is not None and opened >= published:
                    evidence.append((opened, closed, small))
                elif _barrier_free(small, episode) if small is not None else fallback:
                    evidence.append((max(opened, published), closed, None))
                opened = closed
        start = end
    return evidence


def evaluate_auto_watch_episode(
    episode: AutoWatchEpisode,
    *,
    candles: Sequence[Candle],
    live_price: Decimal | None,
    now: datetime,
    live_observed_at: datetime | None = None,
    candles_4h: Sequence[Candle] = (),
    emerging_monitoring: bool = False,
    subhour_candles: Sequence[Candle] = (),
) -> AutoWatchEpisode:
    """Advance an ON_RADAR or WATCHLIST episode against post-publication candles and live price."""
    if episode.is_resolved:
        return episode

    ref_now = now.astimezone(UTC)
    is_short = episode.direction.lower() == "short"
    is_breakout_only = episode.execution_mode in BREAKOUT_ONLY_MODES

    has_obs = episode.has_observations
    peak_mfe = episode.peak_mfe_pct
    peak_mfe_at = episode.peak_mfe_at
    worst_mae = episode.worst_mae_pct
    worst_mae_at = episode.worst_mae_at
    retest_touched = episode.retest_touched
    breakout_touched = episode.breakout_touched
    last_obs_price = episode.last_observed_price

    cutoff = min(ref_now, episode.expires_at)
    hour = timedelta(hours=1)
    hourly_grid = closed_watchlist_candle_grid(candles, hour, cutoff)
    evidence = _episode_candle_evidence(
        episode, hourly_grid, closed_watchlist_candle_grid(subhour_candles, timedelta(minutes=1), cutoff), cutoff,
    )
    post_bars = [
        bar for opened, bar in sorted(hourly_grid.items()) if opened >= episode.published_at
    ]

    def structural_history(bars: Sequence[Candle]) -> list[Candle]:
        return sorted(
            (c for c in bars if c.closed and c.closed_at <= cutoff and c.high > 0 and c.low > 0 and c.close > 0),
            key=lambda c: c.opened_at,
        )

    all_closed_1h = structural_history(candles)
    all_closed_4h = structural_history(candles_4h)
    gaps = 0
    expected_open = episode.published_at
    last_bar_close: Decimal | None = None
    last_bar_closed_at: datetime | None = None
    for bar_open, covered_until, bar in evidence:
        if bar_open > expected_open:
            gaps += 1
        expected_open = covered_until
        if bar is None:
            continue
        bar_close_at = bar.closed_at.astimezone(UTC)

        has_obs = True
        last_bar_close = bar.close
        last_bar_closed_at = bar_close_at
        last_obs_price = bar.close

        fav_price = bar.low if is_short else bar.high
        adv_price = bar.high if is_short else bar.low
        bar_mfe = directional_return_pct(
            direction=episode.direction,
            reference_price=episode.signal_price,
            price=fav_price,
        )
        bar_mae = directional_return_pct(
            direction=episode.direction,
            reference_price=episode.signal_price,
            price=adv_price,
        )
        if peak_mfe is None or bar_mfe > peak_mfe:
            peak_mfe = bar_mfe
            peak_mfe_at = bar_close_at
        if worst_mae is None or bar_mae < worst_mae:
            worst_mae = bar_mae
            worst_mae_at = bar_close_at

        if not is_short:
            if not is_breakout_only and bar.low <= episode.entry_price:
                retest_touched = True
            if episode.trigger_price is not None and bar.high >= episode.trigger_price:
                breakout_touched = True
            stop_hit = bar.low <= episode.stop_price
            target_hit = bar.high >= episode.target_1
        else:
            if not is_breakout_only and bar.high >= episode.entry_price:
                retest_touched = True
            if episode.trigger_price is not None and bar.low <= episode.trigger_price:
                breakout_touched = True
            stop_hit = bar.high >= episode.stop_price
            target_hit = bar.low <= episode.target_1

        if stop_hit:
            ret = directional_return_pct(
                direction=episode.direction,
                reference_price=episode.signal_price,
                price=episode.stop_price,
            )
            certified = gaps == 0
            final_mae = ret if worst_mae is None else min(worst_mae, ret)
            return replace(
                episode,
                status=AutoWatchStatus.STOP_BREACHED,
                last_price=episode.stop_price,
                last_observed_price=episode.stop_price,
                last_checked_at=ref_now,
                current_return_pct=ret,
                peak_mfe_pct=peak_mfe,
                peak_mfe_at=peak_mfe_at,
                worst_mae_pct=final_mae,
                worst_mae_at=bar_close_at if (worst_mae is None or ret < worst_mae) else worst_mae_at,
                retest_touched=retest_touched,
                breakout_touched=breakout_touched,
                has_observations=True,
                coverage_complete=certified,
                coverage_gaps=gaps,
                barrier_order_certified=certified,
                endpoint_observed_at=bar_close_at,
                measurement_status="measured" if certified else "uncertified_gap",
                resolved_at=bar_close_at,
                resolved_price=episode.stop_price,
                resolved_return_pct=ret,
                resolution_reason=(
                    "stop_and_target_same_bar_conservative_stop"
                    if target_hit
                    else "invalidation_stop_breached"
                ),
            )

        if target_hit:
            ret = directional_return_pct(
                direction=episode.direction,
                reference_price=episode.signal_price,
                price=episode.target_1,
            )
            certified = gaps == 0
            final_mfe = ret if peak_mfe is None else max(peak_mfe, ret)
            return replace(
                episode,
                status=AutoWatchStatus.TARGET_REACHED,
                last_price=episode.target_1,
                last_observed_price=episode.target_1,
                last_checked_at=ref_now,
                current_return_pct=ret,
                peak_mfe_pct=final_mfe,
                peak_mfe_at=bar_close_at if (peak_mfe is None or ret > peak_mfe) else peak_mfe_at,
                worst_mae_pct=worst_mae,
                worst_mae_at=worst_mae_at,
                retest_touched=retest_touched,
                breakout_touched=breakout_touched,
                has_observations=True,
                coverage_complete=certified,
                coverage_gaps=gaps,
                barrier_order_certified=certified,
                endpoint_observed_at=bar_close_at,
                measurement_status="measured" if certified else "uncertified_gap",
                resolved_at=bar_close_at,
                resolved_price=episode.target_1,
                resolved_return_pct=ret,
                resolution_reason="target_1_reached",
            )

    # Check 48-hour expiry boundary strictly — never fabricate an endpoint from a stale bar!
    if ref_now >= episode.expires_at:
        endpoint_px: Decimal | None = None
        endpoint_at: datetime | None = None
        # Only accept a bar that actually closes at/within 60s of the 48h boundary
        if (
            last_bar_close is not None
            and last_bar_closed_at is not None
            and timedelta(0) <= episode.expires_at - last_bar_closed_at <= timedelta(seconds=120)
        ):
            endpoint_px = last_bar_close
            endpoint_at = last_bar_closed_at
        elif _is_valid_live_quote(
            live_price=live_price,
            live_observed_at=live_observed_at,
            episode=episode,
            ref_now=ref_now,
        ) and live_observed_at is not None and abs(
            (episode.expires_at - live_observed_at.astimezone(UTC)).total_seconds()
        ) <= 120:
            endpoint_px = live_price
            endpoint_at = live_observed_at.astimezone(UTC)

        if expected_open < episode.expires_at:
            gaps += 1
        full_coverage = bool(evidence) and gaps == 0 and endpoint_px is not None
        if endpoint_px is not None:
            ret = directional_return_pct(
                direction=episode.direction,
                reference_price=episode.signal_price,
                price=endpoint_px,
            )
            has_obs = True
            last_obs_price = endpoint_px
            if peak_mfe is None or ret > peak_mfe:
                peak_mfe = ret
                peak_mfe_at = endpoint_at
            if worst_mae is None or ret < worst_mae:
                worst_mae = ret
                worst_mae_at = endpoint_at
            return replace(
                episode,
                status=AutoWatchStatus.EXPIRED_48H,
                last_price=endpoint_px,
                last_observed_price=endpoint_px,
                last_checked_at=ref_now,
                current_return_pct=ret,
                peak_mfe_pct=peak_mfe,
                peak_mfe_at=peak_mfe_at,
                worst_mae_pct=worst_mae,
                worst_mae_at=worst_mae_at,
                retest_touched=retest_touched,
                breakout_touched=breakout_touched,
                has_observations=True,
                coverage_complete=full_coverage,
                coverage_gaps=gaps,
                barrier_order_certified=full_coverage,
                endpoint_observed_at=endpoint_at,
                measurement_status="measured" if full_coverage else "partial_endpoint_only",
                resolved_at=episode.expires_at,
                resolved_price=endpoint_px,
                resolved_return_pct=ret,
                resolution_reason="window_48h_elapsed",
            )

        # Missing 48h endpoint observation -> preserve NULL return (never fabricate from stale T+1h candle!)
        return replace(
            episode,
            status=AutoWatchStatus.EXPIRED_48H,
            last_price=last_obs_price if last_obs_price is not None else episode.signal_price,
            last_observed_price=last_obs_price,
            last_checked_at=ref_now,
            current_return_pct=None,
            peak_mfe_pct=peak_mfe if has_obs else None,
            peak_mfe_at=peak_mfe_at if has_obs else None,
            worst_mae_pct=worst_mae if has_obs else None,
            worst_mae_at=worst_mae_at if has_obs else None,
            retest_touched=retest_touched,
            breakout_touched=breakout_touched,
            has_observations=has_obs,
            coverage_complete=False,
            coverage_gaps=gaps,
            barrier_order_certified=False,
            endpoint_observed_at=None,
            measurement_status="missing_endpoint",
            resolved_at=episode.expires_at,
            resolved_price=None,
            resolved_return_pct=None,
            resolution_reason="window_48h_elapsed_missing_endpoint",
        )

    # Still within 48h window: only apply live_price when live_observed_at is fresh & in-window
    live_valid = _is_valid_live_quote(
        live_price=live_price,
        live_observed_at=live_observed_at,
        episode=episode,
        ref_now=ref_now,
    )
    if live_valid and live_price is not None and live_observed_at is not None:
        obs_at = live_observed_at.astimezone(UTC)
        has_obs = True
        last_obs_price = live_price
        live_ret = directional_return_pct(
            direction=episode.direction,
            reference_price=episode.signal_price,
            price=live_price,
        )
        if peak_mfe is None or live_ret > peak_mfe:
            peak_mfe = live_ret
            peak_mfe_at = obs_at
        if worst_mae is None or live_ret < worst_mae:
            worst_mae = live_ret
            worst_mae_at = obs_at

        if not is_short:
            if not is_breakout_only and live_price <= episode.entry_price:
                retest_touched = True
            if episode.trigger_price is not None and live_price >= episode.trigger_price:
                breakout_touched = True
            live_stop_hit = live_price <= episode.stop_price
            live_target_hit = live_price >= episode.target_1
        else:
            if not is_breakout_only and live_price >= episode.entry_price:
                retest_touched = True
            if episode.trigger_price is not None and live_price <= episode.trigger_price:
                breakout_touched = True
            live_stop_hit = live_price >= episode.stop_price
            live_target_hit = live_price <= episode.target_1

        if expected_open < obs_at:
            gaps += 1
        certified = gaps == 0

        if live_stop_hit:
            return replace(
                episode,
                status=AutoWatchStatus.STOP_BREACHED,
                last_price=live_price,
                last_observed_price=live_price,
                last_checked_at=ref_now,
                current_return_pct=live_ret,
                peak_mfe_pct=peak_mfe,
                peak_mfe_at=peak_mfe_at,
                worst_mae_pct=worst_mae,
                worst_mae_at=worst_mae_at,
                retest_touched=retest_touched,
                breakout_touched=breakout_touched,
                has_observations=True,
                coverage_complete=certified,
                coverage_gaps=gaps,
                barrier_order_certified=certified,
                endpoint_observed_at=obs_at,
                measurement_status="measured" if certified else "uncertified_gap",
                resolved_at=obs_at,
                resolved_price=live_price,
                resolved_return_pct=live_ret,
                resolution_reason="live_invalidation_stop_breached",
            )

        if live_target_hit:
            return replace(
                episode,
                status=AutoWatchStatus.TARGET_REACHED,
                last_price=live_price,
                last_observed_price=live_price,
                last_checked_at=ref_now,
                current_return_pct=live_ret,
                peak_mfe_pct=peak_mfe,
                peak_mfe_at=peak_mfe_at,
                worst_mae_pct=worst_mae,
                worst_mae_at=worst_mae_at,
                retest_touched=retest_touched,
                breakout_touched=breakout_touched,
                has_observations=True,
                coverage_complete=certified,
                coverage_gaps=gaps,
                barrier_order_certified=certified,
                endpoint_observed_at=obs_at,
                measurement_status="measured" if certified else "uncertified_gap",
                resolved_at=obs_at,
                resolved_price=live_price,
                resolved_return_pct=live_ret,
                resolution_reason="live_target_1_reached",
            )

        inv_reason, inv_chk = _check_watchlist_structural_invalidation(
            episode,
            all_closed_1h=all_closed_1h,
            post_bars=post_bars,
            effective_price=live_price,
            breakout_touched=breakout_touched,
            retest_touched=retest_touched,
            all_closed_4h=all_closed_4h,
            now=ref_now,
            peak_mfe_pct=peak_mfe,
            emerging_monitoring=emerging_monitoring,
        )
        if inv_reason is None and inv_chk != episode.checklist:
            episode = replace(episode, checklist=inv_chk, radar_status_label="REQUALIFICATION WATCH — NOT RADAR")
        if inv_reason is not None:
            return replace(
                episode,
                status=AutoWatchStatus.HARD_INVALIDATED,
                radar_status_label="HARD INVALIDATED",
                eviction_reason=inv_reason,
                checklist=inv_chk,
                last_price=live_price,
                last_observed_price=live_price,
                last_checked_at=ref_now,
                current_return_pct=live_ret,
                peak_mfe_pct=peak_mfe,
                peak_mfe_at=peak_mfe_at,
                worst_mae_pct=worst_mae,
                worst_mae_at=worst_mae_at,
                retest_touched=retest_touched,
                breakout_touched=breakout_touched,
                has_observations=True,
                coverage_complete=certified,
                coverage_gaps=gaps,
                endpoint_observed_at=obs_at,
                measurement_status="invalidation_mark",
                resolved_at=obs_at,
                resolved_price=live_price,
                resolved_return_pct=live_ret,
                resolution_reason=inv_reason,
            )

        return replace(
            episode,
            last_price=live_price,
            last_observed_price=live_price,
            last_checked_at=ref_now,
            current_return_pct=live_ret,
            peak_mfe_pct=peak_mfe,
            peak_mfe_at=peak_mfe_at,
            worst_mae_pct=worst_mae,
            worst_mae_at=worst_mae_at,
            retest_touched=retest_touched,
            breakout_touched=breakout_touched,
            has_observations=True,
            coverage_complete=certified,
            coverage_gaps=gaps,
            measurement_status="tracking",
            unknown_telemetry_streak=0,
        )

    # No valid live quote: update only from observed post-publication candles if present
    cur_ret = (
        directional_return_pct(
            direction=episode.direction,
            reference_price=episode.signal_price,
            price=last_obs_price,
        )
        if has_obs and last_obs_price is not None and last_obs_price > 0
        else None
    )
    if has_obs and last_obs_price is not None and last_obs_price > 0:
        inv_reason, inv_chk = _check_watchlist_structural_invalidation(
            episode,
            all_closed_1h=all_closed_1h,
            post_bars=post_bars,
            effective_price=last_obs_price,
            breakout_touched=breakout_touched,
            retest_touched=retest_touched,
            all_closed_4h=all_closed_4h,
            now=ref_now,
            peak_mfe_pct=peak_mfe,
            emerging_monitoring=emerging_monitoring,
        )
        if inv_reason is None and inv_chk != episode.checklist:
            episode = replace(episode, checklist=inv_chk, radar_status_label="REQUALIFICATION WATCH — NOT RADAR")
        if inv_reason is not None:
            return replace(
                episode,
                status=AutoWatchStatus.HARD_INVALIDATED,
                radar_status_label="HARD INVALIDATED",
                eviction_reason=inv_reason,
                checklist=inv_chk,
                last_price=last_obs_price,
                last_observed_price=last_obs_price,
                last_checked_at=ref_now,
                current_return_pct=cur_ret,
                peak_mfe_pct=peak_mfe,
                peak_mfe_at=peak_mfe_at,
                worst_mae_pct=worst_mae,
                worst_mae_at=worst_mae_at,
                retest_touched=retest_touched,
                breakout_touched=breakout_touched,
                has_observations=True,
                coverage_complete=bool(post_bars) and gaps == 0,
                coverage_gaps=gaps,
                endpoint_observed_at=last_bar_closed_at,
                measurement_status="invalidation_mark",
                resolved_at=last_bar_closed_at or ref_now,
                resolved_price=last_obs_price,
                resolved_return_pct=cur_ret,
                resolution_reason=inv_reason,
            )
    return replace(
        episode,
        last_price=last_obs_price if last_obs_price is not None else episode.signal_price,
        last_observed_price=last_obs_price,
        last_checked_at=ref_now,
        current_return_pct=cur_ret,
        peak_mfe_pct=peak_mfe if has_obs else None,
        peak_mfe_at=peak_mfe_at if has_obs else None,
        worst_mae_pct=worst_mae if has_obs else None,
        worst_mae_at=worst_mae_at if has_obs else None,
        retest_touched=retest_touched,
        breakout_touched=breakout_touched,
        has_observations=has_obs,
        coverage_complete=bool(post_bars) and gaps == 0,
        coverage_gaps=gaps,
        measurement_status="tracking" if has_obs else "pending",
    )


def update_post_t1_continuation(
    episode: AutoWatchEpisode,
    *,
    candles: Sequence[Candle],
    live_price: Decimal | None,
    now: datetime,
    live_observed_at: datetime | None = None,
) -> AutoWatchEpisode:
    """Update read-only post-T1 continuation telemetry without altering resolution or early-capture metrics.

    Strictly uses candles whose `opened_at >= episode.resolved_at` (never candles spanning T1)
    and live quotes observed at or after `episode.resolved_at`. Keeps missing coverage explicit.
    """
    if episode.status is not AutoWatchStatus.TARGET_REACHED or episode.resolved_at is None:
        return episode
    ref_now = now.astimezone(UTC)
    if ref_now > episode.expires_at + timedelta(hours=1):
        return episode
    if episode.signal_price <= Decimal("0"):
        return episode

    is_short = episode.direction.lower() == "short"
    existing = dict(episode.post_t1_continuation or {})
    best_px = _to_dec(existing.get("max_price")) or episode.resolved_price or episode.target_1
    t2_reached = bool(existing.get("t2_reached", False))
    t2_at: str | None = existing.get("t2_reached_at")
    t3_reached = bool(existing.get("t3_reached", False))
    t3_at: str | None = existing.get("t3_reached_at")
    had_prior_obs = existing.get("coverage_status") == "observed"
    new_obs_count = 0

    def _absorb(px: Decimal, at_dt: datetime) -> None:
        nonlocal best_px, t2_reached, t2_at, t3_reached, t3_at, new_obs_count
        if not px.is_finite() or px <= Decimal("0"):
            return
        new_obs_count += 1
        if (is_short and px < best_px) or (not is_short and px > best_px):
            best_px = px
        if episode.target_2 is not None and not t2_reached:
            if (is_short and px <= episode.target_2) or (not is_short and px >= episode.target_2):
                t2_reached = True
                t2_at = at_dt.astimezone(UTC).isoformat()
        if episode.target_3 is not None and not t3_reached:
            if (is_short and px <= episode.target_3) or (not is_short and px >= episode.target_3):
                t3_reached = True
                t3_at = at_dt.astimezone(UTC).isoformat()

    # Strictly post-T1 closed candles only (`opened_at >= resolved_at`): never credit a spanning bar!
    for c in sorted(
        (
            b
            for b in candles
            if b.closed
            and b.opened_at >= episode.resolved_at
            and b.closed_at <= min(ref_now, episode.expires_at)
        ),
        key=lambda b: b.closed_at,
    ):
        _absorb(c.low if is_short else c.high, c.closed_at)

    live_at = (live_observed_at or ref_now).astimezone(UTC)
    if (
        live_price is not None
        and live_price.is_finite()
        and live_price > Decimal("0")
        and episode.resolved_at <= live_at <= episode.expires_at
    ):
        _absorb(live_price, live_at)

    has_post_obs = had_prior_obs or new_obs_count > 0
    max_ret = directional_return_pct(
        direction=episode.direction,
        reference_price=episode.signal_price,
        price=best_px,
    )
    payload = {
        "coverage_status": "observed" if has_post_obs else "missing_post_t1_observations",
        "max_price": str(best_px),
        "max_return_from_signal_pct": float(max_ret),
        "t2_reached": t2_reached,
        "t2_reached_at": t2_at,
        "t3_reached": t3_reached,
        "t3_reached_at": t3_at,
        "observed_through": min(ref_now, episode.expires_at).isoformat() if has_post_obs else None,
        "semantics": "Strictly post-T1 continuation telemetry only; never alters early-capture or T1 resolution metrics.",
    }
    return replace(episode, post_t1_continuation=payload)


def grade_invalidation_followthrough(
    episode: AutoWatchEpisode, candles: Sequence[Candle], *, now: datetime,
) -> dict[str, Any] | None:
    """Replay the original signal bracket on whole closed 15m candles."""
    resolved_at = episode.resolved_at
    if not episode.tracks_invalidation_followthrough or resolved_at is None or now < episode.expires_at:
        return None
    if episode.direction.lower() not in ("long", "short"):
        return None
    short = episode.direction.lower() == "short"
    entry, stop, target = episode.signal_price, episode.stop_price, episode.target_1
    if not all(p.is_finite() and p > 0 for p in (entry, stop, target)):
        return None
    if not (target < entry < stop if short else stop < entry < target):
        return None

    interval = timedelta(minutes=15)
    end = episode.expires_at
    first = episode.published_at
    aligned = first.replace(minute=first.minute // 15 * 15, second=0, microsecond=0)
    expected = aligned if aligned == first else aligned + interval
    bars = sorted((b for b in candles if b.closed and expected <= b.opened_at < end), key=lambda b: b.opened_at)
    last: Candle | None = None
    for index, bar in enumerate(bars):
        if index + 1 < len(bars) and bars[index + 1].opened_at == bar.opened_at:
            return None
        if expected + interval > end:
            break
        if bar.opened_at != expected or not expected + interval - timedelta(seconds=1) <= bar.closed_at <= expected + interval:
            return None
        if not all(p.is_finite() and p > 0 for p in (bar.open, bar.high, bar.low, bar.close)):
            return None
        if not bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high:
            return None
        last = bar
        expected += interval
        stop_hit = bar.high >= stop if short else bar.low <= stop
        target_hit = bar.low <= target if short else bar.high >= target
        if stop_hit or target_hit:
            relation = (
                "before_invalidation" if expected <= resolved_at else
                "after_invalidation" if bar.opened_at >= resolved_at else "same_candle"
            )
            return {
                "outcome": "stop_first" if stop_hit else "target_first",
                "observed_at": bar.closed_at.isoformat(),
                "relation_to_invalidation": relation,
                "same_candle_stop_and_target": stop_hit and target_hit,
                "return_pct": float(directional_return_pct(
                    direction=episode.direction, reference_price=entry, price=stop if stop_hit else target,
                )),
            }
    if last is None or expected + interval <= end:
        return None
    return {
        "outcome": "window_close",
        "observed_at": last.closed_at.isoformat(),
        "return_pct": float(directional_return_pct(
            direction=episode.direction, reference_price=entry, price=last.close,
        )),
    }


def _stats_for_group(items: Sequence[AutoWatchEpisode]) -> dict[str, Any]:
    total = len(items)
    on_radar = [e for e in items if e.status is AutoWatchStatus.ON_RADAR]
    watchlist = [e for e in items if e.status is AutoWatchStatus.WATCHLIST]
    resolved = [e for e in items if e.is_resolved]
    staging_cancelled_untriggered = sum(1 for e in resolved if e.is_untriggered_watchlist_cancellation)
    measured_resolved = [
        e for e in resolved if e.is_measured_outcome and not e.is_untriggered_watchlist_cancellation
    ]
    unknown_outcomes = max(0, len(resolved) - len(measured_resolved) - staging_cancelled_untriggered)
    legacy_unverified = sum(1 for e in items if e.measurement_status == "legacy_unverified")
    uncertified_barriers = sum(
        1
        for e in resolved
        if e.status in (AutoWatchStatus.TARGET_REACHED, AutoWatchStatus.STOP_BREACHED)
        and not e.barrier_order_certified
        and not e.is_untriggered_watchlist_cancellation
    )

    t1_hits = [e for e in measured_resolved if e.status is AutoWatchStatus.TARGET_REACHED]
    stops = [e for e in measured_resolved if e.status is AutoWatchStatus.STOP_BREACHED]
    expired = [
        e for e in resolved if e.status is AutoWatchStatus.EXPIRED_48H and not e.is_untriggered_watchlist_cancellation
    ]
    hard_inv = [
        e for e in resolved if e.status is AutoWatchStatus.HARD_INVALIDATED and not e.is_untriggered_watchlist_cancellation
    ]
    invalidation_counts: dict[str, int] = defaultdict(int)
    for episode in hard_inv:
        invalidation_counts[episode.invalidation_category or "other"] += 1

    resolved_returns = [
        float(e.resolved_return_pct)
        for e in measured_resolved
        if e.resolved_return_pct is not None
    ]
    measured_positive = sum(1 for r in resolved_returns if r > 0)
    all_returns: list[float] = []
    for e in items:
        if e.measurement_status == "legacy_unverified" or e.is_untriggered_watchlist_cancellation:
            continue
        if e.is_resolved:
            if e.is_measured_outcome and e.resolved_return_pct is not None:
                all_returns.append(float(e.resolved_return_pct))
        elif e.has_observations and e.current_return_pct is not None:
            all_returns.append(float(e.current_return_pct))

    observed_extrema = [
        e
        for e in items
        if e.has_observations
        and e.measurement_status != "legacy_unverified"
        and e.peak_mfe_pct is not None
        and e.worst_mae_pct is not None
    ]
    mfes = [float(e.peak_mfe_pct) for e in observed_extrema if e.peak_mfe_pct is not None]
    maes = [float(e.worst_mae_pct) for e in observed_extrema if e.worst_mae_pct is not None]
    complete_cov = sum(1 for e in items if e.coverage_complete)
    decisive = len(t1_hits) + len(stops)

    return {
        "total": total,
        "on_radar": len(on_radar),
        "watchlist": len(watchlist),
        "active": len(watchlist),
        "resolved": len(resolved),
        "measured_resolved": len(measured_resolved),
        "measured_positive": measured_positive,
        "unknown_outcome_count": unknown_outcomes,
        "observed_extrema_count": len(observed_extrema),
        "complete_coverage_count": complete_cov,
        "uncertified_barrier_count": uncertified_barriers,
        "legacy_unverified_count": legacy_unverified,
        "target_reached": len(t1_hits),
        "stop_breached": len(stops),
        "expired_48h": len(expired),
        "hard_invalidated": len(hard_inv),
        "staging_cancelled_untriggered": staging_cancelled_untriggered,
        "hard_invalidation_counts": dict(invalidation_counts),
        "invalidation_followthrough_count": sum(e.invalidation_followthrough is not None for e in hard_inv),
        "target_hit_rate_pct": (
            round(len(t1_hits) / len(measured_resolved) * 100, 1) if measured_resolved else None
        ),
        "stop_rate_pct": (
            round(len(stops) / len(measured_resolved) * 100, 1) if measured_resolved else None
        ),
        "decisive_t1_vs_stop_pct": (
            round(len(t1_hits) / decisive * 100, 1) if decisive else None
        ),
        "resolved_positive_rate_pct": (
            round(measured_positive / len(resolved_returns) * 100, 1)
            if resolved_returns
            else None
        ),
        "all_positive_rate_pct": (
            round(sum(1 for r in all_returns if r > 0) / len(all_returns) * 100, 1)
            if all_returns
            else None
        ),
        "avg_return_pct": round(statistics.mean(all_returns), 2) if all_returns else None,
        "median_return_pct": round(statistics.median(all_returns), 2) if all_returns else None,
        "avg_resolved_return_pct": (
            round(statistics.mean(resolved_returns), 2) if resolved_returns else None
        ),
        "avg_peak_mfe_pct": round(statistics.mean(mfes), 2) if mfes else None,
        "median_peak_mfe_pct": round(statistics.median(mfes), 2) if mfes else None,
        "avg_worst_mae_pct": round(statistics.mean(maes), 2) if maes else None,
        "retest_touch_rate_pct": (
            round(sum(1 for e in items if e.retest_touched) / total * 100, 1) if total else None
        ),
        "breakout_touch_rate_pct": (
            round(sum(1 for e in items if e.breakout_touched) / total * 100, 1) if total else None
        ),
    }


def compute_performance_summary(episodes: Sequence[AutoWatchEpisode]) -> dict[str, Any]:
    """Compute overall, daily, archetype, and Radar-vs-Promoted-Watchlist performance metrics."""
    overall = _stats_for_group(episodes)
    stayed_on_radar = [e for e in episodes if not e.was_promoted_to_watchlist]
    promoted_watchlist = [e for e in episodes if e.was_promoted_to_watchlist]

    by_day: dict[str, list[AutoWatchEpisode]] = defaultdict(list)
    by_arch: dict[str, list[AutoWatchEpisode]] = defaultdict(list)
    for ep in episodes:
        by_day[ep.published_at.strftime("%Y-%m-%d")].append(ep)
        by_arch[ep.setup_label].append(ep)

    daily_breakdown = [
        {"date": day, **_stats_for_group(group)}
        for day, group in sorted(by_day.items(), reverse=True)
    ]
    archetype_breakdown = [
        {"setup_label": label, **_stats_for_group(group)}
        for label, group in sorted(by_arch.items(), key=lambda kv: -len(kv[1]))
    ]

    return {
        "overall": overall,
        "on_radar_cohort": _stats_for_group(stayed_on_radar),
        "evicted_from_radar_cohort": _stats_for_group(promoted_watchlist),
        "daily_breakdown": daily_breakdown,
        "archetype_breakdown": archetype_breakdown,
        "semantics": (
            "Disjoint lifecycle: live 5/5 Radar setups stay in Radar (never duplicated in Watchlist). "
            "Soft-evicted setups with 4/4 structural gates intact enter the 48h Watchlist until "
            "TARGET_REACHED, STOP_BREACHED, EXPIRED_48H, or 5/5 Radar re-entry. "
            "Hard-invalidation marks are excluded from measured outcome rates. "
            "Follow-through replays the original bracket using whole closed 15m bars and is reported separately. "
            "Barrier touches are market observations, not executed fills."
        ),
    }
