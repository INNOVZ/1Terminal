"""Offline decision-level forensics; no strategy tuning or invented historical inputs."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from algotrader.application import crypto_screener
from algotrader.domain.family_activation import assess_family_activation
from scripts.verify_alfa_v33_replay import _run_entry

ROOT = Path("tmp/step4-activation-forensics-20261201")
BASELINE = Path("tmp/opportunity-transitions-20261130/pool-replay.json")


def summarize(traces, baseline, challenger):
    first = {r["symbol"]: r for r in baseline["first_alert_records"]["kinetic"]}
    challenger_first = {r["symbol"]: r for r in challenger["first_alert_records"]["kinetic"]}
    rows = []
    for symbol, alert in first.items():
        matches = [
            t
            for t in traces
            if t["symbol"] == symbol
            and t["family_label"] == alert["opportunity"]["setup_label"]
            and t["observed_at"] == alert["issued_at"]
        ]
        # Prefer the last enriched invocation at the actual baseline issuance cutoff.
        exact = matches[-1] if matches else None
        later = [
            t
            for t in traces
            if t["symbol"] == symbol
            and t["observed_at"] >= alert["issued_at"]
            and t["evidence"]["lane"] == "ON_RADAR"
        ]
        later.sort(key=lambda t: t["observed_at"])
        row = {
            "symbol": symbol,
            "baseline_issued_at": alert["issued_at"],
            "baseline_24h": alert["outcomes"].get("ret_24h_pct"),
            "baseline_48h": alert["outcomes"].get("ret_48h_pct"),
            "baseline_mae48": alert["outcomes"].get("mae_48h_pct"),
            "baseline_early_initial48": alert["outcomes"].get(
                "early_top10_within_initial_study_48h"
            ),
            "challenger_issued_at": challenger_first.get(symbol, {}).get("issued_at"),
            "first_later_family_confirmation": later[0] if later else None,
            "first_cutoff_evidence": exact,
            "matched_cutoff_status": "exact" if exact else "unavailable",
        }
        rows.append(row)
    matched = [r for r in rows if r["first_cutoff_evidence"] is not None]

    def failure_counts(subset):
        return dict(
            Counter(
                k
                for r in subset
                for k, v in r["first_cutoff_evidence"]["evidence"].get("checks", {}).items()
                if v is False
            )
        )

    return {
        "scope": "Nine baseline first alerts, exact cutoff matching; not complete universe recall or independent validation",
        "rows": rows,
        "baseline_winner_blockers": failure_counts(
            [r for r in matched if r["baseline_48h"] is not None and r["baseline_48h"] > 0]
        ),
        "baseline_loser_blockers": failure_counts(
            [r for r in matched if r["baseline_48h"] is not None and r["baseline_48h"] <= 0]
        ),
        "exact_matches": len(matched),
        "total_baseline_alerts": len(rows),
        "added_symbols": sorted(challenger_first.keys() - first.keys()),
        "baseline_summary": baseline["rolling_study_402_frames"]["v33_radar_summary"],
        "challenger_summary": challenger["rolling_study_402_frames"]["v33_radar_summary"],
        "claims": {
            "trade_win_rate": None,
            "predictive_uplift": None,
            "new_thresholds_fitted": False,
        },
    }


async def run():
    traces = []

    def trace(opp, quote, bars, derivatives, **kwargs):
        evidence = assess_family_activation(opp, quote, bars, derivatives, **kwargs)
        if derivatives is not None:
            last = bars[-1] if bars else None
            traces.append(
                {
                    "symbol": opp.instrument.id.symbol,
                    "family_label": opp.setup_label.value,
                    "observed_at": kwargs["now"].isoformat(),
                    "prior_lane": kwargs["prior_lane"],
                    "price": str(quote.mid),
                    "entry": str(opp.suggested_entry),
                    "stop": str(opp.suggested_stop),
                    "targets": [str(t) for t in opp.suggested_targets],
                    "trigger": str(opp.breakout_trigger),
                    "rs6_pp": str(kwargs.get("relative_strength_6h_pp")),
                    "closed_bar": {
                        "close": str(last.close),
                        "high": str(last.high),
                        "low": str(last.low),
                        "open": str(last.open),
                        "closed_at": last.closed_at.isoformat(),
                    }
                    if last
                    else None,
                    "prior5_high": str(max(b.high for b in bars[-6:-1]))
                    if len(bars) >= 6
                    else None,
                    "evidence": evidence,
                }
            )
        return evidence

    with patch.object(crypto_screener, "assess_family_activation", trace):
        challenger = await _run_entry(family_activation=True)
    baseline = json.loads(await asyncio.to_thread(BASELINE.read_text))
    result = summarize(traces, baseline, challenger)
    await asyncio.to_thread(save_results, traces, challenger, result)
    print(
        {
            "exact_matches": result["exact_matches"],
            "winners": result["baseline_winner_blockers"],
            "losers": result["baseline_loser_blockers"],
        }
    )


def save_results(traces, challenger, result):
    ROOT.mkdir(parents=True, exist_ok=True)
    (ROOT / "traces.json").write_text(json.dumps(traces, indent=2) + "\n")
    (ROOT / "challenger-replay.json").write_text(
        json.dumps(challenger, indent=2, default=str) + "\n"
    )
    (ROOT / "analysis.json").write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    asyncio.run(run())
