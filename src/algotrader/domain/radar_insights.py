"""Publication provenance only; never participates in selection or lifecycle decisions."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from algotrader.domain.models import Quote, Venue


def radar_quote_snapshot(quote: Quote | None, symbol: str, now: datetime) -> dict[str, str] | None:
    """Only timestamped, positive, same-contract futures quotes with verified component freshness can anchor a signal."""
    if (
        quote is None
        or quote.instrument_id.symbol != symbol
        or quote.instrument_id.venue != Venue.BINANCE_USDM
        or quote.observed_at.tzinfo is None
        or now.tzinfo is None
        or not quote.is_valid_book
        or not quote.is_fresh_at(now, max_age_seconds=60.0, max_future_seconds=5.0)
    ):
        return None
    effective_observed_at = quote.exchange_observed_at or quote.observed_at
    return {
        "price": str((quote.bid + quote.ask) / Decimal("2")),
        "bid": str(quote.bid),
        "ask": str(quote.ask),
        "observed_at": effective_observed_at.isoformat(),
        "source": "binance_usdm_bid_ask_midpoint",
    }


def record_radar_publication(
    candidate: dict[str, Any],
    quote: Quote | None,
    now: datetime,
    scan_id: str,
    *,
    publication_route: str | None = None,
) -> None:
    """Called exactly for a new published episode; never backfills legacy baselines."""
    snapshot = radar_quote_snapshot(quote, str(candidate.get("symbol", "")), now)
    route = publication_route or ("scout" if scan_id.startswith("scout-") else "direct_core")
    candidate["radar_signal"] = {
        "version": 1, "episode_id": str(uuid4()), "published_at": now.isoformat(),
        "scan_id": scan_id, "route": route,
        "price": snapshot["price"] if snapshot else None,
        "quote_observed_at": snapshot["observed_at"] if snapshot else None,
        "source": snapshot["source"] if snapshot else None,
    }
    candidate["radar_quote"] = snapshot


def infer_publication_route(candidate: dict[str, Any], *, default_route: str = "unknown") -> str:
    """Classify the immutable publication route without mutating candidate state."""
    grad = candidate.get("coil_graduation_evidence")
    if isinstance(grad, dict) and grad.get("verified") is True:
        return "scout_g2_graduation"
    if candidate.get("requalification_evidence") is not None:
        return "scout_requalification"
    signal = candidate.get("radar_signal")
    if isinstance(signal, dict):
        route = str(signal.get("route") or "").strip()
        scan_id = str(signal.get("scan_id") or "").strip()
        if route == "scout" or scan_id.lower().startswith("scout-"):
            return "scout_promotion"
        if route == "direct_core" or (scan_id and not scan_id.lower().startswith("scout-")):
            if candidate.get("coil_trigger_evidence") is None and candidate.get("radar_status_label") != "KINETIC BREAKOUT":
                return "direct_core"
    origin_scan = str(candidate.get("origin_scan_id") or "").strip()
    if origin_scan.lower().startswith("scout-") or candidate.get("radar_status_label") == "KINETIC BREAKOUT":
        return "scout_promotion"
    return default_route


def build_decision_evidence_record(
    event: dict[str, Any],
    *,
    t10_enabled: bool,
    default_route: str = "unknown",
) -> dict[str, Any]:
    """Build an immutable offline evidence record separating lifecycle invalidation from trade-path grading."""
    raw_candidate = event.get("candidate")
    candidate: dict[str, Any] = raw_candidate if isinstance(raw_candidate, dict) else {}
    raw_quote = candidate.get("radar_quote")
    quote: dict[str, Any] | None = raw_quote if isinstance(raw_quote, dict) else None
    first_quote: dict[str, Any] | None = None
    if quote and quote.get("bid") and quote.get("ask") and quote.get("observed_at"):
        first_quote = {
            "bid": str(quote["bid"]),
            "ask": str(quote["ask"]),
            "mid": str(quote.get("price") or ""),
            "observed_at": str(quote["observed_at"]),
            "source": str(quote.get("source") or "binance_usdm_bid_ask_midpoint"),
        }

    targets = candidate.get("suggested_targets")
    t_list = list(targets) if isinstance(targets, (list, tuple)) else []
    immutable_bracket = {
        "direction": candidate.get("direction"),
        "entry": candidate.get("suggested_entry"),
        "trigger": candidate.get("breakout_trigger"),
        "stop": candidate.get("suggested_stop"),
        "target_1": t_list[0] if len(t_list) > 0 else None,
        "target_2": t_list[1] if len(t_list) > 1 else None,
        "target_3": t_list[2] if len(t_list) > 2 else None,
    }

    checklist_raw = candidate.get("checklist")
    checklist = list(checklist_raw) if isinstance(checklist_raw, (list, tuple)) else []
    passed = candidate.get("gates_passed")
    total = candidate.get("gates_total")
    if passed is None and checklist:
        passed = sum(1 for item in checklist if isinstance(item, dict) and item.get("passed") is True)
    if total is None and checklist:
        total = len(checklist)

    t10_raw = candidate.get("t10_admission_receipt")
    if isinstance(t10_raw, dict):
        t10_receipt = dict(t10_raw)
    else:
        t10_receipt = {
            "enabled": bool(t10_enabled),
            "evaluated": False,
            "passed": None,
            "rs6_pp": None,
            "va6_ratio": None,
            "reason": "not_evaluated_on_route",
        }

    state = str(event.get("state") or "")
    retained = bool(event.get("retained"))
    invalidation_verdict: dict[str, Any] | None = None
    if not retained and state in {"HARD_INVALIDATED", "EXPIRED", "SUPERSEDED", "EVICTED", "DEMOTED_TO_WATCHLIST"}:
        invalidation_verdict = {
            "state": state,
            "reason": event.get("reason"),
            "at": event.get("at"),
            "quote_at_event": first_quote,
        }

    return {
        "schema": "atlas-decision-evidence-v1",
        "publication_route": infer_publication_route(candidate, default_route=default_route),
        "episode_id": (
            candidate.get("radar_signal", {}).get("episode_id")
            if isinstance(candidate.get("radar_signal"), dict)
            else None
        ),
        "first_eligible_quote": first_quote,
        "immutable_bracket": immutable_bracket,
        "gate_outcomes": {
            "passed": passed,
            "total": total,
            "checklist": checklist,
        },
        "t10_receipt": t10_receipt,
        "invalidation_verdict": invalidation_verdict,
        "trade_path_verdict": "separate_frozen_bracket_evaluation",
    }
