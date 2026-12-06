"""Attach a bounded shadow context to the existing hourly scan archive."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from algotrader.adapters.external.models import MacroSentimentContext
from algotrader.application.pbu_short_handoff import MAX_SIGNAL_AGE, HandoffInputs, PbuHandoffSignal
from algotrader.domain.models import Candle, DerivativesSnapshot, Quote
from algotrader.domain.scan_observations import ScanRecord
from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore
from algotrader.infrastructure.scan_archive import LocalScanArchive

FRAME_SCHEMA = "pbu-handoff-frame-v1"
DERIVATIVES_FRAME_SCHEMA = "pbu-research-derivatives-v1"
MAX_DERIVATIVES_CAPTURE_SKEW = timedelta(seconds=15)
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


def archived_inputs(
    record: ScanRecord, signal: PbuHandoffSignal,
    *, supplemental_derivatives: DerivativesSnapshot | None = None, supplemental_quote: Quote | None = None,
) -> tuple[HandoffInputs | None, tuple[str, ...]]:
    instrument = next((inst for inst in record.cohort if inst.id.symbol == signal.symbol), None)
    if instrument is None:
        return None, ("contract_absent_from_scan_cohort",)

    quote = None
    macro = None
    derivatives = None
    histories: dict[tuple[str, str], tuple[Candle, ...]] = {}
    for call in record.inputs:
        if call.error is not None:
            continue
        if call.method == "quotes":
            quote = next(
                (q for q in call.result if isinstance(q, Quote) and q.instrument_id == instrument.id),
                quote,
            )
        elif call.method == "macro" and isinstance(call.result, MacroSentimentContext):
            macro = call.result
        else:
            inst = call.arguments.get("instrument")
            if inst is None:
                continue
            if call.method == "derivatives_snapshot" and inst.id == instrument.id:
                if isinstance(call.result, DerivativesSnapshot):
                    derivatives = call.result
            elif call.method == "candles" and inst.id.symbol in {signal.symbol, "BTCUSDT"}:
                histories[(inst.id.symbol, call.arguments["interval"])] = tuple(call.result)

    allocation = next(
        (item for item in record.decisions if item.get("symbol") == signal.symbol
         and item.get("stage") == "selection_evidence"),
        {},
    )
    derivatives = supplemental_derivatives if supplemental_derivatives is not None else derivatives
    quote = supplemental_quote if supplemental_quote is not None else quote
    market_inputs = {
        "quote_missing": quote,
        "derivatives_missing": derivatives,
        "macro_missing": macro,
        "symbol_1h_history_missing": histories.get((signal.symbol, "1h")),
        "symbol_4h_history_missing": histories.get((signal.symbol, "4h")),
        "symbol_1w_history_missing": histories.get((signal.symbol, "1w")),
        "btc_1h_history_missing": histories.get(("BTCUSDT", "1h")),
    }
    missing = tuple(reason for reason, evidence in market_inputs.items() if not evidence)
    if allocation.get("selected") is False:
        missing += ("contract_not_selected_at_stage0",)
    elif allocation.get("selected") is not True:
        missing += ("stage0_allocation_missing",)
    if missing or quote is None or derivatives is None or macro is None:
        return None, missing
    return HandoffInputs(
        instrument=instrument,
        quote=quote,
        derivatives=derivatives,
        candles=(
            histories.get((signal.symbol, "1h"), ()),
            histories.get((signal.symbol, "4h"), ()),
            histories.get((signal.symbol, "1w"), ()),
        ),
        btc_candles=histories.get(("BTCUSDT", "1h"), ()),
        macro=macro,
        is_discovery_tier=not (allocation.get("selected") is True and allocation.get("core") is True),
        coi_score=record.request.get("coi_score"),
    ), ()
