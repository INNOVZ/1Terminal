"""Fail-closed requalification of a bounded off-radar emerging episode."""

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from algotrader.domain.auto_watchlist import AutoWatchEpisode, AutoWatchStatus
from algotrader.domain.execution_brackets import valid_execution_prices
from algotrader.domain.models import Direction

D = Decimal


def emerging_requalification_allowed(
    episode: AutoWatchEpisode, candidate: Mapping[str, Any], now: datetime
) -> bool:
    try:
        evaluated = datetime.fromisoformat(str(candidate["evaluated_at"]))
        price = D(str(candidate["current_price"]))
        oi = D(str(candidate["oi_change_1h_pct"]).rstrip("%"))
        taker = D(str(candidate["taker_buy_sell_ratio_1h"]))
        gates = candidate["checklist"]
        # A fresh scan may generate a different valid plan. Qualification is current;
        # episode payoff is independently checked against the original frozen plan.
        entry = D(str(candidate["suggested_entry"]))
        stop = D(str(candidate["suggested_stop"]))
        fresh_trigger = D(str(candidate["breakout_trigger"]))
        targets = tuple(D(str(x)) for x in candidate["suggested_targets"])
        frozen_targets = tuple(
            x for x in (episode.target_1, episode.target_2, episode.target_3) if x is not None
        )
        if (
            not valid_execution_prices(Direction.LONG, entry, stop, targets)
            or not valid_execution_prices(
                Direction.LONG, episode.entry_price, episode.stop_price, frozen_targets
            )
            or not fresh_trigger.is_finite()
            or not stop < fresh_trigger < targets[0]
            or len(targets) < 2
            or not price.is_finite()
            or not stop < price < targets[0]
            or (targets[1] - price - price * D(".002")) / (price - stop + price * D(".002"))
            < D("1.5")
        ):
            return False
        if (
            now.tzinfo is None
            or evaluated.tzinfo is None
            or not -5 <= (now - evaluated).total_seconds() <= 90
            or not all(x.is_finite() for x in (price, oi, taker))
        ):
            return False
        trigger = episode.trigger_price
        return bool(
            episode.status is AutoWatchStatus.WATCHLIST
            and episode.was_promoted_to_watchlist
            and episode.direction == "long"
            and episode.setup_label == "MOMENTUM_EMERGING_LONG"
            and candidate.get("setup_label") == episode.setup_label
            and candidate.get("symbol") == episode.symbol
            and candidate.get("direction") == "long"
            and episode.graduation_count == 0
            and 0 <= (now - episode.published_at).total_seconds() < 21600
            and now < episode.expires_at
            and trigger is not None
            and trigger > 0
            and trigger <= price <= trigger * D("1.02")
            and episode.stop_price < price < episode.target_1
            and episode.target_2 is not None
            and (episode.target_2 - price - price * D(".002"))
            / (price - episode.stop_price + price * D(".002"))
            >= D("1.5")
            and oi > 0
            and taker >= D("1.08")
            and isinstance(gates, (list, tuple))
            and len(gates) == 5
            and all(
                isinstance(g, Mapping)
                and g.get("passed") is True and g.get("status", "passed") == "passed" for g in gates
            )
            and candidate.get("radar_data_status", "current") == "current"
        )
    except (KeyError, TypeError, ValueError, InvalidOperation, ZeroDivisionError):
        return False


def frozen_requalification_candidate(
    episode: AutoWatchEpisode, candidate: Mapping[str, Any], now: datetime
) -> dict[str, Any] | None:
    """Publish current qualification with the original episode identity and risk plan."""
    if not emerging_requalification_allowed(episode, candidate, now):
        return None
    result = dict(candidate)
    result["requalification_evidence"] = {
        "version": "bounded-emerging-requalification-v2",
        "at": now.isoformat(),
        "episode_id": episode.episode_id,
        "fresh_plan": {
            k: candidate.get(k)
            for k in ("suggested_entry", "suggested_stop", "breakout_trigger", "suggested_targets")
        },
        "semantics": "Current qualification; original episode risk references preserved; no fill",
    }
    result.update(
        suggested_entry=str(episode.entry_price),
        suggested_stop=str(episode.stop_price),
        breakout_trigger=str(episode.trigger_price),
        suggested_targets=[
            str(x) for x in (episode.target_1, episode.target_2, episode.target_3) if x is not None
        ],
        execution_mode=episode.execution_mode,
        first_seen_at=episode.published_at.isoformat(),
        discovery_price=str(episode.signal_price),
        origin_scan_id=episode.source_scan_id,
        poc_price=str(episode.poc_price) if episode.poc_price is not None else None,
        vah_price=str(episode.vah_price) if episode.vah_price is not None else None,
        val_price=str(episode.val_price) if episode.val_price is not None else None,
        radar_signal={
            "version": 1,
            "episode_id": episode.episode_id,
            "published_at": episode.published_at.isoformat(),
            "price": str(episode.signal_price),
            "quote_observed_at": None,
            "source": "restored_auto_watch_episode",
        },
    )
    for key in ("radar_trigger_entry", "radar_trigger_stop", "radar_triggered_at"):
        result.pop(key, None)
    # Fresh-plan EV and R labels cannot describe a restored bracket.
    result["expected_value_r"] = None
    result["risk_reward_ratio"] = (
        str((episode.target_2 - episode.entry_price) / (episode.entry_price - episode.stop_price))
        if episode.target_2 is not None
        else None
    )
    return result
