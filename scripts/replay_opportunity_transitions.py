"""Offline transition diagnostics from archived rolling frames, without admission changes."""

from __future__ import annotations

import json
from collections import Counter
from decimal import Decimal
from pathlib import Path

from algotrader.domain.discovery_features import discovery_temporal_features
from algotrader.domain.opportunity_transitions import compare_snapshots
from algotrader.infrastructure.rolling_discovery import unpack
from scripts.research_early_recovery_replay import _load_rolling_meta_and_rows
from scripts.research_verified_replay import offline


def run():
    _, _, _, rows = _load_rolling_meta_and_rows()
    latest = {}
    events = []
    counts = Counter()
    for decision_id, _, blob, sha in rows:
        frame = unpack(blob, sha)
        at = frame["issued_at"]
        hourly = {}
        derivs = {}
        for call in frame["inputs"]:
            inst = call.arguments.get("instrument")
            if inst is None or call.error:
                continue
            if call.method == "candles" and call.arguments.get("interval") == "1h":
                hourly[inst.id.symbol] = [c for c in call.result if c.closed and c.closed_at <= at]
            if call.method == "derivatives_snapshot":
                derivs[inst.id.symbol] = call.result
        quotes = {q.instrument_id.symbol: q for q in frame.get("source_quotes", ())}
        btc = hourly.get("BTCUSDT", ())
        for opp in frame["control"].get("opportunities", ()):
            sym = opp["symbol"]
            q = quotes.get(sym)
            d = derivs.get(sym)
            temporal = discovery_temporal_features(hourly.get(sym, ()), btc)
            price = (
                q.mid
                if q is not None
                and q.is_valid_book
                and q.is_fresh_at(at, max_age_seconds=60, max_future_seconds=5)
                else None
            )
            flow = d is not None and d.is_fresh_at(at)
            trigger = (
                Decimal(str(opp["breakout_trigger"]))
                if opp.get("breakout_trigger") not in (None, "N/A")
                else None
            )
            stop = Decimal(str(opp["suggested_stop"]))
            targets = [Decimal(str(x)) for x in opp.get("suggested_targets", ())]
            sign = Decimal(1) if opp["direction"] == "long" else Decimal(-1)
            risk = sign * (price - stop) if price is not None else Decimal(0)
            friction = price * Decimal(".002") if price is not None else Decimal(0)
            snap = {
                "symbol": sym,
                "direction": opp["direction"],
                "family": opp["setup_label"],
                "policy": "frozen-study3-control",
                "observed_at": at.isoformat(),
                "relative_strength_6h_pp": temporal.get("btc_relative_6h_pp")
                if temporal.get("available")
                else None,
                "turnover_acceleration": temporal.get("turnover_acceleration_6h_vs_prior18h")
                if temporal.get("available")
                else None,
                "taker_ratio_1h": str(d.taker_buy_sell_ratio)
                if flow and d.taker_buy_sell_ratio is not None
                else None,
                "oi_change_1h": str(d.open_interest_change_1h)
                if flow and d.open_interest_change_1h is not None
                else None,
                "price": str(price) if price is not None else None,
                "trigger_distance_pct": str(sign * (trigger - price) / price * 100)
                if trigger is not None and price is not None and price > 0
                else None,
                "remaining_t2_net_r": str(
                    (sign * (targets[1] - price) - friction) / (risk + friction)
                )
                if price is not None and risk > 0 and len(targets) > 1
                else None,
                "plan": [
                    str(opp["suggested_entry"]),
                    str(trigger),
                    str(stop),
                    *[str(t) for t in targets],
                ],
            }
            key = (sym, opp["direction"], opp["setup_label"])
            evidence = compare_snapshots(snap, latest.get(key))
            latest[key] = snap
            counts[evidence["status"]] += 1
            events.append({"decision_id": decision_id, "snapshot": snap, "transition": evidence})
    return {
        "scope": "402 archived frames; issued control opportunities only, not all evaluated/rejected or withheld episodes",
        "network_enabled": False,
        "admission_changed": False,
        "counts": dict(counts),
        "events": events,
        "claims": {"predictive_uplift": None, "win_rate": None},
    }


if __name__ == "__main__":
    with offline():
        result = run()
    output = Path("tmp/opportunity-transitions-20261130/historical-transitions.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2) + "\n")
    print(result["counts"], len(result["events"]))
