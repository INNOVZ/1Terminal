"""Attach a bounded shadow context to the existing hourly scan archive."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from algotrader.application.pbu_short_handoff import MAX_SIGNAL_AGE, PbuHandoffSignal
from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore
from algotrader.infrastructure.scan_archive import LocalScanArchive

FRAME_SCHEMA = "pbu-handoff-frame-v1"
MAX_EPISODES_PER_FRAME = 40
MAX_LEDGER_READ = 100
EPISODE_EVIDENCE_FIELDS = (
    "episode_id", "symbol", "base_asset", "direction", "shadow_only", "enrolled_at",
    "expires_at", "stop_price", "target_price", "breakdown_trigger", "breakdown_observation",
    "conviction_tier", "pre_peak_pump_pct",
)


def record_pbu_handoff_frame(
    *,
    archive: LocalScanArchive,
    store: PostBlowoffUnwindWatchStore,
    scan_id: str,
    started_at: datetime,
    decision_at: datetime,
    baseline_observed_at: datetime,
    published: Sequence[Mapping[str, Any]],
    blocked_radar_pairs: Mapping[tuple[str, str], str] | None,
) -> None:
    if not started_at <= decision_at <= baseline_observed_at:
        raise ValueError("PBU handoff frame times are out of order")

    ledger = store.list_episodes(limit=MAX_LEDGER_READ + 1)
    eligible = []
    unavailable_episodes: dict[str, str] = {}
    for episode in ledger[:MAX_LEDGER_READ]:
        payload = episode.as_dict()
        signals = (
            PbuHandoffSignal.from_episode(payload),
            PbuHandoffSignal.from_episode(payload, entry_basis="rejection"),
        )
        signal = next((
            event for event in signals if event is not None and event.observed_at <= started_at
            and decision_at < event.expires_at and decision_at - event.observed_at <= MAX_SIGNAL_AGE
        ), None)
        if signal is None:
            continue
        if episode.updated_at > decision_at:
            unavailable_episodes[signal.episode_id] = "pbu_episode_state_after_handoff"
        elif episode.resolved_at is not None and episode.resolved_at <= decision_at:
            unavailable_episodes[signal.episode_id] = "pbu_episode_resolved_before_handoff"
        elif not episode.coverage_complete:
            unavailable_episodes[signal.episode_id] = "pbu_episode_coverage_gap"
        eligible.append((signal, payload))
    eligible.sort(key=lambda row: (row[0].observed_at, row[0].symbol, row[0].enrolled_at))
    active = [
        {"base_asset": card["base_asset"], "direction": card["direction"]}
        for card in published
    ]
    archive.write_pbu_handoff_frame(scan_id, {
        "schema": FRAME_SCHEMA,
        "scan_id": scan_id,
        "started_at": started_at.isoformat(),
        "decision_at": decision_at.isoformat(),
        "baseline_observed_at": baseline_observed_at.isoformat(),
        "complete": blocked_radar_pairs is not None,
        "active": active,
        "blocked_short_symbols": sorted(
            symbol for (symbol, direction) in (blocked_radar_pairs or {}) if direction == "short"
        ),
        "eligible_count": len(eligible),
        "capture_overflow": max(0, len(eligible) - MAX_EPISODES_PER_FRAME),
        "ledger_limit_hit": len(ledger) > MAX_LEDGER_READ,
        "unavailable_episodes": unavailable_episodes,
        "episodes": [
            {key: payload[key] for key in EPISODE_EVIDENCE_FIELDS}
            for _, payload in eligible[:MAX_EPISODES_PER_FRAME]
        ],
    })
