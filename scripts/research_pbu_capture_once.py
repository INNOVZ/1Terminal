"""Record isolated PBU and Radar research frames without starting an HTTP server."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from algotrader.domain.models import Instrument, Quote
    from algotrader.domain.ports import DerivativesDataPort
    from algotrader.infrastructure.scan_archive import LocalScanArchive

RUN_MARKER = ".atlas-pbu-research"
HOUR = timedelta(hours=1)
CAPTURE_OFFSET = timedelta(minutes=1)
MAX_START_DELAY = timedelta(minutes=2)
MIN_FREE_BYTES = 4 * 1024**3
DERIVATIVES_REQUEST_TIMEOUT = 4.0


def next_capture_slot(now: datetime) -> datetime:
    now = now.astimezone(UTC)
    slot = now.replace(minute=0, second=0, microsecond=0) + CAPTURE_OFFSET
    return slot if slot >= now else slot + HOUR


def print_receipt(receipt: dict[str, Any]) -> None:
    print(json.dumps(receipt, sort_keys=True, allow_nan=False), flush=True)


def scout_dispositions(episodes: list[dict[str, Any]], frame: dict[str, Any]) -> list[dict[str, Any]]:
    from algotrader.application.pbu_short_handoff import (
        MAX_REJECTION_ENROLLMENT_DELAY,
        PbuHandoffSignal,
        utc,
    )
    from algotrader.domain.post_blowoff_unwind_watch import has_verified_pbu_prior_pump

    archived = {row["episode_id"] for row in frame["episodes"]}
    unavailable = frame["unavailable_episodes"]
    rows = []
    for episode in episodes:
        episode_id = episode["episode_id"]
        trigger = episode.get("breakdown_trigger") or {}
        bars = trigger.get("source_bars") or []
        age = utc(episode["enrolled_at"]) - utc(bars[-1]["closed_at"]) if bars else None
        reasons = []
        if episode.get("resolved_at"):
            reasons.append("shadow_episode_resolved")
        if age is None:
            reasons.append("missing_frozen_source_bars")
        elif not timedelta(0) <= age <= MAX_REJECTION_ENROLLMENT_DELAY:
            reasons.append("rejection_outside_enrollment_window")
        if not has_verified_pbu_prior_pump(episode.get("pre_peak_pump_pct")):
            reasons.append("prior_pump_below_threshold")
        if episode.get("conviction_tier") != "tier_a":
            reasons.append("rejection_requires_tier_a")
        if not episode.get("breakdown_observation"):
            reasons.append("breakdown_not_observed")
        rows.append({
            "episode_id": episode_id,
            "symbol": episode["symbol"],
            "enrollment_delay_seconds": age.total_seconds() if age is not None else None,
            "rejection_signal_present": PbuHandoffSignal.from_episode(episode, entry_basis="rejection") is not None,
            "breakdown_signal_present": PbuHandoffSignal.from_episode(episode) is not None,
            "archived": episode_id in archived,
            "archive_unavailable_reason": unavailable.get(episode_id),
            "reasons": reasons,
        })
    return rows


async def capture_hourly(state: Path, count: int, *, capture_missing_derivatives: bool = False) -> bool:
    first_slot = next_capture_slot(datetime.now(UTC))
    print_receipt({"status": "scheduled", "first_slot": first_slot.isoformat(), "count": count})
    all_complete = True
    for index in range(count):
        scheduled = first_slot + index * HOUR
        # Recheck UTC if the wall clock moved backward during the monotonic sleep.
        while (remaining := (scheduled - datetime.now(UTC)).total_seconds()) > 0:  # noqa: ASYNC110
            await asyncio.sleep(remaining)
        actual = datetime.now(UTC)
        timing = {
            "scheduled_at": scheduled.isoformat(),
            "started_at": actual.isoformat(),
            "delay_from_close_seconds": (actual - scheduled + CAPTURE_OFFSET).total_seconds(),
        }
        if actual - scheduled > MAX_START_DELAY:
            print_receipt({**timing, "status": "missed_slot"})
            all_complete = False
            continue
        if shutil.disk_usage(state).free < MIN_FREE_BYTES:
            print_receipt({**timing, "status": "disk_reserve_reached"})
            return False
        try:
            if capture_missing_derivatives:
                receipt = await capture(include_diagnostics=True, capture_missing_derivatives=True)
            else:
                receipt = await capture(include_diagnostics=True)
        except (RuntimeError, TimeoutError, OSError) as exc:
            print_receipt({**timing, "status": "capture_failed", "error": str(exc) or type(exc).__name__})
            all_complete = False
            continue
        scout_at = receipt.get("scout_cycle_at")
        receipt["scout_delay_from_close_seconds"] = (
            (datetime.fromisoformat(scout_at) - scheduled + CAPTURE_OFFSET).total_seconds() if scout_at else None
        )
        print_receipt({**timing, "status": "captured", **receipt})
        all_complete &= receipt["baseline_complete"]
    return all_complete


def summarize_derivatives_coverage(
    attempts: Sequence[Mapping[str, Any]],
    *,
    deferred: int = 0,
) -> dict[str, Any]:
    """Summarize supplemental derivatives coverage into explicit M2 audit buckets."""
    from algotrader.application.pbu_handoff_capture import (
        summarize_derivatives_coverage as _summarize_derivatives_coverage,
    )

    return _summarize_derivatives_coverage(attempts, deferred=deferred)


async def capture_derivatives_frame(
    archive: LocalScanArchive, frame: dict[str, Any], provider: DerivativesDataPort,
    *, quote_provider: Callable[[Instrument], Awaitable[Quote | None]] | None = None,
) -> list[dict[str, Any]]:
    """Complete narrow evidence gaps in a trial, after recording the ordinary Radar scan."""
    from algotrader.application.pbu_handoff_capture import capture_pbu_derivatives_frame

    return await capture_pbu_derivatives_frame(
        archive,
        frame,
        provider,
        quote_provider=quote_provider,
        now_fn=lambda: datetime.now(UTC),
    )


async def capture(*, include_diagnostics: bool = False, capture_missing_derivatives: bool = False) -> dict[str, Any]:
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
            receipt: dict[str, Any] = {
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
            if capture_missing_derivatives:
                from algotrader.application.pbu_short_handoff import (
                    MAX_CHECKS_PER_FRAME,
                    PbuHandoffSignal,
                )

                runtime = await portal.get_portal_runtime()
                deriv_attempts = await capture_derivatives_frame(
                    archive, frame, runtime.futures_market, quote_provider=runtime.futures_market.symbol_quote,
                )
                eligible_rejection = [
                    sig for ep in frame["episodes"]
                    if (sig := PbuHandoffSignal.from_episode(ep, entry_basis="rejection")) is not None
                    and sig.episode_id not in frame.get("unavailable_episodes", {})
                ]
                deferred_count = max(0, len({s.symbol for s in eligible_rejection}) - MAX_CHECKS_PER_FRAME)
                receipt["research_derivatives"] = deriv_attempts
                receipt["derivatives_coverage"] = summarize_derivatives_coverage(
                    deriv_attempts, deferred=deferred_count,
                )
            if include_diagnostics:
                store = (await asyncio.to_thread(portal._get_pbu_watch_service)).store
                episodes = await asyncio.to_thread(store.list_episodes, limit=101)
                receipt["scout_dispositions"] = scout_dispositions(
                    [episode.as_dict() for episode in episodes[:100]], frame,
                )
                receipt["scout_dispositions_truncated"] = len(episodes) > 100
            return receipt
    finally:
        await portal.stop_portal()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path, help="Fresh isolated writable trial directory")
    parser.add_argument("--hourly-captures", type=int, choices=range(1, 7), help="Capture at UTC :01 for up to six slots")
    parser.add_argument("--capture-missing-derivatives", action="store_true", help="Supplement missing research evidence")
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
    if args.hourly_captures:
        complete = asyncio.run(capture_hourly(
            state, args.hourly_captures, capture_missing_derivatives=args.capture_missing_derivatives,
        ))
    else:
        receipt = asyncio.run(capture(capture_missing_derivatives=args.capture_missing_derivatives))
        print_receipt(receipt)
        complete = receipt["baseline_complete"]
    if not complete:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
