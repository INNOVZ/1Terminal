"""Compare PBU entry timing from a frozen enrollment cohort and USD-M 15m OHLCV."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections.abc import Sequence
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from algotrader.domain.models import Candle
from algotrader.domain.post_blowoff_unwind_watch import BREAKDOWN_RULE_VERSION, DEFAULT_PBU_POLICY
from scripts.research_pbu_filter_comparison import (
    HALF_SPREAD,
    MAX_BREAKDOWN_WAIT,
    MIN_NET_RR,
    candle,
    metrics,
    timestamp,
)

INTERVAL = timedelta(minutes=15)
TICKER = re.compile(r"[A-Z0-9]{2,24}")
ARMS = ("hourly_rejection", "lower_high_15m", "hourly_breakdown")


def compare_entry_times(episode: dict[str, Any], bars: Sequence[Candle]) -> dict[str, dict[str, Any]]:
    enrolled, expires = map(timestamp, (episode["enrolled_at"], episode["expires_at"]))
    entry, stop, target = (Decimal(str(episode[key])) for key in ("entry_price", "stop_price", "target_price"))
    if not all(value.is_finite() for value in (entry, stop, target)) or not 0 < target < entry < stop:
        raise ValueError("invalid archived PBU bracket")
    if (
        enrolled.minute % 15 or enrolled.second or enrolled.microsecond
        or expires - enrolled != len(bars) * INTERVAL
        or not timedelta(0) < expires - enrolled <= timedelta(hours=24)
        or any(
            not bar.closed or bar.opened_at != enrolled + i * INTERVAL
            or bar.closed_at != bar.opened_at + INTERVAL - timedelta(milliseconds=1)
            or not all(value.is_finite() for value in (bar.low, bar.open, bar.close, bar.high))
            or not 0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
            for i, bar in enumerate(bars)
        )
    ):
        return {arm: {"status": "intraday_coverage_unknown"} for arm in ARMS}

    def outcome(start: int, price: Decimal, *, delay: timedelta) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status": "entered", "modeled_entry": str(price), "delay_hours": delay.total_seconds() / 3600,
        }
        exit_price = bars[-1].close
        state = "expired_24h"
        for bar in bars[start:]:
            hit_stop, hit_target = bar.high >= stop, bar.low <= target
            if hit_stop and hit_target:
                return {**result, "state": "intrabar_order_unknown"}
            if hit_stop or hit_target:
                exit_price, state = (stop, "stop_breached") if hit_stop else (target, "target_reached")
                break
        net_r = (price - exit_price - price * DEFAULT_PBU_POLICY.friction_fraction) / (stop - price)
        return {**result, "state": state, "net_r": float(net_r)}

    def qualify(bar_index: int) -> dict[str, Any]:
        bar = bars[bar_index]
        price = bar.close * (1 - HALF_SPREAD)
        if not target < price < stop:
            return {"status": "remaining_bracket_invalid"}
        friction = price * DEFAULT_PBU_POLICY.friction_fraction
        net_rr = (price - target - friction) / (stop - price + friction)
        if net_rr < MIN_NET_RR:
            return {"status": "remaining_net_rr_below_floor", "remaining_net_rr": float(net_rr)}
        return outcome(bar_index + 1, price, delay=bar.opened_at + INTERVAL - enrolled)

    results = {"hourly_rejection": outcome(0, entry, delay=timedelta(0))}
    lower_high: dict[str, Any] = {"status": "no_15m_confirmation"}
    for i, bar in enumerate(bars[: MAX_BREAKDOWN_WAIT // INTERVAL]):
        if bar.high >= stop or bar.low <= target:
            lower_high = {"status": "original_barrier_before_confirmation"}
            break
        if not i:
            continue
        prior = bars[i - 1]
        if not (bar.high < prior.high and bar.close < min(bar.open, prior.low)):
            continue
        buy, total = bar.taker_buy_quote_volume, bar.quote_volume
        if not buy.is_finite() or not total.is_finite() or not 0 < buy < total:
            lower_high = {"status": "seller_flow_unknown"}
            break
        if buy < total / 2:
            lower_high = qualify(i)
            break
    results["lower_high_15m"] = lower_high

    trigger, observed = episode.get("breakdown_trigger"), episode.get("breakdown_observation")
    hourly: dict[str, Any] = {"status": "no_recorded_1h_breakdown"}
    if not trigger or trigger.get("rule_version") != BREAKDOWN_RULE_VERSION:
        hourly = {"status": "structure_unknown"}
    elif observed:
        seen, closed = map(timestamp, (observed["observed_at"], observed["bar_closed_at"]))
        if not enrolled < closed < seen < expires or seen - enrolled > MAX_BREAKDOWN_WAIT:
            hourly = {"status": "breakdown_outside_entry_window"}
        else:
            match = next((i for i, bar in enumerate(bars) if bar.closed_at == closed), None)
            if (
                match is None or bars[match].close != Decimal(str(observed["close_price"]))
                or seen != bars[match].opened_at + INTERVAL or seen.minute != 0
            ):
                hourly = {"status": "breakdown_price_unknown"}
            elif any(bar.high >= stop or bar.low <= target for bar in bars[:match + 1]):
                hourly = {"status": "original_barrier_before_confirmation"}
            else:
                hourly = qualify(match)
    results["hourly_breakdown"] = hourly
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--window", required=True)
    parser.add_argument("--candles", type=Path, required=True, help="One frozen Binance USD-M 15m response per symbol")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    ledger_source = args.ledger.read_bytes()
    episodes = json.loads(ledger_source)[args.window]["episodes"]
    seen: set[str] = set()
    rows = []
    digests = {}
    for episode in sorted(episodes, key=lambda ep: ep["symbol"]):
        symbol = episode["symbol"]
        if TICKER.fullmatch(symbol) is None or symbol in seen:
            raise ValueError("expected a canonical symbol and one episode per symbol")
        seen.add(symbol)
        path = args.candles / f"{symbol}.json"
        source = path.read_bytes() if path.is_file() else None
        if source is not None:
            digests[symbol] = hashlib.sha256(source).hexdigest()
        arms = compare_entry_times(episode, [candle(row) for row in json.loads(source)] if source else [])
        rows.append({"symbol": symbol, **arms, "control": arms["hourly_rejection"]})
    result = {
        "method": "pbu-fixed-enrollment-entry-timing-v1",
        "performance_claims_permitted": False,
        "window": args.window,
        "scope": "already enrolled PBU episodes only; no pre-enrollment or Radar eligibility claims",
        "assumptions": "common frozen stop, target and 24h expiry; candle-based timing and modeled prices",
        "ledger_sha256": hashlib.sha256(ledger_source).hexdigest(),
        "candle_sha256": digests,
        "summary": {arm: metrics(rows, arm) for arm in ARMS},
        "episodes": rows,
    }
    with args.output.open("x", encoding="utf-8") as output:
        output.write(json.dumps(result, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
