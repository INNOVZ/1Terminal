"""Offline replay through the production screener, with no current-data fallback."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from algotrader.application.scan_recording import screening_identity
from algotrader.config import Settings
from algotrader.domain.models import Venue
from algotrader.domain.scan_observations import (
    SCHEMA_VERSION,
    RecordedCall,
    ScanDecisionJournal,
    ScanRecord,
    recorded_call_key,
)


class ReplayMismatch(ValueError):
    pass


class ReplayTape:
    def __init__(self, calls: tuple[RecordedCall, ...]) -> None:
        self.calls: dict[Any, list[RecordedCall]] = {}
        self.missing = False
        for call in calls:
            self.calls.setdefault((call.method, recorded_call_key(call.arguments)), []).append(call)
        for group in self.calls.values():
            group.sort(key=lambda call: call.index)

    def take(self, method: str, arguments: dict[str, Any]) -> Any:
        group = self.calls.get((method, recorded_call_key(arguments)))
        if not group:
            self.missing = True
            raise ReplayMismatch("missing recorded input")
        call = group.pop(0)
        if call.error:
            if call.error == "CancelledError":
                raise asyncio.CancelledError
            if call.error == "TimeoutError":
                raise TimeoutError("recorded provider timeout")
            raise RuntimeError("recorded provider failure: " + call.error)
        return call.result

    def take_optional(self, method: str, arguments: dict[str, Any], default: Any = None) -> Any:
        key = (method, recorded_call_key(arguments))
        queue = self.calls.get(key)
        if not queue:
            return default
        call = queue.pop(0)
        if not queue:
            self.calls.pop(key, None)
        if call.error is not None:
            if call.error == "CancelledError":
                raise asyncio.CancelledError
            if call.error == "TimeoutError":
                raise TimeoutError("recorded provider timeout")
            return default
        return call.result

    def assert_consumed(self) -> None:
        if self.missing or any(self.calls.values()):
            raise ReplayMismatch("recorded input calls did not match replay")


class ReplayMarket:
    venue = Venue.BINANCE_USDM

    def __init__(self, tape: ReplayTape) -> None:
        self.tape = tape

    async def instruments(self) -> Any:
        return self.tape.take("instruments", {})

    async def quotes(self, instruments: Any) -> Any:
        return self.tape.take("quotes", {"instruments": tuple(instruments)})

    async def candles(self, instrument: Any, interval: str, limit: int) -> Any:
        return self.tape.take("candles", {"instrument": instrument, "interval": interval, "limit": limit})

    async def derivatives_snapshot(self, instrument: Any) -> Any:
        return self.tape.take("derivatives_snapshot", {"instrument": instrument})

    async def smart_money_positioning(self, instrument: Any) -> Any:
        return self.tape.take_optional("smart_money_positioning", {"instrument": instrument}, None)

    async def spot_candles(self, instrument: Any, interval: str, limit: int) -> Any:
        return self.tape.take_optional(
            "spot_candles",
            {"instrument": instrument, "interval": interval, "limit": limit},
            (),
        )

    async def was_lf_queued_timeout(self, instrument: Any) -> bool:
        return bool(self.tape.take_optional("lf_queued_timeout", {"instrument": instrument}, False))

    async def get_context(self) -> Any:
        return self.tape.take("macro", {})


@dataclass(frozen=True)
class ReplayReport:
    matches: bool
    counts: dict[str, int]


async def replay_scan(record: ScanRecord) -> ReplayReport:
    from algotrader.application.crypto_screener import CryptoOpportunityScreener

    if record.schema_version != SCHEMA_VERSION or record.status != "complete":
        raise ReplayMismatch("only supported, complete scans can be replayed")
    settings = Settings(
        **{
            "bearish_continuation_canary_enabled": False,
            "bearish_continuation_enabled": False,
            "early_recovery_enabled": False,
            "kinetic_ignition_v33_enabled": False,
            "stage2_cap6_tail_seat_enabled": False,
            "momentum_emerging_direct_withhold_enabled": False,
            "t10_direct_admission_enabled": False,
            "kinetic_local_base_enabled": False,
            "kinetic_scout_15m_enabled": False,
            "coil_trigger_15m_enabled": False,
            "coil_trigger_15m_futures_hold_enabled": False,
            "coil_trigger_15m_shelf_stop_enabled": False,
            "coil_trigger_15m_recovery_graduation_enabled": False,
            "emerging_monitoring_enabled": False,
            "family_activation_enabled": False,
            "leadership_flow_ranking_enabled": False,
            **record.identity["configuration"],
            "_env_file": None,
        }
    )
    current = await asyncio.to_thread(screening_identity, settings)
    for key in ("policy", "source_hash", "python", "packages"):
        if record.identity.get(key) != current[key]:
            raise ReplayMismatch("replay identity mismatch: " + key)
    tape = ReplayTape(record.inputs)
    market = ReplayMarket(tape)
    journal = ScanDecisionJournal()
    arguments = dict(record.request)
    feature_contract = arguments.pop("feature_contract", "legacy")
    from algotrader.application.continuation_context import ReplayContinuationContext
    context = ReplayContinuationContext(tape) if settings.bearish_continuation_enabled else None

    async def _replay_recovery_clock(instrument: Any) -> Any:
        if instrument is None:
            return tape.take("early_recovery_publication_time", {})
        return tape.take("early_recovery_decision_time", {"instrument": instrument})

    screener = CryptoOpportunityScreener(
        settings,
        market,
        evaluated_at=record.started_at,
        journal=journal,
        feature_contract=feature_contract,
        continuation_context=context,
        recovery_clock=_replay_recovery_clock,
    )
    enabled = arguments.pop("derivatives_enabled")
    result = await screener.screen(market, derivatives_port=market if enabled else None, **arguments)
    tape.assert_consumed()
    decisions_snapshot, opportunities_payload = await asyncio.to_thread(
        lambda: (journal.snapshot(), tuple(item.as_dict() for item in result))
    )
    if (opportunities_payload != record.opportunities or screener.scan_counts != record.counts
        or decisions_snapshot != record.decisions or journal.cohort != record.cohort):
        raise ReplayMismatch("replayed decisions or funnel counts differ")
    return ReplayReport(True, dict(screener.scan_counts))
