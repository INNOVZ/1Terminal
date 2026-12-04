"""Read a retained PBU SQLite ledger and report the paired shadow rebound comparison."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from algotrader.domain.pbu_outcome_minutes import MINUTE_OUTCOME_VERSION
from algotrader.domain.pbu_rebound import REBOUND_VERSION, RS_REBOUND_PP, TAKER_BUY_SELL_FLOOR
from algotrader.domain.post_blowoff_unwind_watch import PbuWatchEpisode, PbuWatchState
from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore

ZERO = Decimal(0)


def _utc_timestamp(value: str) -> datetime:
    try:
        timestamp = datetime.fromisoformat(value)
        if timestamp.utcoffset() is not None:
            return timestamp.astimezone(UTC)
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected a timezone-aware ISO-8601 timestamp")


def report(episodes: Sequence[PbuWatchEpisode]) -> dict[str, Any]:
    captured = [ep for ep in episodes if ep.rebound_evidence is not None]
    policies = {ep.policy_version for ep in captured}
    if len(policies) > 1:
        raise ValueError("report each baseline policy in a separate enrollment window")

    counts: Counter[str] = Counter()
    measured: dict[str, list[PbuWatchEpisode]] = {"entered": [], "rebound_withheld": []}
    details: list[dict[str, Any]] = []
    for ep in captured:
        evidence = ep.rebound_evidence
        assert evidence is not None
        decision = evidence.decision if evidence.version == REBOUND_VERSION else "unsupported_rule_version"
        counts[decision] += 1
        if ep.state is PbuWatchState.WATCHING:
            outcome = "pending"
        elif ep.outcome_measurement_version != MINUTE_OUTCOME_VERSION:
            outcome = "outcome_policy_unavailable"
        elif not ep.coverage_complete or ep.realized_r is None or not ep.realized_r.is_finite():
            outcome = "outcome_unmeasured"
        else:
            outcome = "measured"
            if decision in measured:
                measured[decision].append(ep)
        counts[outcome] += 1
        details.append({
            "episode_id": ep.episode_id,
            "symbol": ep.symbol,
            "enrolled_at_utc": ep.enrolled_at.isoformat(),
            "signal_bar_closed_at_utc": (
                evidence.signal_bar_closed_at.isoformat() if evidence.signal_bar_closed_at else None
            ),
            "rs6_pp": str(evidence.relative_pp) if evidence.relative_pp is not None else None,
            "taker_buy_sell_ratio": (
                str(evidence.taker_buy_sell_ratio) if evidence.taker_buy_sell_ratio is not None else None
            ),
            "decision": decision,
            "outcome": outcome,
            "baseline_state": ep.state.value,
            "baseline_net_r": str(ep.realized_r) if outcome == "measured" else None,
        })
    kept = measured["entered"]
    withheld = measured["rebound_withheld"]
    kept_r = sum((ep.realized_r or ZERO for ep in kept), ZERO)
    withheld_r = sum((ep.realized_r or ZERO for ep in withheld), ZERO)
    return {
        "baseline_policy": next(iter(policies), None),
        "rebound_rule": {
            "version": REBOUND_VERSION,
            "min_rs6_pp": str(RS_REBOUND_PP),
            "min_closed_1h_taker_buy_sell_ratio": str(TAKER_BUY_SELL_FLOOR),
        },
        "required_outcome_policy": MINUTE_OUTCOME_VERSION,
        "coverage_scope": "retained SQLite rows within the specified enrollment window",
        "performance_claims_permitted": False,
        "counts": {
            "ledger_episodes": len(episodes),
            "captured": len(captured),
            "uncaptured": len(episodes) - len(captured),
            **dict(sorted(counts.items())),
        },
        "paired": {
            "measured": len(kept) + len(withheld),
            "would_enter": len(kept),
            "would_withhold": len(withheld),
            "baseline_positive": sum((ep.realized_r or ZERO) > 0 for ep in (*kept, *withheld)),
            "rebound_positive": sum((ep.realized_r or ZERO) > 0 for ep in kept),
            "baseline_net_r_sum": str(kept_r + withheld_r) if kept or withheld else None,
            "rebound_net_r_sum_no_reallocation": str(kept_r) if kept or withheld else None,
            "net_r_delta": str(-withheld_r) if kept or withheld else None,
            "stopped_episodes_withheld": sum(ep.state is PbuWatchState.STOP_BREACHED for ep in withheld),
            "positive_net_r_episodes_withheld": sum((ep.realized_r or ZERO) > 0 for ep in withheld),
            "negative_net_r_episodes_withheld": sum((ep.realized_r or ZERO) < 0 for ep in withheld),
        },
        "episodes": details,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", required=True, type=Path)
    parser.add_argument("--from", required=True, type=_utc_timestamp, dest="start")
    parser.add_argument("--to", required=True, type=_utc_timestamp, dest="end")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.start >= args.end:
        parser.error("--from must precede --to")
    episodes = PostBlowoffUnwindWatchStore.read_research_window(args.ledger, start=args.start, end=args.end)
    result = report(episodes)
    result["enrollment_window"] = {"from_inclusive": args.start.isoformat(), "to_exclusive": args.end.isoformat()}
    with args.output.open("x", encoding="utf-8") as output:
        output.write(json.dumps(result, indent=2, sort_keys=True, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
