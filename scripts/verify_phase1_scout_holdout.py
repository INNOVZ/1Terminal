#!/usr/bin/env python3
"""Offline CLI runner for the Phase 1 Scout H1 shadow holdout audit."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from algotrader.domain.phase1_holdout_audit import audit_phase1_scout_holdout


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Phase 1 Scout H1 shadow holdout offline.")
    parser.add_argument("--receipts-dir", type=Path, required=True, help="Path to scout-receipts directory")
    parser.add_argument("--evidence-dir", type=Path, required=True, help="Path to scout-evidence directory")
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON output path")
    args = parser.parse_args()

    report = audit_phase1_scout_holdout(args.receipts_dir, args.evidence_dir)
    rendered = json.dumps(report, indent=2, sort_keys=True)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(json.dumps({
        "holdout_coverage": report["holdout_coverage"],
        "verification_summary": report["verification_summary"],
        "deterministic_sha256": report["deterministic_sha256"],
    }, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

