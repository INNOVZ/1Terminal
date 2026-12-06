"""Run the bounded PBU handoff on frozen evidence and write a local report.

Pass a checksummed scan archive, optionally with a Phase 2 episode bundle.
New archives can carry their own PBU episodes and Radar context. The optional
external Radar context file has a frames object keyed by scan ID.
Each frame supplies complete, decision_at (the scan's completion timestamp),
active (base_asset and direction per card), and blocked_short_symbols (the
watchlist veto snapshot). Use captured context to establish incremental Radar
eligibility and lead to a later observed baseline short.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from algotrader.application.pbu_handoff_capture import (
    DERIVATIVES_FRAME_SCHEMA,
    FRAME_SCHEMA,
    MAX_DERIVATIVES_CAPTURE_SKEW,
    archived_inputs,
)
from algotrader.application.pbu_short_handoff import (
    MAX_CHECKS_PER_FRAME,
    MAX_SIGNAL_AGE,
    MIN_NET_RR,
    POLICY,
    PbuHandoffSignal,
    RadarFrame,
    evaluate_pbu_short_handoff,
    utc,
)
from algotrader.application.scan_recording import screening_identity
from algotrader.config import Settings
from algotrader.domain.crypto_screener_models import ScreenerMode
from algotrader.domain.models import DerivativesSnapshot, Direction, Quote
from algotrader.domain.screener_policy import COI_OVEREXTENDED_THRESHOLD, COI_OVERSOLD_THRESHOLD
from algotrader.infrastructure.scan_archive import LocalScanArchive
from scripts.replay_contract import digest
from scripts.research_verified_replay import offline, read_json

# Load only settings that the scan recorder emits and the short engine consumes.
SETTING_KEYS = {
    "excluded_base_assets", "support_resistance_lookback_bars", "stage2_capacity_rollover_enabled",
    "bearish_continuation_enabled", "early_recovery_enabled", "kinetic_ignition_v33_enabled",
    "kinetic_local_base_enabled", "coil_trigger_15m_enabled", "coil_trigger_15m_futures_hold_enabled",
    "coil_trigger_15m_shelf_stop_enabled", "coil_trigger_15m_recovery_graduation_enabled",
    "emerging_monitoring_enabled", "family_activation_enabled",
}


def read_signals(
    bundle: dict[str, Any], *, entry_basis: Literal["breakdown", "rejection"] = "breakdown",
) -> list[PbuHandoffSignal]:
    # Rolling windows can share the same episode. UUIDs differ between independent reruns.
    unique: dict[tuple[str, datetime], PbuHandoffSignal] = {}
    for window in bundle.values():
        for episode in window.get("episodes", ()):
            signal = PbuHandoffSignal.from_episode(episode, entry_basis=entry_basis)
            if signal is None:
                continue
            key = signal.symbol, signal.enrolled_at
            existing = unique.get(key)
            if existing and replace(existing, episode_id=signal.episode_id) != signal:
                raise ValueError("conflicting evidence for the same PBU episode")
            if existing is None:
                unique[key] = signal
    return sorted(unique.values(), key=lambda e: (e.observed_at, e.symbol, e.enrolled_at))


def supplemental_derivatives(
    raw: dict[str, Any] | None, frame: dict[str, Any], signal: PbuHandoffSignal,
) -> tuple[DerivativesSnapshot, Quote | None, datetime] | None:
    if raw is None:
        return None
    if raw.get("schema") != DERIVATIVES_FRAME_SCHEMA or raw.get("baseline_observed_at") != frame["baseline_observed_at"]:
        raise ValueError("PBU derivatives do not match their handoff frame")
    rows = raw.get("attempts")
    if not isinstance(rows, list) or len(rows) > MAX_CHECKS_PER_FRAME:
        raise ValueError("PBU derivatives exceed capture budget")
    matches = [row for row in rows if row["episode_id"] == signal.episode_id and row["symbol"] == signal.symbol]
    if len(matches) > 1:
        raise ValueError("duplicate PBU derivatives capture for an episode")
    if not matches or matches[0]["status"] != "captured":
        return None
    row = matches[0]
    decision = utc(row["captured_at"])
    baseline = utc(frame["baseline_observed_at"])
    snapshot = row["snapshot"]
    if (
        not isinstance(snapshot, DerivativesSnapshot) or not baseline <= decision <= baseline + MAX_DERIVATIVES_CAPTURE_SKEW
        or snapshot.observed_at.utcoffset() is None or not baseline <= snapshot.observed_at <= decision
        or decision >= signal.expires_at or decision - signal.observed_at > MAX_SIGNAL_AGE
        or not snapshot.component_observed_at or not snapshot.is_fresh_at(decision)
    ):
        raise ValueError("invalid PBU supplemental derivatives timestamps or data")
    quote = row.get("quote")
    if quote is not None and (
        not isinstance(quote, Quote) or quote.instrument_id.symbol != signal.symbol
        or quote.received_at is None or quote.received_at.utcoffset() is None
        or not baseline <= quote.received_at <= decision
        or not quote.is_fresh_at(decision, max_age_seconds=60, max_future_seconds=0)
    ):
        raise ValueError("invalid PBU supplemental quote timestamps or data")
    return snapshot, quote, decision


def radar_context(raw: dict[str, Any], at: datetime, coi: float | None, top_n: int) -> RadarFrame:
    if raw.get("complete") is not True or utc(raw["decision_at"]) != at:
        raise ValueError("Radar baseline and watchlist veto snapshot must be complete and matched")
    if len({card["base_asset"] for card in raw["active"]}) != len(raw["active"]):
        raise ValueError("Radar baseline contains conflicting bases")
    active = {card["base_asset"]: Direction(card["direction"]) for card in raw["active"]}
    ceiling = 8 if coi is not None and coi >= COI_OVEREXTENDED_THRESHOLD else (
        3 if coi is not None and coi <= COI_OVERSOLD_THRESHOLD else 6
    )
    short_count = sum(value is Direction.SHORT for value in active.values())
    return RadarFrame(
        active, frozenset(raw["blocked_short_symbols"]),
        max(0, min(top_n - len(active), ceiling - short_count)),
    )


async def replay(
    bundle: dict[str, Any],
    archive: LocalScanArchive,
    radar_frames: dict[str, dict[str, Any]],
    *,
    entry_basis: Literal["breakdown", "rejection"] = "breakdown",
    min_net_rr: Decimal = MIN_NET_RR,
) -> dict[str, Any]:
    captures: dict[str, dict[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    matching_windows = Counter()
    usable_windows = Counter()
    attempts = Counter()
    decided = set()
    input_gaps: Counter[str] = Counter()
    deriv_coverage: Counter[str] = Counter()
    decision_coverage: Counter[str] = Counter()
    capacity_deferred_checks = 0
    archived_scans = []
    # Scan IDs are random. Use the time metadata from the loaded records to order the event stream.
    for scan_id in archive.scan_ids():
        record = archive.read_scan(scan_id)
        status = record.status
        if status == "complete" and (
            record.request.get("mode") != ScreenerMode.ALL
            or record.request.get("target_direction") is not None
            or record.request.get("derivatives_enabled") is not True
        ):
            status = "incompatible_scan_scope"
        if status == "complete":
            frame = archive.read_pbu_handoff_frame(scan_id)
            if frame is not None:
                if (
                    frame.get("schema") != FRAME_SCHEMA
                    or utc(frame["started_at"]) != record.started_at
                    or utc(frame["decision_at"]) != record.completed_at
                    or utc(frame["baseline_observed_at"]) < record.completed_at
                ):
                    raise ValueError("PBU handoff frame does not match its scan")
                captures[scan_id] = frame
        archived_scans.append((record.started_at, scan_id, status, record.completed_at))
        del record
    if radar_frames.keys() & captures.keys():
        raise ValueError("external Radar context overlaps archived PBU handoff context")
    radar_frames = radar_frames | captures
    signals = read_signals(
        bundle | {f"capture:{key}": frame for key, frame in captures.items()}, entry_basis=entry_basis,
    )
    pending = {signal.episode_id: signal for signal in signals}
    complete_frames = {scan_id: completed for _, scan_id, status, completed in archived_scans if status == "complete"}
    for scan_id, frame in radar_frames.items():
        if scan_id not in complete_frames or utc(frame["decision_at"]) != complete_frames[scan_id]:
            raise ValueError("Radar context does not match a complete scan")
    for started, scan_id, status, completed in sorted(archived_scans):
        due = [
            signal for signal in pending.values()
            if signal.observed_at <= started <= completed <= signal.observed_at + MAX_SIGNAL_AGE
            and completed < signal.expires_at
        ]
        if not due:
            continue
        for signal in due:
            matching_windows[signal.episode_id] += 1
        if status != "complete":
            continue
        record = archive.read_scan(scan_id)
        config = {key: value for key, value in record.identity["configuration"].items() if key in SETTING_KEYS}
        settings = Settings.model_construct(**config)
        frame = radar_frames.get(scan_id)
        context = (
            radar_context(frame, completed, record.request.get("coi_score"), min(16, record.request.get("top_n") or 16))
            if frame and frame.get("complete") is True else None
        )
        if context is None:
            continue
        for signal in due:
            usable_windows[signal.episode_id] += 1
        capacity_deferred_checks += max(0, len(due) - MAX_CHECKS_PER_FRAME)
        # Keep the causal arrival order for ties. An earlier missing-input attempt cannot
        # occupy the same slot ahead of a never-checked signal on every later frame.
        ordered = sorted(due, key=lambda signal: attempts[signal.episode_id])
        supplemental_frame = archive.read_pbu_derivatives_frame(scan_id) if frame else None
        for signal in ordered[:MAX_CHECKS_PER_FRAME]:
            attempts[signal.episode_id] += 1
            known_issue = frame.get("unavailable_episodes", {}).get(signal.episode_id) if frame else None
            if known_issue:
                deriv_coverage["unavailable"] += 1
                decision = {
                    "status": "withheld" if known_issue == "pbu_episode_resolved_before_handoff" else "unavailable",
                    "reasons": [known_issue], "episode_id": signal.episode_id,
                    "symbol": signal.symbol, "decision_at": completed.isoformat(),
                }
                if decision["status"] == "unavailable":
                    decision_coverage["unavailable_total"] += 1
                else:
                    decision_coverage["decision_ready_count"] += 1
            else:
                inputs, missing = archived_inputs(record, signal)
                decision_at = completed
                patched = False
                repairable = "derivatives_missing" in missing and set(missing) <= {"derivatives_missing", "quote_missing"}
                if frame and (repairable or (
                    inputs is not None and not inputs.derivatives.is_fresh_at(completed)
                )):
                    supplement = supplemental_derivatives(supplemental_frame, frame, signal)
                    if supplement is not None:
                        snapshot, quote, decision_at = supplement
                        inputs, missing = archived_inputs(
                            record, signal, supplemental_derivatives=snapshot, supplemental_quote=quote,
                        )
                        patched = True
                deriv_present_fresh = False
                if patched:
                    deriv_coverage["captured"] += 1
                    deriv_present_fresh = True
                elif inputs is not None and inputs.derivatives.is_fresh_at(decision_at):
                    deriv_coverage["reused"] += 1
                    deriv_present_fresh = True
                elif inputs is not None:
                    deriv_coverage["stale"] += 1
                else:
                    deriv_coverage["unavailable"] += 1
                input_gaps.update(missing)
                decision = await evaluate_pbu_short_handoff(
                    signal, decision_at=decision_at, inputs=inputs, settings=settings,
                    feature_contract=record.request.get("feature_contract", "legacy"), radar=context,
                    min_net_rr=min_net_rr,
                )
                if patched:
                    decision["derivatives_source"] = "research_supplement"
                if missing:
                    decision["archived_input_gaps"] = list(missing)
                if decision["status"] == "unavailable":
                    decision_coverage["unavailable_total"] += 1
                    if deriv_present_fresh:
                        decision_coverage["unavailable_after_derivatives_present"] += 1
                else:
                    decision_coverage["decision_ready_count"] += 1
                    if patched:
                        decision_coverage["decision_ready_from_captured"] += 1
                    elif deriv_present_fresh:
                        decision_coverage["decision_ready_from_reused"] += 1
            decision["scan_id"] = scan_id
            decision["recorded_scan_policy"] = record.identity.get("policy")
            decision["in_baseline_engine_scan"] = any(
                item.get("base_asset") == signal.base_asset and item.get("direction") == "short"
                for item in record.opportunities
            )
            rows.append(decision)
            if decision["status"] != "unavailable":
                decided.add(signal.episode_id)
                pending.pop(signal.episode_id)
            if decision["status"] == "would_publish" and context is not None:
                context = replace(
                    context,
                    active_directions={**context.active_directions, signal.base_asset: Direction.SHORT},
                    available_short_slots=context.available_short_slots - 1,
                )
        del record

    coverage = Counter()
    for signal in signals:
        eid = signal.episode_id
        if attempts[eid]:
            coverage["attempted_episodes"] += 1
        elif usable_windows[eid]:
            coverage["capacity_deferred_episodes"] += 1
        elif matching_windows[eid]:
            coverage["only_incomplete_failed_or_incompatible_frames"] += 1
        else:
            coverage["no_time_matched_frame"] += 1

    later_radar = sorted(
        (
            (utc(frame.get("baseline_observed_at", frame["decision_at"])), frame)
            for frame in radar_frames.values() if frame.get("complete") is True
        ),
        key=lambda item: item[0],
    )
    # A later observed Radar card gives an upper bound on lead versus the first actual publication.
    by_id = {signal.episode_id: signal for signal in signals}
    for row in rows:
        if row["status"] != "would_publish":
            continue
        at = utc(row["decision_at"])
        signal = by_id[row["episode_id"]]
        later_at = next(
            (when for when, frame in later_radar if when > at and any(
                card["base_asset"] == signal.base_asset and card["direction"] == "short"
                for card in frame["active"]
            )),
            None,
        )
        row["minutes_to_first_later_observed_radar_short"] = (
            (later_at - at).total_seconds() / 60 if later_at else None
        )

    reused_n = int(deriv_coverage["reused"])
    captured_n = int(deriv_coverage["captured"])
    stale_n = int(deriv_coverage["stale"])
    unavailable_n = int(deriv_coverage["unavailable"])
    deferred_n = int(capacity_deferred_checks)
    verified_n = reused_n + captured_n
    total_deriv_checks = reused_n + captured_n + stale_n + unavailable_n + deferred_n
    decision_ready_n = int(decision_coverage["decision_ready_count"])
    decision_unavail_n = int(decision_coverage["unavailable_total"])
    total_decision_checks = decision_ready_n + decision_unavail_n + deferred_n
    return {
        "schema": POLICY,
        "performance_claims_permitted": False,
        "signal_bundle_sha256": digest(bundle),
        "engine_identity": {key: value for key, value in screening_identity().items() if key != "source_files"},
        "archive_scan_statuses": dict(Counter(status for _, _, status, _ in archived_scans)),
        "entry_basis": entry_basis,
        "min_net_rr": str(min_net_rr),
        "unique_confirmed_pbu_signals": len(signals),
        "capacity_per_frame": MAX_CHECKS_PER_FRAME,
        "max_signal_age_minutes": MAX_SIGNAL_AGE.total_seconds() / 60,
        "coverage": dict(coverage),
        "derivatives_coverage": {
            "reused": reused_n,
            "captured": captured_n,
            "stale": stale_n,
            "unavailable": unavailable_n,
            "deferred": deferred_n,
            "verified_count": verified_n,
            "total_checks": total_deriv_checks,
            "verified_coverage_pct": (
                round(verified_n / total_deriv_checks * 100.0, 1) if total_deriv_checks > 0 else None
            ),
        },
        "decision_ready_coverage": {
            "decision_ready_count": decision_ready_n,
            "decision_ready_from_reused": int(decision_coverage["decision_ready_from_reused"]),
            "decision_ready_from_captured": int(decision_coverage["decision_ready_from_captured"]),
            "unavailable_after_derivatives_present": int(decision_coverage["unavailable_after_derivatives_present"]),
            "unavailable_total": decision_unavail_n,
            "deferred": deferred_n,
            "total_checks": total_decision_checks,
            "decision_ready_pct": (
                round(decision_ready_n / total_decision_checks * 100.0, 1) if total_decision_checks > 0 else None
            ),
        },
        "handoff_statuses": dict(Counter(row["status"] for row in rows)),
        "radar_frames_supplied": len(radar_frames),
        "captured_frames": len(captures),
        "complete_radar_frames": sum(frame.get("complete") is True for frame in radar_frames.values()),
        "unique_signals_with_decision": len(decided),
        "unique_attempted_signals_without_decision": len(attempts.keys() - decided),
        "archived_input_gap_attempt_counts": dict(sorted(input_gaps.items())),
        "capacity_deferred_frame_checks": capacity_deferred_checks,
        "capture_overflow_records": sum(frame["capture_overflow"] for frame in captures.values()),
        "captures_with_truncated_episode_history": sum(
            frame.get("ledger_limit_hit") is True for frame in captures.values()
        ),
        "rows": rows,
    }


async def offline_replay(args: argparse.Namespace, bundle: dict[str, Any], radar_frames: dict[str, Any]) -> dict[str, Any]:
    with offline():
        return await replay(
            bundle,
            LocalScanArchive(args.archive),
            radar_frames,
            entry_basis=args.entry_basis,
            min_net_rr=Decimal(args.min_net_rr),
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--episodes", type=Path, help="Optional frozen Phase 2 replay bundle")
    parser.add_argument("--archive", type=Path, required=True, help="LocalScanArchive root")
    parser.add_argument("--radar-context", type=Path, help="Optional matched Radar and watchlist-veto baselines")
    parser.add_argument("--entry-basis", choices=("breakdown", "rejection"), default="breakdown")
    parser.add_argument("--min-net-rr", default=str(MIN_NET_RR), help="Minimum remaining net R:R floor (default 1.50)")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    bundle = read_json(args.episodes) if args.episodes else {}
    radar_frames = read_json(args.radar_context)["frames"] if args.radar_context else {}
    result = asyncio.run(offline_replay(args, bundle, radar_frames))
    with args.output.open("x") as handle:
        json.dump(result, handle, indent=2, allow_nan=False)
        handle.write("\n")
    print(json.dumps({key: value for key, value in result.items() if key not in {"rows", "engine_identity"}}, indent=2))


if __name__ == "__main__":
    main()
