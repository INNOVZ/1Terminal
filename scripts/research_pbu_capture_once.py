"""Record one isolated PBU and Radar research frame without starting an HTTP server."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import Any

RUN_MARKER = ".atlas-pbu-research"


async def capture() -> dict[str, Any]:
    from algotrader.api import portal
    from algotrader.config import load_settings
    from algotrader.infrastructure.scan_archive import LocalScanArchive

    settings = load_settings()
    try:
        await asyncio.to_thread(portal.warm_screener_cache)
        async with asyncio.timeout(180):
            await portal._run_short_watch_cycle()
            scout = await portal._run_pbu_watch_cycle()
            if scout.get("status") not in ("ok", "degraded"):
                raise RuntimeError(f"PBU scout unavailable: {scout.get('status')}")
            baseline = await portal._do_crypto_screen(mode="all", min_score=50.0, max_symbols=320)
            scan_id = baseline.get("scan_id")
            if baseline.get("data_status") != "current" or not scan_id:
                raise RuntimeError(f"Radar baseline unavailable: {baseline.get('data_status')}")
            archive = LocalScanArchive(settings.research_archive_dir)
            frame = await asyncio.to_thread(archive.read_pbu_handoff_frame, scan_id)
            if frame is None:
                raise RuntimeError("PBU handoff frame was not archived")
            return {
                "scan_id": scan_id,
                "scout_cycle_at": scout.get("evaluated_at"),
                "scout_status": scout["status"],
                "scout_candidates_enrolled": scout.get("enrolled_count"),
                "baseline_observed_at": frame["baseline_observed_at"],
                "baseline_complete": frame["complete"],
                "captured_pbu_signals": len(frame["episodes"]),
                "capture_overflow": frame["capture_overflow"],
                "shorts": sum(item["direction"] == "short" for item in frame["active"]),
            }
    finally:
        await portal.stop_portal()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path, help="Fresh isolated writable trial directory")
    args = parser.parse_args()
    state = args.state.resolve(strict=True)
    if not (state / RUN_MARKER).is_file():
        parser.error("isolated state directory must contain the trial marker")
    # The disposable trial must own all portal state. Production .env, state and schedulers are excluded.
    if (state / ".env").exists() or (state / ".env").is_symlink():
        parser.error("state directory cannot supply an environment file")
    os.chdir(state)
    os.environ.update({
        "ATLAS_STATE_DB_PATH": str(state / "state.sqlite3"),
        "ATLAS_RESEARCH_ARCHIVE_DIR": str(state / "data" / "research"),
        "ATLAS_SCREENER_CRON_ENABLED": "false",
        "ATLAS_BEARISH_CONTINUATION_CANARY_ENABLED": "false",
        "ATLAS_POST_BLOWOFF_UNWIND_WATCH_ENABLED": "true",
        "ATLAS_PBU_HANDOFF_CAPTURE_ENABLED": "true",
        "ATLAS_PBU_MINUTE_OUTCOMES_ENABLED": "true",
        "ATLAS_PBU_REBOUND_RESEARCH_ENABLED": "true",
    })
    receipt = asyncio.run(capture())
    print(json.dumps(receipt, sort_keys=True, allow_nan=False))
    if not receipt["baseline_complete"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
