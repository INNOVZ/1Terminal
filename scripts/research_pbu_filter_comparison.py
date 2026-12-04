"""Compare PBU filters on three disjoint archived enrollment windows.

The control and rebound filter use recorded shadow outcomes. Structural
confirmation re-anchors the entry to the confirming close less the replay's
2.5 bp half-spread, with the original stop, target and expiry. Hourly replay
outcomes remain separate from minute-backed live outcome research.
"""
from __future__ import annotations

import argparse
import json
from bisect import bisect_right
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Any

from algotrader.domain.models import Candle
from algotrader.domain.pbu_rebound import RS_REBOUND_PP, TAKER_BUY_SELL_FLOOR, rebound_decision
from algotrader.domain.post_blowoff_unwind_watch import (
    BREAKDOWN_RULE_VERSION,
    DEFAULT_PBU_POLICY,
    PbuWatchEpisode,
    PbuWatchState,
    advance_pbu_episode,
)
from scripts.research_verified_replay import read_json

D = Decimal
HOUR = timedelta(hours=1)
WINDOWS = ("Oct 18–Nov 7", "Nov 8–15", "Nov 28–30")
MAX_BREAKDOWN_WAIT = 4 * HOUR
MIN_NET_RR = D("1.50")
HALF_SPREAD = D("0.00025")


def timestamp(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("expected timezone-aware replay timestamp")
    return result.astimezone(UTC)


def candle(row: list[Any]) -> Candle:
    opened = datetime.fromtimestamp(row[0] / 1000, UTC)
    closed = datetime.fromtimestamp(row[6] / 1000, UTC)
    return Candle(opened, closed, *(D(v) for v in row[1:6]), quote_volume=D(row[7]),
                  taker_buy_quote_volume=D(row[10]) if len(row) > 10 else D("-1"))


def wide_inputs(paths: list[Path], symbols: set[str]) -> dict[str, list[Candle]]:
    merged: dict[str, dict[int, Candle]] = {}
    for path in paths:
        for symbol, value in read_json(path)["results"].items():
            if symbol not in symbols:
                continue
            if isinstance(value, str):
                value = json.loads(value)
            rows = value.get("result") if isinstance(value, dict) else value
            for row in rows or ():
                book = merged.setdefault(symbol, {})
                observed = candle(row)
                prior = book.get(row[0])
                if prior is not None and prior != observed:
                    raise ValueError(f"conflicting archived candles for {symbol} at {row[0]}")
                book[row[0]] = observed
    return {symbol: [bars[key] for key in sorted(bars)] for symbol, bars in merged.items()}


def structural_result(
    episode: dict[str, Any], bars: list[Candle],
) -> dict[str, Any]:
    trigger, observed = episode.get("breakdown_trigger"), episode.get("breakdown_observation")
    if not trigger or trigger.get("rule_version") != BREAKDOWN_RULE_VERSION:
        return {"status": "structure_unknown"}
    enrolled = timestamp(episode["enrolled_at"])
    expires = timestamp(episode["expires_at"])
    resolved = timestamp(episode["resolved_at"]) if episode.get("resolved_at") else None
    if observed is None:
        # A known original barrier exit ends this thesis even if no structural alert was observed.
        if resolved is not None and episode.get("realized_r") is not None:
            return {"status": "no_breakdown_in_window"}
        return {"status": "structure_unknown"}
    decision = timestamp(observed["observed_at"])
    confirming_at = timestamp(observed["bar_closed_at"])
    if not enrolled < confirming_at <= decision < expires or (resolved is not None and resolved <= decision):
        return {"status": "thesis_ended_before_confirmation"}
    if decision > enrolled + MAX_BREAKDOWN_WAIT:
        return {"status": "confirmation_late"}
    if decision != decision.replace(minute=0, second=0, microsecond=0):
        return {"status": "entry_quote_unknown"}
    confirming_close = D(observed["close_price"])
    actual = next((bar for bar in reversed(bars) if bar.closed_at == confirming_at), None)
    if (
        actual is None or actual.close != confirming_close
        or not timedelta(0) <= decision - actual.closed_at < timedelta(seconds=1)
    ):
        return {"status": "entry_quote_unknown"}
    entry = confirming_close * (1 - HALF_SPREAD)
    stop, target = D(str(episode["stop_price"])), D(str(episode["target_price"]))
    if not target < entry < stop:
        return {"status": "remaining_bracket_invalid"}
    friction = entry * DEFAULT_PBU_POLICY.friction_fraction
    rr = (entry - target - friction) / (stop - entry + friction)
    if rr < MIN_NET_RR:
        return {"status": "remaining_net_rr_below_floor", "remaining_net_rr": float(rr)}
    replay = PbuWatchEpisode(
        episode["episode_id"], episode["symbol"], episode["base_asset"], PbuWatchState.WATCHING,
        decision, expires, decision, entry, stop, target, D(str(episode["atr_1h"])),
        (stop - entry) / entry, D("0"), D("0"), D("0"), D("0"), entry,
    )
    exit = advance_pbu_episode(replay, now=expires, quote=None, closed_1h_bars=bars)
    return {
        "status": "entered", "net_r": float(exit.realized_r) if exit.realized_r is not None else None,
        "state": exit.state.value, "delay_hours": (decision - enrolled) / HOUR,
        "remaining_net_rr": float(rr), "modeled_entry": str(entry),
    }


def compare_episode(episode: dict[str, Any], bars: list[Candle], window: str) -> dict[str, Any]:
    enrolled = timestamp(episode["enrolled_at"])
    index = bisect_right(bars, enrolled, key=lambda bar: bar.closed_at)
    latest = bars[index - 1] if index and enrolled - bars[index - 1].closed_at <= timedelta(seconds=1) else None
    relative = episode["rel_ret_6h_vs_btc"]
    rebound, ratio = rebound_decision(D(str(relative)) if relative is not None else None, latest)
    baseline = {"status": "entered", "net_r": episode["realized_r"], "state": episode["state"]}
    return {
        "window": window, "symbol": episode["symbol"], "enrolled_at": episode["enrolled_at"],
        "relative_6h_pp": relative, "last_closed_hour_taker_buy_sell": float(ratio) if ratio is not None else None,
        "control": baseline, "structural": structural_result(episode, bars),
        "rebound": baseline.copy() if rebound == "entered" else {"status": rebound},
    }


def metrics(rows: list[dict[str, Any]], arm: str) -> dict[str, Any]:
    arms = [row[arm] for row in rows]
    measured = [result for result in arms if result.get("net_r") is not None]
    total_r = sum(result["net_r"] for result in measured)
    wins = sum(result["net_r"] > 0 for result in measured)
    stops = sum(result.get("state") == "stop_breached" for result in measured)
    measured_entry_count = len(measured)
    entered = sum(result["status"] == "entered" for result in arms)
    unknown = entered - measured_entry_count + sum(
        "unknown" in result["status"] for result in arms
    )
    omitted_control = [row["control"] for row in rows if row[arm]["status"] != "entered"]
    matched = [
        (row["control"]["net_r"], row[arm]["net_r"])
        for row in rows if row["control"].get("net_r") is not None and row[arm].get("net_r") is not None
    ]
    delays = [result["delay_hours"] for result in measured if "delay_hours" in result]
    return {
        "status_counts": dict(sorted(Counter(result["status"] for result in arms).items())),
        "opened": entered, "measured": measured_entry_count, "unassessable": unknown, "wins": wins,
        "positive_rate_pct": round(100 * wins / measured_entry_count, 2) if measured_entry_count else None,
        "stop_count": stops, "net_r_sum": round(total_r, 3),
        "mean_net_r": round(total_r / measured_entry_count, 4) if measured_entry_count else None,
        "known_r_per_observed_opportunity": round(total_r / len(rows), 4) if rows and not unknown else None,
        "omitted_control_winners": sum(
            result.get("net_r") is not None and result["net_r"] > 0 for result in omitted_control
        ),
        "omitted_control_stops": sum(result.get("state") == "stop_breached" for result in omitted_control),
        "median_entry_delay_hours": median(delays) if delays else None,
        "matched_control_count": len(matched),
        "matched_control_net_r": round(sum(control for control, _ in matched), 3),
        "matched_net_r_delta": round(sum(challenger - control for control, challenger in matched), 3),
    }


def report(ledger: dict[str, Any], small: Path, wide_paths: list[Path]) -> dict[str, Any]:
    episodes = [(window, ep) for window in WINDOWS for ep in ledger[window]["episodes"]]
    keys = {(ep["symbol"], ep["enrolled_at"]) for _, ep in episodes}
    if len(keys) != len(episodes):
        raise ValueError("non-disjoint PBU enrollment windows")
    small_symbols = {ep["symbol"] for window, ep in episodes if window != WINDOWS[-1]}
    small_bars = {
        symbol: [candle(row) for row in read_json(small / f"{symbol}.json")["klines_1h"]]
        for symbol in sorted(small_symbols) if (small / f"{symbol}.json").is_file()
    }
    wide_bars = wide_inputs(wide_paths, {ep["symbol"] for window, ep in episodes if window == WINDOWS[-1]})
    rows = [
        compare_episode(ep, (wide_bars if window == WINDOWS[-1] else small_bars).get(ep["symbol"], []), window)
        for window, ep in episodes
    ]
    arms = ("control", "structural", "rebound")
    return {
        "method": "pbu-admitted-cohort-filter-comparison-v1",
        "performance_claims_permitted": False,
        "configuration": {
            "fixed_original_expiry": True, "breakdown_wait_hours": MAX_BREAKDOWN_WAIT / HOUR,
            "min_structural_net_rr": str(MIN_NET_RR), "rebound_relative_pp": str(RS_REBOUND_PP),
            "rebound_taker_buy_sell": str(TAKER_BUY_SELL_FLOOR), "entry_half_spread": str(HALF_SPREAD),
        },
        "coverage_notes": [
            "These disjoint cohorts start with the old engine's enrolled PBU episodes.",
            "Closed hourly histories and modeled prices do not certify minute-backed fills or live performance.",
            "No selector, Radar, Watchlist, or execution state is mutated.",
            "One-factor comparisons use one fixed configuration per arm. Unknown evidence stays separate.",
        ],
        "windows": {window: {arm: metrics([r for r in rows if r["window"] == window], arm) for arm in arms}
                    for window in WINDOWS},
        "pooled": {arm: metrics(rows, arm) for arm in arms},
        "episodes": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--small-candles", type=Path, required=True)
    parser.add_argument("--wide-candles", type=Path, action="append", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = report(read_json(args.ledger), args.small_candles, args.wide_candles)
    with args.output.open("x") as file:
        json.dump(result, file, indent=2, allow_nan=False)
        file.write("\n")
    print(json.dumps(result["pooled"], indent=2))


if __name__ == "__main__":
    main()
