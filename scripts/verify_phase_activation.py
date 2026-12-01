"""Repeat the offline development replay and fail on any decision mismatch.

Does not establish out-of-sample predictive performance or executed trade returns.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from time import perf_counter
from typing import Any

from scripts.research_early_recovery_replay import ROOT, _load_rolling_meta_and_rows
from scripts.verify_alfa_v33_replay import _run_entry

OUTPUT = ROOT / "tmp/phase-activation-20261201"


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def file_digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def fingerprints() -> dict[str, str]:
    cfg, db, grid, _ = _load_rolling_meta_and_rows()
    paths = [
        *sorted((ROOT / "src").rglob("*.py")),
        Path(__file__),
        ROOT / "scripts/verify_alfa_v33_replay.py",
        ROOT / "scripts/research_early_recovery_replay.py",
        ROOT / "scripts/replay_atlas_v3_rolling.py",
        ROOT / "scripts/research_verified_replay.py",
        ROOT / "docs/security/atlas_v3_replay_config.json",
        db,
        grid,
        ROOT / cfg["inputs"]["report_48h_local"],
        ROOT / "tmp/forensic-replay-20261123/raw/portal_screener_live.json",
        *sorted((ROOT / "data/research/scans/3646b58e-a7e0-4a03-aa0a-793f87e13dcd").rglob("*")),
    ]
    return {str(p.relative_to(ROOT)): file_digest(p) for p in paths if p.is_file()}


def main() -> None:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    before = fingerprints()
    reports, times = [], []
    for number in (1, 2):
        start = perf_counter()
        report = asyncio.run(_run_entry(family_activation=True))
        times.append(perf_counter() - start)
        reports.append(report)
        (OUTPUT / f"verified-replay-{number}.json").write_text(
            json.dumps(report, indent=2, default=str)
        )
    # Only the report creation clock is nondeterministic. All decisions, outcomes,
    # counters, source quote anchors and unknown events remain in this comparison.
    normalized = [{k: v for k, v in r.items() if k != "generated_at_utc"} for r in reports]
    result = {
        "schema": "phase-activation-repeatability-v1",
        "development_sample_only": True,
        "network_enabled": False,
        "normalized_report_hashes": [digest(r) for r in normalized],
        "first_alert_hashes": [digest(r["first_alert_records"]) for r in reports],
        "all_decisions_equal": normalized[0] == normalized[1],
        "wall_seconds": times,
        "source_and_input_files_unchanged": before == fingerprints(),
        "source_and_input_sha256": before,
    }
    (OUTPUT / "deterministic-verification.json").write_text(json.dumps(result, indent=2))
    assert result["all_decisions_equal"], "Replay decisions differed"
    assert result["source_and_input_files_unchanged"], (
        "Inputs or implementation changed during replay"
    )
    print(json.dumps({k: v for k, v in result.items() if k != "source_and_input_sha256"}, indent=2))


if __name__ == "__main__":
    main()
