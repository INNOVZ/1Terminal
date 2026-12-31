"""Scan-local input recording. No network requests beyond the wrapped scan."""
from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata
import platform
import subprocess
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast
from uuid import uuid4

from algotrader.adapters.external.models import MacroSentimentContext
from algotrader.config import Settings
from algotrader.domain.crypto_screener_models import CryptoOpportunity
from algotrader.domain.models import Candle, DerivativesSnapshot, Instrument, Quote, Venue
from algotrader.domain.ports import DerivativesDataPort, MarketDataPort
from algotrader.domain.scan_observations import (
    RecordedCall,
    ScanDecisionJournal,
    ScanRecord,
    decode_value,
    encode_value,
    recorded_call_key,
    snapshot_recorded_value,
)
from algotrader.domain.screener_policy import (
    SCREENING_POLICY_VERSION,
    screening_policy_version_for,
)
from algotrader.infrastructure.scan_archive import canonical_bytes

_DEFAULT_ENCODE_VALUE = encode_value


def _copy_recorded(value: Any) -> Any:
    if encode_value is not _DEFAULT_ENCODE_VALUE:
        return decode_value(encode_value(value))
    return snapshot_recorded_value(value)


class MacroContextSource(Protocol):
    async def get_context(self) -> MacroSentimentContext: ...


def screening_identity(settings: Settings | None = None) -> dict[str, Any]:
    source = Path(__file__).resolve().parents[1]
    hashes = {str(path.relative_to(source)): hashlib.sha256(path.read_bytes()).hexdigest()
              for path in sorted(source.rglob("*.py"))}
    versions = {name: importlib.metadata.version(name) for name in ("atlas-algotrader", "pydantic", "httpx")}
    try:
        revision = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], stderr=subprocess.DEVNULL, timeout=2).decode().strip()
    except (OSError, subprocess.SubprocessError):
        revision = None
    policy_ver = screening_policy_version_for(settings) if settings is not None else SCREENING_POLICY_VERSION
    return {"policy": policy_ver, "source_hash": hashlib.sha256(canonical_bytes(hashes)).hexdigest(),
            "source_files": hashes, "python": platform.python_version(), "packages": versions, "git_revision": revision}


def screening_configuration(settings: Settings) -> dict[str, Any]:
    # Only settings consumed by CryptoOpportunityScreener; never dump operator tokens.
    config: dict[str, Any] = {"excluded_base_assets": settings.excluded_base_assets,
                             "support_resistance_lookback_bars": settings.support_resistance_lookback_bars,
                             "stage2_capacity_rollover_enabled": settings.stage2_capacity_rollover_enabled}
    if settings.bearish_continuation_enabled:
        config["bearish_continuation_enabled"] = True
    if settings.early_recovery_enabled:
        config["early_recovery_enabled"] = True
    if settings.kinetic_ignition_v33_enabled:
        config["kinetic_ignition_v33_enabled"] = True
    if settings.stage2_cap6_tail_seat_enabled:
        config["stage2_cap6_tail_seat_enabled"] = True
    if settings.momentum_emerging_direct_withhold_enabled:
        config["momentum_emerging_direct_withhold_enabled"] = True
    if settings.t10_direct_admission_enabled:
        config["t10_direct_admission_enabled"] = True
    if settings.kinetic_local_base_enabled:
        config["kinetic_local_base_enabled"] = True
    if settings.coil_trigger_15m_enabled:
        config["coil_trigger_15m_enabled"] = True
    if settings.coil_trigger_15m_futures_hold_enabled:
        config["coil_trigger_15m_futures_hold_enabled"] = True
    if settings.coil_trigger_15m_shelf_stop_enabled:
        config["coil_trigger_15m_shelf_stop_enabled"] = True
    if settings.coil_trigger_15m_recovery_graduation_enabled:
        config["coil_trigger_15m_recovery_graduation_enabled"] = True
    if settings.emerging_monitoring_enabled:
        config["emerging_monitoring_enabled"] = True
    if settings.family_activation_enabled:
        config["family_activation_enabled"] = True
    if settings.leadership_flow_ranking_enabled:
        config["leadership_flow_ranking_enabled"] = True
    return config


def supported_screening_configuration(
    config: dict[str, Any],
    *,
    allow_continuation: bool = False,
    allow_early_recovery: bool = False,
    allow_kinetic_v33: bool = False,
    allow_t10: bool = False,
) -> bool:
    """Strict research allowlist including the recorded allocation rollback switch."""
    required = {"excluded_base_assets", "support_resistance_lookback_bars"}
    optional = {"stage2_capacity_rollover_enabled"}
    if allow_continuation:
        optional.add("bearish_continuation_enabled")
    if allow_early_recovery:
        optional.add("early_recovery_enabled")
    if allow_kinetic_v33:
        optional.add("kinetic_ignition_v33_enabled")
    if allow_t10:
        optional.add("t10_direct_admission_enabled")
    return required <= config.keys() <= required | optional and all(
        type(config[key]) is bool for key in optional & config.keys()
    )


class CallTape:
    def __init__(self) -> None:
        self.calls: list[RecordedCall] = []
        self._counts: dict[Any, int] = {}
        self.recording_error: str | None = None

    async def capture(self, method: str, arguments: dict[str, Any], operation: Callable[[], Awaitable[Any]]) -> Any:
        try:
            args = _copy_recorded(arguments)
            key: Any = (method, recorded_call_key(args))
        except Exception as exc:
            self.recording_error = self.recording_error or type(exc).__name__
            args = {}
            key = f"unrecordable:{method}:{len(self.calls)}"
        index = self._counts.get(key, 0)
        self._counts[key] = index + 1
        position = len(self.calls)
        self.calls.append(RecordedCall(method, index, args, error="incomplete"))
        try:
            result = await operation()
        except (Exception, asyncio.CancelledError) as exc:
            self.calls[position] = RecordedCall(method, index, args, error=type(exc).__name__)
            raise
        try:
            copied = _copy_recorded(result)
            self.calls[position] = RecordedCall(method, index, args, copied)
        except Exception as exc:
            self.recording_error = self.recording_error or type(exc).__name__
            self.calls[position] = RecordedCall(method, index, args, error="recording_unavailable")
        return result


class RecordingMarketData:
    def __init__(
        self,
        market: MarketDataPort,
        derivatives: DerivativesDataPort | None,
        tape: CallTape,
        *,
        spot_market: MarketDataPort | None = None,
    ) -> None:
        self.market = market
        self.derivatives = derivatives
        self.spot_market = spot_market
        self.tape = tape
        self.venue = getattr(market, "venue", Venue.BINANCE_USDM)

    async def instruments(self) -> Sequence[Instrument]:
        return cast(Sequence[Instrument], await self.tape.capture("instruments", {}, self.market.instruments))

    async def quotes(self, instruments: Sequence[Instrument]) -> Sequence[Quote]:
        return cast(Sequence[Quote], await self.tape.capture("quotes", {"instruments": tuple(instruments)}, lambda: self.market.quotes(instruments)))

    async def candles(self, instrument: Instrument, interval: str, limit: int) -> Sequence[Candle]:
        return cast(Sequence[Candle], await self.tape.capture("candles", {"instrument": instrument, "interval": interval, "limit": limit}, lambda: self.market.candles(instrument, interval, limit)))

    async def derivatives_snapshot(self, instrument: Instrument) -> DerivativesSnapshot:
        if self.derivatives is None:
            raise ValueError("no derivatives provider")
        provider = self.derivatives
        return cast(DerivativesSnapshot, await self.tape.capture("derivatives_snapshot", {"instrument": instrument}, lambda: provider.derivatives_snapshot(instrument)))

    async def smart_money_positioning(self, instrument: Instrument) -> dict[str, float | str | None] | None:
        fn = getattr(self.derivatives, "smart_money_positioning", None) if self.derivatives is not None else None
        if not callable(fn):
            return None

        async def _safe_pos() -> dict[str, float | str | None] | None:
            try:
                raw = await fn(instrument)
            except Exception:
                return None
            if not isinstance(raw, dict):
                return None
            top_r = raw.get("top_trader_ls_ratio")
            glob_r = raw.get("global_ls_ratio")
            if not isinstance(top_r, (int, float)) or not isinstance(glob_r, (int, float)):
                return None
            prev_top = raw.get("top_trader_prev_6h_ratio")
            prev_glob = raw.get("global_prev_6h_ratio")
            obs_at = raw.get("observed_at")
            oldest_obs_at = raw.get("oldest_observed_at")
            prev_obs_at = raw.get("prev_6h_observed_at")
            return {
                "top_trader_ls_ratio": float(top_r),
                "global_ls_ratio": float(glob_r),
                "top_trader_prev_6h_ratio": float(prev_top) if isinstance(prev_top, (int, float)) else None,
                "global_prev_6h_ratio": float(prev_glob) if isinstance(prev_glob, (int, float)) else None,
                "observed_at": obs_at if isinstance(obs_at, str) else None,
                "oldest_observed_at": oldest_obs_at if isinstance(oldest_obs_at, str) else None,
                "prev_6h_observed_at": prev_obs_at if isinstance(prev_obs_at, str) else None,
            }

        return cast(
            dict[str, float | str | None] | None,
            await self.tape.capture(
                "smart_money_positioning",
                {"instrument": instrument},
                _safe_pos,
            ),
        )

    async def spot_candles(self, instrument: Instrument, interval: str, limit: int) -> Sequence[Candle]:
        if self.spot_market is None:
            return ()
        spot = self.spot_market

        async def _safe_spot() -> Sequence[Candle]:
            try:
                raw = await asyncio.wait_for(spot.candles(instrument, interval, limit), timeout=3.5)
            except Exception:
                return ()
            if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
                return ()
            return tuple(bar for bar in raw if isinstance(bar, Candle))

        return cast(
            Sequence[Candle],
            await self.tape.capture(
                "spot_candles",
                {"instrument": instrument, "interval": interval, "limit": limit},
                _safe_spot,
            ),
        )

    async def record_lf_queued_timeout(self, instrument: Instrument) -> bool:
        """Record that an unstarted leadership-flow finalist task was cancelled by the shared deadline."""
        async def _mark() -> bool:
            return True

        return cast(
            bool,
            await self.tape.capture(
                "lf_queued_timeout",
                {"instrument": instrument},
                _mark,
            ),
        )


class RecordingMacroProvider:
    def __init__(self, provider: MacroContextSource, tape: CallTape) -> None:
        self.provider, self.tape = provider, tape

    async def get_context(self) -> MacroSentimentContext:
        return cast(MacroSentimentContext, await self.tape.capture("macro", {}, self.provider.get_context))


@dataclass(frozen=True, slots=True)
class CapturedScan:
    record: ScanRecord
    opportunities: list[CryptoOpportunity]
    failure: BaseException | None = None
    recording_error: str | None = None


async def capture_scan(
    market: MarketDataPort, derivatives: DerivativesDataPort | None,
    macro: MacroContextSource, settings: Settings, arguments: dict[str, Any],
    *, feature_contract: str = "legacy", spot_market: MarketDataPort | None = None,
    stage2_cap6_cooldown_symbols: frozenset[str] = frozenset(),
) -> CapturedScan:
    from algotrader.application.crypto_screener import CryptoOpportunityScreener

    scan_id, started = str(uuid4()), datetime.now(UTC)
    metadata_error = None
    try:
        identity = await asyncio.to_thread(screening_identity)
        if "policy" in identity:
            identity["policy"] = screening_policy_version_for(settings)
    except Exception as exc:
        metadata_error = type(exc).__name__
        identity = {"recording_error": metadata_error}
    identity["configuration"] = screening_configuration(settings)
    tape = CallTape()
    recorded_market = RecordingMarketData(market, derivatives, tape, spot_market=spot_market)
    journal = ScanDecisionJournal()
    from algotrader.application.continuation_context import ContinuationContext
    context = ContinuationContext(market, tape) if settings.bearish_continuation_enabled else None

    async def _recovery_clock(instrument: Instrument | None) -> datetime:
        # Legacy tape names; acquisition/decision clocks apply to every strategy.
        async def _read_now() -> datetime:
            return datetime.now(UTC)

        if instrument is None:
            return cast(datetime, await tape.capture("early_recovery_publication_time", {}, _read_now))
        return cast(
            datetime,
            await tape.capture("early_recovery_decision_time", {"instrument": instrument}, _read_now),
        )

    screener = CryptoOpportunityScreener(
        settings,
        RecordingMacroProvider(macro, tape),
        evaluated_at=started,
        journal=journal,
        feature_contract=feature_contract,
        continuation_context=context,
        recovery_clock=_recovery_clock,
        stage2_cap6_cooldown_symbols=stage2_cap6_cooldown_symbols,
    )
    result: list[CryptoOpportunity] = []
    failure: BaseException | None = None
    try:
        result = await screener.screen(recorded_market, derivatives_port=recorded_market if derivatives is not None else None, **arguments)
    except (Exception, asyncio.CancelledError) as exc:
        failure = exc
    recording_error = metadata_error or tape.recording_error
    status = "failed" if failure else "incomplete" if recording_error else "complete"
    request = {**arguments, "derivatives_enabled": derivatives is not None}
    if feature_contract != "legacy":
        request["feature_contract"] = feature_contract
    completed_at = datetime.now(UTC)
    decisions_snapshot, opportunities_payload = await asyncio.to_thread(
        lambda: (journal.snapshot(), tuple(opp.as_dict() for opp in result))
    )
    record = ScanRecord(scan_id, started, completed_at, status,
        identity, request, tuple(tape.calls), decisions_snapshot,
        opportunities_payload, dict(screener.scan_counts), journal.cohort,
        error=type(failure).__name__ if failure else recording_error)
    return CapturedScan(record, result, failure, recording_error)
