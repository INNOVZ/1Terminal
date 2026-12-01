"""Descriptive, timestamped evidence; never an admission rule or win probability."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

VERSION = "opportunity-transitions-v1"
FIELDS = (
    "relative_strength_6h_pp",
    "turnover_acceleration",
    "taker_ratio_1h",
    "oi_change_1h",
    "price",
    "price_vs_poc_pct",
    "price_vs_ema50_pct",
    "trigger_distance_pct",
    "remaining_t2_net_r",
)


def decimal_or_none(value: Any) -> Decimal | None:
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def compare_snapshots(
    current: Mapping[str, Any], previous: Mapping[str, Any] | None
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "version": VERSION,
        "semantics": "Descriptive evidence only; no admission, probability or trade execution",
        "previous_at": None,
        "status": "first_observation",
        "features": {},
    }
    comparable = False
    if previous is not None:
        try:
            at = datetime.fromisoformat(str(current["observed_at"]))
            prior = datetime.fromisoformat(str(previous["observed_at"]))
            age = (at - prior).total_seconds()
            same = all(
                current.get(k) == previous.get(k)
                for k in ("symbol", "direction", "family", "policy")
            )
            if at.tzinfo is None or prior.tzinfo is None:
                raise ValueError("naive timestamp")
            result["previous_at"] = prior.isoformat()
            result["status"] = (
                "identity_changed"
                if not same
                else "nonincreasing_time"
                if age <= 0
                else "observation_gap"
                if age > 7200
                else "comparable"
            )
            comparable = same and 0 < age <= 7200
        except (KeyError, ValueError, TypeError):
            result["status"] = "invalid_timestamp"
    same_plan = previous is not None and current.get("plan") == previous.get("plan")
    for field in FIELDS:
        value = decimal_or_none(current.get(field))
        old = decimal_or_none(previous.get(field)) if previous is not None else None
        available = comparable and value is not None and old is not None
        if field in ("trigger_distance_pct", "remaining_t2_net_r") and not same_plan:
            available = False
        delta = value - old if available and value is not None and old is not None else None
        result["features"][field] = {
            "current": str(value) if value is not None else None,
            "previous": str(old) if old is not None else None,
            "delta": str(delta) if delta is not None else None,
            "change": "unknown"
            if delta is None
            else "increasing"
            if delta > 0
            else "decreasing"
            if delta < 0
            else "unchanged",
            "same_plan_required": field in ("trigger_distance_pct", "remaining_t2_net_r"),
        }
    rs = result["features"]["relative_strength_6h_pp"]["change"]
    va = result["features"]["turnover_acceleration"]["change"]
    oi = result["features"]["oi_change_1h"]
    old_oi = decimal_or_none(oi["previous"])
    current_oi = decimal_or_none(oi["current"])
    result["observations"] = {
        "relative_strength_improving": rs == "increasing"
        if comparable and rs != "unknown"
        else None,
        "turnover_accelerating": va == "increasing" if comparable and va != "unknown" else None,
        "oi_flush_stabilizing": (old_oi < 0 and current_oi >= 0)
        if oi["delta"] is not None and old_oi is not None and current_oi is not None
        else None,
        "plan_changed": not same_plan if previous is not None else None,
    }
    return result
