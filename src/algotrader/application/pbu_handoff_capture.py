"""Attach a bounded shadow context to the existing hourly scan archive."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from algotrader.adapters.external.models import MacroSentimentContext
from algotrader.application.pbu_short_handoff import (
    MAX_CHECKS_PER_FRAME,
    MAX_SIGNAL_AGE,
    HandoffInputs,
    PbuHandoffSignal,
    utc,
)
from algotrader.domain.models import Candle, DerivativesSnapshot, Instrument, Quote
from algotrader.domain.ports import DerivativesDataPort
from algotrader.domain.scan_observations import ScanRecord
from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore
from algotrader.infrastructure.scan_archive import LocalScanArchive

FRAME_SCHEMA = "pbu-handoff-frame-v1"
DERIVATIVES_FRAME_SCHEMA = "pbu-research-derivatives-v1"
MAX_DERIVATIVES_CAPTURE_SKEW = timedelta(seconds=15)
DERIVATIVES_REQUEST_TIMEOUT = 4.0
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
) -> dict[str, Any]:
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
    frame: dict[str, Any] = {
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
    }
    archive.write_pbu_handoff_frame(scan_id, frame)
    return frame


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


def summarize_derivatives_coverage(
    attempts: Sequence[Mapping[str, Any]],
    *,
    deferred: int = 0,
) -> dict[str, Any]:
    """Summarize supplemental derivatives coverage into explicit M2 audit buckets."""
    reused = 0
    captured = 0
    stale = 0
    unavailable = 0
    for row in attempts:
        status = str(row.get("status") or "")
        if status == "reused_baseline":
            reused += 1
        elif status == "captured":
            captured += 1
        elif status in {
            "derivatives_or_quote_stale_or_unavailable",
            "no_fresh_baseline_quote",
            "capture_window_ended",
        }:
            stale += 1
        else:
            unavailable += 1
    deferred_n = max(0, int(deferred))
    verified = reused + captured
    total = reused + captured + stale + unavailable + deferred_n
    return {
        "reused": reused,
        "captured": captured,
        "stale": stale,
        "unavailable": unavailable,
        "deferred": deferred_n,
        "verified_count": verified,
        "total_eligible": total,
        "verified_coverage_pct": round(verified / total * 100.0, 1) if total > 0 else None,
    }


async def capture_pbu_derivatives_frame(
    archive: LocalScanArchive,
    frame: Mapping[str, Any],
    provider: DerivativesDataPort,
    *,
    quote_provider: Callable[[Instrument], Awaitable[Quote | None]] | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> list[dict[str, Any]]:
    """Repair narrow post-scan derivatives gaps without mutating the baseline Radar scan."""
    clock = now_fn or (lambda: datetime.now(UTC))
    if frame.get("complete") is not True:
        return []
    signals = sorted(
        (
            signal
            for episode in frame.get("episodes", ())
            if (signal := PbuHandoffSignal.from_episode(episode, entry_basis="rejection")) is not None
        ),
        key=lambda signal: (signal.observed_at, signal.symbol, signal.enrolled_at),
    )
    if not signals:
        return []
    baseline = utc(str(frame["baseline_observed_at"]))
    deadline = baseline + MAX_DERIVATIVES_CAPTURE_SKEW
    scan_id = str(frame["scan_id"])
    existing = await asyncio.to_thread(archive.read_pbu_derivatives_frame, scan_id)
    if existing is not None:
        return [{k: v for k, v in row.items() if k not in {"snapshot", "quote"}} for row in existing["attempts"]]
    record = await asyncio.to_thread(archive.read_scan, scan_id)
    if record.status != "complete":
        return []
    unavailable_eps = frame.get("unavailable_episodes") or {}
    attempts: list[dict[str, Any]] = []
    seen_symbols: set[str] = set()
    for signal in signals[:MAX_CHECKS_PER_FRAME]:
        if signal.episode_id in unavailable_eps or signal.symbol in seen_symbols:
            continue
        if not signal.observed_at <= record.started_at <= record.completed_at:
            continue
        seen_symbols.add(signal.symbol)
        row = {"episode_id": signal.episode_id, "symbol": signal.symbol}
        current = clock()
        remaining = (min(deadline, signal.expires_at, signal.observed_at + MAX_SIGNAL_AGE) - current).total_seconds()
        if not baseline <= current or remaining <= 0:
            attempts.append({**row, "status": "capture_window_ended"})
            continue
        inputs, missing = archived_inputs(record, signal)
        if inputs is not None and inputs.derivatives.is_fresh_at(record.completed_at):
            attempts.append({**row, "status": "reused_baseline"})
            continue
        repairable = "derivatives_missing" in missing and set(missing) <= {"derivatives_missing", "quote_missing"}
        if missing and not repairable:
            attempts.append({**row, "status": "other_baseline_inputs_missing", "input_gaps": list(missing)})
            continue
        instrument = next(inst for inst in record.cohort if inst.id.symbol == signal.symbol)
        quote = next(
            (
                q
                for call in reversed(record.inputs)
                if call.method == "quotes" and call.error is None
                for q in call.result
                if isinstance(q, Quote) and q.instrument_id == instrument.id
            ),
            None,
        )
        refresh_quote = (
            quote is None
            or quote.received_at is None
            or quote.received_at.utcoffset() is None
            or quote.exchange_observed_at is None
            or quote.book_observed_at is None
            or quote.ticker_observed_at is None
            or not signal.observed_at <= quote.received_at <= record.completed_at
            or not quote.is_valid_book
            or not quote.is_fresh_at(current, max_age_seconds=60, max_future_seconds=0)
        )
        if refresh_quote and quote_provider is None:
            attempts.append({**row, "status": "no_fresh_baseline_quote"})
            continue
        try:
            async with asyncio.timeout(min(remaining, DERIVATIVES_REQUEST_TIMEOUT)):
                if refresh_quote and quote_provider is not None:
                    quote = await quote_provider(instrument)
                    if quote is None:
                        attempts.append({**row, "status": "quote_refresh_unavailable"})
                        continue
                snapshot = await provider.derivatives_snapshot(instrument)
        except TimeoutError:
            attempts.append({**row, "status": "derivatives_timed_out"})
            continue
        except Exception as exc:
            attempts.append({**row, "status": "derivatives_failed", "error_type": type(exc).__name__})
            continue
        captured = clock()
        if (
            snapshot.observed_at.utcoffset() is None
            or not current <= snapshot.observed_at <= captured <= deadline
            or captured >= signal.expires_at
            or captured - signal.observed_at > MAX_SIGNAL_AGE
            or not snapshot.component_observed_at
            or not snapshot.is_fresh_at(captured)
            or quote is None
            or quote.instrument_id != instrument.id
            or not quote.is_valid_book
            or any(
                stamp is None or stamp.utcoffset() is None or stamp > captured
                for stamp in (
                    quote.received_at,
                    quote.exchange_observed_at,
                    quote.book_observed_at,
                    quote.ticker_observed_at,
                )
            )
            or (refresh_quote and (quote.received_at is None or quote.received_at < current))
            or not quote.is_fresh_at(captured, max_age_seconds=60, max_future_seconds=0)
        ):
            attempts.append({**row, "status": "derivatives_or_quote_stale_or_unavailable"})
            continue
        entry: dict[str, Any] = {
            **row,
            "status": "captured",
            "captured_at": captured.isoformat(),
            "snapshot": snapshot,
        }
        if refresh_quote:
            entry["quote"] = quote
        attempts.append(entry)
    if attempts:
        await asyncio.to_thread(
            archive.write_pbu_derivatives_frame,
            scan_id,
            {
                "schema": DERIVATIVES_FRAME_SCHEMA,
                "scan_id": scan_id,
                "baseline_observed_at": frame["baseline_observed_at"],
                "attempts": attempts,
            },
        )
    return [{k: v for k, v in row.items() if k not in {"snapshot", "quote"}} for row in attempts]
