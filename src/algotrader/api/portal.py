from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import threading
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID, uuid4

if TYPE_CHECKING:
    from algotrader.application.macro_service import MacroIntelligenceService

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi import Path as PathParam
from pydantic import BaseModel, Field

from algotrader.application.auto_watchlist_service import AutoWatchlistService
from algotrader.application.bearish_continuation import publication_inputs_current
from algotrader.application.early_recovery import recovery_publication_inputs_current
from algotrader.application.kinetic_scout_service import KineticScoutService
from algotrader.application.post_blowoff_unwind_watch import PostBlowoffUnwindWatchService
from algotrader.application.radar_service import reconcile_radar_cohort
from algotrader.application.ranked_st2_shadow_service import RankedST2ShadowService
from algotrader.application.scan_recording import screening_configuration, screening_identity
from algotrader.application.shadow_experiments_service import ShadowExperimentsService
from algotrader.application.st2_entry_shadow import check_entry
from algotrader.application.symbol_insights import (
    InsightsBusy,
    SymbolInsights,
    UnknownInsightSymbol,
    analyze_symbol,
)
from algotrader.application.telegram_alerts import (
    RadarAndWatchlistState,
    TelegramAlertService,
)
from algotrader.application.top_gainer_short_watch import TopGainerShortWatchService
from algotrader.application.watchlist_service import WatchlistService
from algotrader.config import Settings, load_settings
from algotrader.domain.auto_watchlist import DEFAULT_G2_WATCH_FAMILIES, AutoWatchStatus
from algotrader.domain.coil_graduation import EXTENDED_COIL_FAMILIES, RECOVERY_GRADUATION_FAMILIES
from algotrader.domain.crypto_screener_models import (
    ScreenerMode,
    calculate_opportunity_win_rate_and_ev,
)
from algotrader.domain.errors import ConfigurationError, VenueError
from algotrader.domain.kinetic_readiness import is_actionable_watchlist_coil
from algotrader.domain.models import Quote
from algotrader.domain.radar_insights import (
    build_decision_evidence_record,
    radar_quote_snapshot,
    record_radar_publication,
)
from algotrader.domain.radar_lifecycle import (
    RadarLifecycleState,
    same_radar_episode,
    should_preserve_in_profit_same_direction_thesis,
)
from algotrader.domain.screener_policy import (
    SCREENING_POLICY_VERSION as SCREENING_POLICY_VERSION,
)
from algotrader.domain.screener_policy import (
    screening_policy_version_for,
)
from algotrader.domain.top_gainer_short_watch import TopGainerWatchPolicy
from algotrader.domain.watchlist_models import WatchlistItem, WatchlistPriority, WyckoffStage
from algotrader.infrastructure.persistence import atomic_write_json
from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore
from algotrader.infrastructure.runtime import Runtime, build_runtime
from algotrader.infrastructure.scan_archive import LocalScanArchive
from algotrader.infrastructure.scout_evidence import (
    CAPTURE_KEY,
    SCHEMA,
    scout_slot,
    write_scout_evidence,
)
from algotrader.infrastructure.telegram_alerts import TelegramAlertStore
from algotrader.infrastructure.top_gainer_short_watch import TopGainerShortWatchStore

portal_router = APIRouter(prefix="/api")

# Global singleton cache for screener results & runtime
_runtime_lock = asyncio.Lock()
_shared_runtime: Runtime | None = None
RADAR_PUBLICATION_VERSION = "radar-v5"
_screener_cache: dict[str, Any] = {}
_cache_timestamp: datetime | None = None
_episode_roster: list[dict[str, Any]] = []
_episode_policy_version: str | None = None
_episode_macro_narrative: str | None = None
_cached_instruments: Any = None
_instruments_lock = asyncio.Lock()
_watchlist_service = WatchlistService()
_auto_watchlist_service: AutoWatchlistService | None = None
_auto_watchlist_backfilled: bool = False
_shadow_experiments_service: ShadowExperimentsService | None = None
_cached_process_source_hash: str | None = None


def _process_source_hash(settings: Settings | None) -> str:
    global _cached_process_source_hash
    if _cached_process_source_hash is None:
        _cached_process_source_hash = str(screening_identity(settings).get("source_hash") or "")
    return _cached_process_source_hash


def _enrich_radar_events_with_evidence(
    events: list[dict[str, Any]],
    settings: Settings,
    *,
    default_route: str,
) -> list[dict[str, Any]]:
    t10_enabled = bool(getattr(settings, "t10_direct_admission_enabled", False))
    return [
        {
            **event,
            "evidence_record": build_decision_evidence_record(
                event,
                t10_enabled=t10_enabled,
                default_route=default_route,
            ),
        }
        for event in events
    ]
_st2_shadow_service: RankedST2ShadowService | None = None
_st2_shadow_task_lock = asyncio.Lock()
_short_watch_lock = asyncio.Lock()
_short_watch_service: TopGainerShortWatchService | None = None
_pbu_watch_lock = asyncio.Lock()
_pbu_watch_init_lock = threading.Lock()
_pbu_watch_service: PostBlowoffUnwindWatchService | None = None
_kinetic_scout_task: asyncio.Task[None] | None = None
_st2_entry_task: asyncio.Task[None] | None = None
_kinetic_scout_service: KineticScoutService | None = None
_telegram_alert_init_lock = threading.Lock()
_telegram_alert_service: TelegramAlertService | None = None


def _live_radar_symbols_from_cache() -> list[str]:
    opps = _screener_cache.get("opportunities")
    if not isinstance(opps, list):
        return []
    return [
        str(o.get("symbol", "")).upper().strip()
        for o in opps
        if isinstance(o, dict) and o.get("symbol")
    ]


def _watchlist_radar_publication(settings: Settings) -> dict[str, str | None]:
    """Summarize live Radar publication state without altering Watchlist membership."""
    pub_status, projected = _project_public_screener_state(settings)
    is_manual_scanning = _screener_task is not None and not _screener_task.done()
    if (
        is_manual_scanning
        and pub_status not in WITHHELD_SCREENER_STATUSES
        and pub_status != "stale"
    ):
        return {"status": "progress", "timestamp": None, "revision": None}
    raw_ts = projected.get("timestamp") if isinstance(projected, dict) else None
    raw_rev = (
        (projected.get("scan_id") or projected.get("timestamp"))
        if isinstance(projected, dict)
        else None
    )
    return {
        "status": pub_status,
        "timestamp": str(raw_ts) if raw_ts else None,
        "revision": str(raw_rev) if raw_rev else None,
    }


def _get_shadow_experiments_service(runtime: Runtime | None = None) -> ShadowExperimentsService:
    global _shadow_experiments_service
    settings = runtime.settings if runtime is not None else load_settings()
    if _shadow_experiments_service is None:
        raw_db_path = getattr(settings, "state_db_path", None)
        db_path = raw_db_path if isinstance(raw_db_path, (str, Path)) else load_settings().state_db_path
        _shadow_experiments_service = ShadowExperimentsService(db_path)
    return _shadow_experiments_service


def _get_st2_shadow_service(runtime: Runtime | None = None) -> RankedST2ShadowService:
    global _st2_shadow_service
    settings = runtime.settings if runtime is not None else load_settings()
    if _st2_shadow_service is None:
        raw_db_path = getattr(settings, "state_db_path", None)
        db_path = raw_db_path if isinstance(raw_db_path, (str, Path)) else load_settings().state_db_path
        _st2_shadow_service = RankedST2ShadowService(
            db_path, base_v3_enabled=getattr(settings, "st2_v3_shadow_enabled", False) is True,
            entry_shadow_enabled=getattr(settings, "st2_entry_shadow_enabled", False) is True,
        )
    return _st2_shadow_service


def _g2_supported_families_for(settings: Settings) -> frozenset[str]:
    if getattr(settings, "coil_trigger_15m_futures_hold_enabled", False) is True:
        fams = (
            RECOVERY_GRADUATION_FAMILIES
            if getattr(settings, "coil_trigger_15m_recovery_graduation_enabled", False) is True
            else EXTENDED_COIL_FAMILIES
        )
        return frozenset(f.value for f in fams)
    return DEFAULT_G2_WATCH_FAMILIES


def _get_auto_watchlist_service(runtime: Runtime | None = None) -> AutoWatchlistService:
    global _auto_watchlist_service, _auto_watchlist_backfilled
    settings = runtime.settings if runtime is not None else load_settings()
    if _auto_watchlist_service is None:
        raw_db_path = getattr(settings, "state_db_path", None)
        db_path = raw_db_path if isinstance(raw_db_path, (str, Path)) else load_settings().state_db_path
        _auto_watchlist_service = AutoWatchlistService(
            db_path,
            emerging_monitoring=getattr(settings, "emerging_monitoring_enabled", False) is True,
            unknown_telemetry_grace_cycles=int(
                getattr(settings, "watchlist_unknown_telemetry_grace_cycles", 0) or 0
            ),
            leadership_flow_ranking_enabled=getattr(
                settings, "leadership_flow_ranking_enabled", False
            )
            is True,
        )
    if not _auto_watchlist_backfilled:
        _auto_watchlist_backfilled = True
        events_dir = Path("data/radar_events")
        with contextlib.suppress(Exception):
            _auto_watchlist_service.backfill_from_radar_events_dir(
                events_dir,
                live_radar_symbols=_live_radar_symbols_from_cache(),
            )
        if getattr(settings, "kinetic_ignition_v33_enabled", False) is True:
            with contextlib.suppress(Exception):
                latest_policy_change_at: datetime | None = None
                if events_dir.is_dir():
                    for p in events_dir.glob("*.json"):
                        with contextlib.suppress(Exception):
                            doc = json.loads(p.read_text(encoding="utf-8"))
                            evs = doc.get("events") or []
                            if any(isinstance(ev, dict) and ev.get("state") == "POLICY_CHANGED" for ev in evs):
                                at_raw = doc.get("at")
                                if isinstance(at_raw, str):
                                    dt = datetime.fromisoformat(at_raw).astimezone(UTC)
                                    if latest_policy_change_at is None or dt > latest_policy_change_at:
                                        latest_policy_change_at = dt
                _auto_watchlist_service.retire_prior_policy_episodes(
                    screening_policy_version_for(settings),
                    policy_activated_at=latest_policy_change_at or datetime(2026, 11, 24, 17, 50, tzinfo=UTC),
                )
    return _auto_watchlist_service


def _get_short_watch_service(runtime: Runtime | None = None) -> TopGainerShortWatchService:
    global _short_watch_service
    if _short_watch_service is None:
        settings = runtime.settings if runtime is not None else load_settings()
        macro_provider = runtime.macro_provider if runtime is not None else None
        store = TopGainerShortWatchStore(settings.state_db_path)
        policy = TopGainerWatchPolicy(
            version="top-gainer-short-watch-v3-liquid-crypto",
            min_quote_volume_24h=settings.top_gainer_short_watch_min_quote_volume_24h,
            min_24h_gain_pct=settings.top_gainer_short_watch_min_24h_gain_pct,
            max_watch_hours=settings.top_gainer_short_watch_max_watch_hours,
        )
        _short_watch_service = TopGainerShortWatchService(
            store, settings, policy=policy, macro_provider=macro_provider
        )
    if runtime is not None:
        _short_watch_service.macro_provider = runtime.macro_provider
    return _short_watch_service


async def _run_short_watch_cycle() -> dict[str, Any]:
    async with _short_watch_lock:
        runtime = await get_portal_runtime()
        service = _get_short_watch_service(runtime)
        return await service.run_cycle(
            runtime.futures_market,
            derivatives_port=runtime.futures_market,
        )


def _get_pbu_watch_service(runtime: Runtime | None = None) -> PostBlowoffUnwindWatchService:
    global _pbu_watch_service
    with _pbu_watch_init_lock:
        if _pbu_watch_service is None:
            settings = runtime.settings if runtime is not None else load_settings()
            store = PostBlowoffUnwindWatchStore(settings.state_db_path)
            top_gainer_store = TopGainerShortWatchStore(settings.state_db_path)
            _pbu_watch_service = PostBlowoffUnwindWatchService(
                store, settings, top_gainer_store=top_gainer_store
            )
        elif runtime is not None:
            _pbu_watch_service.settings = runtime.settings
        return _pbu_watch_service


async def _read_radar_and_watchlist_for_telegram() -> RadarAndWatchlistState | None:
    active_settings = _shared_runtime.settings if _shared_runtime is not None else load_settings()
    pub_status, projected = _project_public_screener_state(active_settings)
    is_manual_scanning = _screener_task is not None and not _screener_task.done()
    raw_opps = projected.get("opportunities") if isinstance(projected, dict) else None
    opps: list[dict[str, Any]] = (
        [o for o in raw_opps if isinstance(o, dict)]
        if pub_status == "current" and isinstance(raw_opps, list)
        else []
    )
    public_live_syms = [
        str(o.get("symbol", "")).upper().strip()
        for o in opps
        if o.get("symbol")
    ]
    wl_payload: dict[str, Any] | None = None
    if pub_status == "current" and not is_manual_scanning:
        rec_enabled = getattr(active_settings, "early_recovery_enabled", False) is True
        auto_watch = await asyncio.to_thread(_get_auto_watchlist_service, _shared_runtime)
        wl_payload = await asyncio.to_thread(
            auto_watch.build_response,
            days=14,
            live_radar_symbols=public_live_syms,
            early_recovery_enabled=rec_enabled,
        )
    return RadarAndWatchlistState(
        radar_status=pub_status,
        is_manual_scanning=is_manual_scanning,
        opportunities=opps,
        watchlist_payload=wl_payload,
    )


async def _read_pbu_for_telegram() -> dict[str, Any] | None:
    service = await asyncio.to_thread(_get_pbu_watch_service, _shared_runtime)
    return await asyncio.to_thread(service.snapshot)


async def _read_st2_for_telegram() -> dict[str, Any] | None:
    service = await asyncio.to_thread(_get_st2_shadow_service, _shared_runtime)
    return await asyncio.to_thread(service.build_momentum_feed, days=14, limit=50)


def _get_telegram_alert_service(settings: Settings | None = None) -> TelegramAlertService:
    global _telegram_alert_service
    active_settings = (
        settings
        if settings is not None
        else (_shared_runtime.settings if _shared_runtime is not None else load_settings())
    )
    with _telegram_alert_init_lock:
        if _telegram_alert_service is None:
            raw_db_path = getattr(active_settings, "state_db_path", None)
            db_path = (
                raw_db_path
                if isinstance(raw_db_path, (str, Path))
                else load_settings().state_db_path
            )
            _telegram_alert_service = TelegramAlertService(
                active_settings,
                TelegramAlertStore(db_path),
                radar_watchlist_provider=_read_radar_and_watchlist_for_telegram,
                pbu_provider=_read_pbu_for_telegram,
                st2_provider=_read_st2_for_telegram,
            )
        return _telegram_alert_service


def start_telegram_alerts(settings: Settings | None = None) -> None:
    """Start background Telegram alert dispatcher when configured (no-op otherwise)."""
    active_settings = (
        settings
        if settings is not None
        else (_shared_runtime.settings if _shared_runtime is not None else load_settings())
    )
    if not active_settings.telegram_alerts_enabled:
        return
    service = _get_telegram_alert_service(active_settings)
    service.start()


def _signal_telegram_radar(include_watchlist: bool) -> None:
    if _telegram_alert_service is None:
        return
    if include_watchlist:
        _telegram_alert_service.notify_radar_and_watchlist()
    else:
        _telegram_alert_service.notify_radar()


def _signal_telegram_watchlist() -> None:
    if _telegram_alert_service is not None:
        _telegram_alert_service.notify_watchlist()


def _signal_telegram_pbu() -> None:
    if _telegram_alert_service is not None:
        _telegram_alert_service.notify_pbu()


def _signal_telegram_st2() -> None:
    if _telegram_alert_service is not None:
        _telegram_alert_service.notify_st2()


async def _run_pbu_watch_cycle() -> dict[str, Any]:
    async with _pbu_watch_lock:
        runtime = await get_portal_runtime()
        if not runtime.settings.post_blowoff_unwind_watch_enabled:
            return {
                "status": "disabled",
                "enabled": False,
                "shadow_only": True,
                "live_radar_unaffected": True,
            }
        service = await asyncio.to_thread(_get_pbu_watch_service, runtime)
        cycle_result = await service.run_cycle(
            runtime.futures_market,
            derivatives_port=runtime.futures_market,
        )
        _signal_telegram_pbu()
        return cycle_result


async def get_portal_runtime(settings: Settings | None = None) -> Runtime:
    global _shared_runtime
    async with _runtime_lock:
        if _shared_runtime is None:
            _shared_runtime = await build_runtime(settings or load_settings())
        return _shared_runtime


class AddWatchlistRequest(BaseModel):
    symbol: str = Field(min_length=2, max_length=20, pattern=r"^[A-Za-z0-9_]+$")
    name: str = Field(default="", max_length=120)
    sector: str = Field(default="DeFi / Altcoins", max_length=120)
    stage: str = Field(default="Phase C: Spring / Shakeout Test", max_length=120)
    timeframe: str = Field(default="1–3 Days", max_length=60)
    current_price: float = Field(default=0.0, ge=0.0, le=1e12, allow_inf_nan=False)
    trigger_price: float = Field(default=0.0, ge=0.0, le=1e12, allow_inf_nan=False)
    support_price: float = Field(default=0.0, ge=0.0, le=1e12, allow_inf_nan=False)
    invalidation_price: float = Field(default=0.0, ge=0.0, le=1e12, allow_inf_nan=False)
    target_1: float = Field(default=0.0, ge=0.0, le=1e12, allow_inf_nan=False)
    target_2: float = Field(default=0.0, ge=0.0, le=1e12, allow_inf_nan=False)
    distance_to_trigger_pct: float = Field(default=0.0, ge=0.0, le=1e6, allow_inf_nan=False)
    score: float = Field(default=60.0, ge=0.0, le=100.0, allow_inf_nan=False)
    thesis: str = Field(default="", max_length=2000)
    checklist_passed: int = Field(default=5, ge=0, le=10)
    checklist_total: int = Field(default=5, ge=1, le=10)
    priority: str = Field(default="HIGH", max_length=32)
    notes: str = Field(default="", max_length=2000)


class UpdateNotesRequest(BaseModel):
    notes: str = Field(min_length=0, max_length=1000)


class BatchAuditWatchlistRequest(BaseModel):
    items: list[AddWatchlistRequest] = Field(default_factory=list, max_length=25)
    refresh: bool = False


_is_refreshing: bool = False


def _enrich_opp_with_win_rate(opp: dict[str, Any]) -> dict[str, Any]:
    if "estimated_win_rate_pct" not in opp or "expected_value_r" not in opp:
        try:
            score_val = Decimal(str(opp.get("score", 65.0)))
        except Exception:
            score_val = Decimal("65.0")
        checklist = opp.get("checklist", [])
        checklist_passed = (
            sum(1 for c in checklist if isinstance(c, dict) and c.get("passed")) if checklist else 4
        )
        checklist_total = len(checklist) if checklist else 5
        rr_raw = opp.get("risk_reward_ratio", 3.0)
        try:
            rr_val = Decimal(str(rr_raw))
        except Exception:
            rr_val = Decimal("3.0")
        taker_raw = opp.get("taker_buy_sell_ratio") or opp.get("taker_ratio")
        try:
            taker_val = Decimal(str(taker_raw)) if taker_raw and taker_raw != "N/A" else None
        except Exception:
            taker_val = None

        win_rate, ev_r = calculate_opportunity_win_rate_and_ev(
            setup_label=str(opp.get("setup_label", "COIL_SPRING_LONG")),
            score=score_val,
            checklist_passed=checklist_passed,
            checklist_total=checklist_total,
            risk_reward_ratio=rr_val,
            taker_ratio=taker_val,
        )
        opp["estimated_win_rate_pct"] = str(win_rate)
        opp["expected_value_r"] = str(ev_r)
    return opp


def _get_fresh_baseline_opportunities() -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "timestamp": now.isoformat(),
        "total_scanned": 0,
        "qualifying_count": 0,
        "macro_narrative": "Awaiting initial live algorithmic scan across Binance universe...",
        "opportunities": [],
    }


_PRIVATE_CACHE_KEYS = frozenset({"_prior_episodes", "_prior_policy_version"})
WITHHELD_SCREENER_STATUSES = frozenset({
    "scan_failed", "degraded_zero_usable_inputs", "startup_revalidation_required",
})


def _strip_private_cache_keys(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k not in _PRIVATE_CACHE_KEYS}


def _get_prior_episodes_for_reconciliation() -> tuple[list[dict[str, Any]], str | None]:
    """Return active episode roster across both healthy and failed/degraded cycles."""
    if not _screener_cache:
        return [], None
    status = _screener_cache.get("data_status")
    if status in WITHHELD_SCREENER_STATUSES:
        if _episode_roster:
            return list(_episode_roster), _episode_policy_version
        return [], None
    if isinstance(_screener_cache.get("opportunities"), list) and _screener_cache["opportunities"]:
        return (
            list(_screener_cache["opportunities"]),
            cast(str | None, _screener_cache.get("screening_policy_version")),
        )
    return [], None


def _snapshot_episode_roster_from_cache() -> None:
    """Preserve prior active episodes in private memory before replacing public cache on outage."""
    global _episode_roster, _episode_policy_version, _episode_macro_narrative
    status = _screener_cache.get("data_status")
    if (
        status not in WITHHELD_SCREENER_STATUSES
        and isinstance(_screener_cache.get("opportunities"), list)
        and _screener_cache["opportunities"]
    ):
        _episode_roster = list(_screener_cache["opportunities"])
        _episode_policy_version = cast(
            str | None, _screener_cache.get("screening_policy_version")
        )
        if _screener_cache.get("macro_narrative"):
            _episode_macro_narrative = str(_screener_cache["macro_narrative"])


def warm_screener_cache(path: Path | str = "data/screener_latest.json") -> dict[str, Any] | None:
    """Pre-populates the in-memory screener cache and private episode roster from disk on cold start.

    Disk episodes are historical evidence, never current boot-time qualifications. Even a
    healthy file may precede an outage whose failure envelope could not be written.
    """
    global _screener_cache, _cache_timestamp
    global _episode_roster, _episode_policy_version, _episode_macro_narrative
    global _consecutive_scan_failures, _last_scan_error
    p = Path(path)
    if p.exists():
        try:
            raw = p.read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, dict) and (
                "opportunities" in data or "data_status" in data
            ):
                status = data.get("data_status")
                if status in WITHHELD_SCREENER_STATUSES:
                    prior_eps = data.get("_prior_episodes")
                    if isinstance(prior_eps, list):
                        _episode_roster = list(prior_eps)
                        _episode_policy_version = cast(
                            str | None,
                            data.get("_prior_policy_version")
                            or data.get("screening_policy_version"),
                        )
                    _consecutive_scan_failures = max(
                        1, int(data.get("consecutive_scan_failures", 1))
                    )
                    if data.get("last_scan_error"):
                        _last_scan_error = str(data["last_scan_error"])
                elif isinstance(data.get("opportunities"), list):
                    _episode_roster = list(data["opportunities"])
                    _episode_policy_version = cast(
                        str | None, data.get("screening_policy_version")
                    )
                    if data.get("macro_narrative"):
                        _episode_macro_narrative = str(data["macro_narrative"])

                _screener_cache = _strip_private_cache_keys(data)
                if status not in WITHHELD_SCREENER_STATUSES:
                    _screener_cache.update({
                        "data_status": "startup_revalidation_required",
                        "stale": True,
                        "stale_reason": "restart_requires_live_revalidation",
                        "macro_narrative": "Saved episodes await live re-verification after restart.",
                        "opportunities": [],
                        "qualifying_count": 0,
                    })
                _cache_timestamp = None
                ts_str = _screener_cache.get("timestamp")
                if isinstance(ts_str, str) and ts_str:
                    with contextlib.suppress(Exception):
                        _cache_timestamp = datetime.fromisoformat(ts_str)
                return _screener_cache
        except Exception:
            pass
    return None


# Screener background and on-demand execution state
_screener_task: asyncio.Task[dict[str, Any]] | None = None
_screener_task_lock = asyncio.Lock()
_scan_execution_lock = asyncio.Lock()
_last_scan_attempted_at: datetime | None = None
_last_scan_succeeded_at: datetime | None = None
_last_scan_error: str | None = None
_consecutive_scan_failures: int = 0
_last_manual_refresh_at: datetime | None = None
MANUAL_REFRESH_COOLDOWN_SECONDS: float = 60.0


def screener_cache_ttl_seconds(interval_hours: int) -> float:
    """Maximum allowed age for published radar qualifications before withholding as stale."""
    return float(max(1, interval_hours) * 2 * 3600 + 900)


def _resolve_cache_timestamp(cache: dict[str, Any]) -> datetime | None:
    ts_raw = cache.get("timestamp")
    if isinstance(ts_raw, str) and ts_raw:
        try:
            parsed = datetime.fromisoformat(ts_raw)
            return parsed if parsed.tzinfo is not None else None
        except ValueError:
            return None
    if _cache_timestamp is not None and _cache_timestamp.tzinfo is not None:
        return _cache_timestamp
    return None


def is_screener_cache_stale(
    settings: Settings | None = None,
    now: datetime | None = None,
) -> bool:
    """Returns True when the current cached publication is expired or lacks a valid timestamp."""
    if not _screener_cache:
        return False
    cache_ts = _resolve_cache_timestamp(_screener_cache)
    if cache_ts is None:
        return True
    active_settings = settings or (_shared_runtime.settings if _shared_runtime is not None else load_settings())
    ttl = screener_cache_ttl_seconds(active_settings.screener_interval_hours)
    ref_now = now or datetime.now(UTC)
    age = (ref_now - cache_ts).total_seconds()
    return age < -300.0 or age > ttl


def _project_public_screener_state(
    settings: Settings,
    now: datetime | None = None,
) -> tuple[str, dict[str, Any]]:
    """Single authoritative publication projection shared by /screener/live and /chart/{symbol}.

    Enforces screening_policy_version, radar_lifecycle_version, operational failure/degraded
    withholding, cache freshness TTL, and disabled-continuation rollback identically everywhere.
    """
    active_policy_ver = screening_policy_version_for(settings)
    if (
        not _screener_cache
        or _screener_cache.get("radar_lifecycle_version") != RADAR_PUBLICATION_VERSION
        or _screener_cache.get("screening_policy_version") != active_policy_ver
    ):
        return "needs_refresh", {}

    cache_status = _screener_cache.get("data_status")
    if cache_status in WITHHELD_SCREENER_STATUSES:
        failed_payload = _strip_private_cache_keys(_screener_cache)
        failed_payload["opportunities"] = []
        failed_payload["qualifying_count"] = 0
        failed_payload["is_scanning"] = False
        failed_payload["stale"] = True
        return str(cache_status), failed_payload

    if is_screener_cache_stale(settings, now=now):
        stale_ts = _screener_cache.get("timestamp")
        return "stale", {
            "timestamp": stale_ts or datetime.now(UTC).isoformat(),
            "total_scanned": 0,
            "qualifying_count": 0,
            "data_status": "stale",
            "stale": True,
            "stale_reason": "cache_ttl_exceeded",
            "screening_policy_version": active_policy_ver,
            "radar_lifecycle_version": RADAR_PUBLICATION_VERSION,
            "macro_narrative": "Cached qualifications expired past freshness TTL; awaiting fresh live scan.",
            "opportunities": [],
            "is_scanning": False,
        }

    result = _strip_private_cache_keys(_screener_cache)
    result.setdefault("data_status", "current")
    result.setdefault("stale", False)
    opps = list(result.get("opportunities", []))
    if any(o.get("setup_label") == "BREAKDOWN_RETEST_SHORT" for o in opps):
        if getattr(settings, "bearish_continuation_enabled", False) is not True:
            # A rollback also withholds previously cached experimental cards across all routes.
            opps = [o for o in opps if o.get("setup_label") != "BREAKDOWN_RETEST_SHORT"]
    if any(o.get("setup_label") == "RECOVERY_RECLAIM_LONG" for o in opps):
        if getattr(settings, "early_recovery_enabled", False) is not True:
            opps = [o for o in opps if o.get("setup_label") != "RECOVERY_RECLAIM_LONG"]
    result["opportunities"] = opps
    result["qualifying_count"] = len(opps)
    return "current", result


async def _persist_degraded_state(
    *,
    data_status: str,
    stale_reason: str,
    error_message: str,
    macro_narrative: str,
    scan_counts: dict[str, Any] | None = None,
    scan_id: str | None = None,
    scan_archive: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a failed or zero-usable-input scan while preserving private episode continuity."""
    global _screener_cache, _cache_timestamp, _last_scan_error, _consecutive_scan_failures
    _snapshot_episode_roster_from_cache()
    _last_scan_error = error_message
    _consecutive_scan_failures += 1
    failed_at = datetime.now(UTC)

    active_settings = _shared_runtime.settings if _shared_runtime is not None else load_settings()
    public_payload: dict[str, Any] = {
        "timestamp": failed_at.isoformat(),
        "total_scanned": 0,
        "qualifying_count": 0,
        "data_status": data_status,
        "stale": True,
        "stale_reason": stale_reason,
        "last_scan_error": error_message,
        "consecutive_scan_failures": _consecutive_scan_failures,
        "screening_policy_version": screening_policy_version_for(active_settings),
        "radar_lifecycle_version": RADAR_PUBLICATION_VERSION,
        "macro_narrative": macro_narrative,
        "opportunities": [],
    }
    if scan_counts is not None:
        public_payload["scan_counts"] = scan_counts
    if scan_id is not None:
        public_payload["scan_id"] = scan_id
    if scan_archive is not None:
        public_payload["scan_archive"] = scan_archive

    _screener_cache = public_payload
    _cache_timestamp = failed_at

    # Persist the operational failure envelope + private episode roster atomically so a restart
    # never resurrects pre-failure cards as current and retains episode continuity on recovery.
    disk_envelope = {
        **public_payload,
        "_prior_episodes": list(_episode_roster),
        "_prior_policy_version": _episode_policy_version,
    }
    try:
        cache_file = Path("data/screener_latest.json")
        await asyncio.to_thread(atomic_write_json, cache_file, disk_envelope)
        public_payload["cache_persisted"] = True
    except Exception:
        public_payload["cache_persisted"] = False

    return dict(public_payload)


def _require_operator_auth(authorization: str | None) -> None:
    """Enforces constant-time Bearer operator authentication for privileged control/write routes."""
    try:
        token = load_settings().require_operator_token()
    except ConfigurationError as exc:
        raise HTTPException(
            status_code=503, detail="Operator authentication is not configured"
        ) from exc
    if authorization is None or not secrets.compare_digest(
        authorization.encode(), f"Bearer {token}".encode()
    ):
        raise HTTPException(status_code=401, detail="Operator authentication required")


async def _flush_core_shadow_observations(job: dict[str, Any]) -> None:
    """Persist Core scan shadow receipts outside `_scan_execution_lock` with a tight timeout."""
    with contextlib.suppress(Exception):
        runtime = job["runtime"]
        auto_watch = _get_auto_watchlist_service(runtime)
        shadow_svc = _get_shadow_experiments_service(runtime)
        recent_eps = await asyncio.wait_for(
            asyncio.to_thread(auto_watch.list_episodes, days=3, now=job["now"]),
            timeout=0.75,
        )
        await asyncio.wait_for(
            asyncio.to_thread(
                shadow_svc.record_scan_observations,
                scan_id=job["scan_id"],
                now=job["now"],
                published_radar=job["published_radar"],
                pre_ignition_coils=job["pre_ignition_coils"],
                stage1_candles_1h=job["stage1_candles_1h"],
                recent_episodes=recent_eps,
                blocked_radar_pairs=job["blocked_radar_pairs"],
                all_verified_longs=job["all_verified_longs"],
                stage2_regime_tail_shadow=job.get("stage2_regime_tail_shadow"),
                leadership_flow_shadow=job.get("leadership_flow_shadow"),
                dropped_watchlist_coils=job.get("dropped_watchlist_coils") or (),
            ),
            timeout=1.0,
        )


async def _observe_st2_shadow_from_archive(runtime: Runtime, scan_id: str) -> None:
    """Observe a completed scan archive with `ranked-st2-observer-v2` off-lock and off-thread.

    Zero extra Binance calls, zero live Radar/Watchlist writes, zero impact on `_scan_execution_lock`.
    """
    with contextlib.suppress(Exception):
        async with _st2_shadow_task_lock:
            st2_svc = _get_st2_shadow_service(runtime)
            await asyncio.wait_for(
                asyncio.to_thread(
                    st2_svc.observe_archived_scan,
                    runtime.settings.research_archive_dir,
                    scan_id,
                ),
                timeout=15.0,
            )
            _signal_telegram_st2()


async def _do_crypto_screen(
    mode: str = "all",
    min_score: float = 50.0,
    max_symbols: int = 320,
) -> dict[str, Any]:
    global _screener_cache, _cache_timestamp, _is_refreshing
    shadow_job: dict[str, Any] = {}
    async with _scan_execution_lock:
        result = await _do_crypto_screen_locked(
            mode=mode,
            min_score=min_score,
            max_symbols=max_symbols,
            shadow_out=shadow_job,
        )
    if shadow_job.get("scan_id"):
        asyncio.create_task(_flush_core_shadow_observations(shadow_job))
    if shadow_job.get("st2_scan_id") and shadow_job.get("st2_runtime") is not None:
        asyncio.create_task(
            _observe_st2_shadow_from_archive(
                shadow_job["st2_runtime"],
                str(shadow_job["st2_scan_id"]),
            )
        )
    return result


async def _do_crypto_screen_locked(
    mode: str = "all",
    min_score: float = 50.0,
    max_symbols: int = 320,
    shadow_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    global _screener_cache, _cache_timestamp, _is_refreshing, _cached_instruments
    global _episode_roster, _episode_policy_version, _episode_macro_narrative
    global _last_scan_attempted_at, _last_scan_succeeded_at, _last_scan_error, _consecutive_scan_failures
    _is_refreshing = True
    _last_scan_attempted_at = datetime.now(UTC)
    try:
        runtime = await get_portal_runtime()
        settings = runtime.settings
        screener_mode = ScreenerMode(mode.lower())

        futures = runtime.futures_market
        cap6_cooldown_syms: frozenset[str] = frozenset()
        if getattr(settings, "stage2_cap6_tail_seat_enabled", False) is True:
            with contextlib.suppress(Exception):
                cap6_cooldown_syms = await asyncio.wait_for(
                    asyncio.to_thread(
                        _get_shadow_experiments_service(runtime).recent_cap6_tail_symbols,
                        now=datetime.now(UTC),
                    ),
                    timeout=0.5,
                )
        run = await runtime.run_crypto_scan(
            settings=settings,
            min_score=Decimal(str(min_score)),
            max_symbols=max_symbols,
            mode=screener_mode,
            top_n=None,
            feature_contract="discovery_v2",
            stage2_cap6_cooldown_symbols=cap6_cooldown_syms,
        )
        opportunities = run.opportunities
        counts = run.counts or {}
        attempted_cnt = int(counts.get("attempted", 0))
        selected_cnt = int(counts.get("selected", 0))
        failed_cnt = int(counts.get("failed", 0))
        evaluated_cnt = int(counts.get("evaluated", 0))
        if (
            (attempted_cnt > 0 or selected_cnt > 0 or failed_cnt > 0)
            and evaluated_cnt == 0
            and not opportunities
        ):
            return await _persist_degraded_state(
                data_status="degraded_zero_usable_inputs",
                stale_reason="all_inputs_unavailable",
                error_message="All market inputs failed or were unavailable (evaluated=0)",
                macro_narrative="Live scan degraded: 0 usable market inputs evaluated.",
                scan_counts=counts,
                scan_id=run.receipt.scan_id,
                scan_archive=run.receipt.as_dict(),
            )

        inst_map = {opp.instrument.id.symbol: opp.instrument for opp in opportunities}
        opps_list: list[dict[str, Any]] = []

        if opportunities:
            # Runtime applies the shared publication policy and desk ranking.
            # ALFA v3.7 (P0-2): Keep ON_RADAR and WATCHLIST_COIL in disjoint [:16] lanes so
            # passive Watchlist coils never crowd out live ON_RADAR breakouts before routing.
            verified_opps = [
                opp
                for opp in opportunities
                if len(opp.checklist) == 5 and all(item[1] is True for item in opp.checklist)
            ]
            radar_picks = [
                opp
                for opp in verified_opps
                if getattr(opp, "publication_lane", "ON_RADAR") != "WATCHLIST_COIL"
            ][:16]
            coil_picks = [
                opp
                for opp in verified_opps
                if getattr(opp, "publication_lane", "ON_RADAR") == "WATCHLIST_COIL"
            ][:16]
            top_picks = radar_picks + coil_picks

            # Pre-fetch 1H candles for top opportunities concurrently (ALFA v3.7 P0-4: reuse Stage-1 candles first!)
            stage1_1h = getattr(run, "stage1_candles_1h", None) or {}
            candle_sem = asyncio.Semaphore(10)

            async def _fetch_pick_candles(opp: Any) -> dict[str, Any]:
                opp_dict = cast(dict[str, Any], opp.as_dict())
                if opp_dict.get("candles"):
                    return opp_dict
                sym = opp.instrument.id.symbol
                cached_1h = stage1_1h.get(sym)
                if cached_1h:
                    opp_dict["candles"] = [
                        {
                            "time": int(c.closed_at.timestamp()),
                            "open": float(c.open),
                            "high": float(c.high),
                            "low": float(c.low),
                            "close": float(c.close),
                            "volume": float(c.volume),
                        }
                        for c in cached_1h[-250:]
                        if c.closed
                    ]
                    return opp_dict
                inst = inst_map.get(sym)
                candles_payload = []
                if inst:
                    try:
                        async with candle_sem:
                            raw_candles = await asyncio.wait_for(
                                futures.candles(inst, "1h", 250), timeout=3.0
                            )
                            candles_payload = [
                                {
                                    "time": int(c.closed_at.timestamp()),
                                    "open": float(c.open),
                                    "high": float(c.high),
                                    "low": float(c.low),
                                    "close": float(c.close),
                                    "volume": float(c.volume),
                                }
                                for c in raw_candles
                                if c.closed
                            ]
                    except Exception:
                        pass
                opp_dict["candles"] = candles_payload
                return opp_dict

            pick_dicts = await asyncio.gather(*(_fetch_pick_candles(opp) for opp in top_picks))
            opps_list = list(pick_dicts)
        else:
            opps_list = []

        # Deduplicate by base asset preserving order (retaining single canonical contract per token)
        v33_kinetic_on = getattr(settings, "kinetic_ignition_v33_enabled", False) is True
        blocked_radar_pairs: dict[tuple[str, str], str] = {}
        watchlist_vetoes_known = not v33_kinetic_on
        if v33_kinetic_on:
            with contextlib.suppress(Exception):
                blocked_radar_pairs = _get_auto_watchlist_service(runtime).blocked_from_radar_symbols(
                    now=datetime.now(UTC),
                    cooldown_hours=12.0,
                )
                watchlist_vetoes_known = True
        pre_ignition_coils: list[dict[str, Any]] = []
        dropped_watchlist_coils: list[dict[str, Any]] = []
        seen_bases: set[str] = set()
        deduped_opps: list[dict[str, Any]] = []
        for o in opps_list:
            if o.get("setup_label") == "BREAKDOWN_RETEST_SHORT" and not publication_inputs_current(
                o.get("continuation_evidence"), datetime.now(UTC)
            ):
                continue
            if o.get("setup_label") == "RECOVERY_RECLAIM_LONG" and (
                getattr(settings, "early_recovery_enabled", False) is not True
                or not recovery_publication_inputs_current(
                    o.get("recovery_evidence"), datetime.now(UTC)
                )
            ):
                continue
            checklist = o.get("checklist")
            if not (
                isinstance(checklist, list)
                and len(checklist) == 5
                and all(isinstance(item, dict) and item.get("passed") is True for item in checklist)
            ):
                continue
            sym = str(o.get("symbol", ""))
            direction_key = str(o.get("direction", "long")).lower().strip()
            if v33_kinetic_on and (sym.upper().strip(), direction_key) in blocked_radar_pairs:
                # Allow a single trigger-breakout graduation (`graduation_count == 0`) if a 4/5 WATCHLIST
                # episode genuinely breaks its trigger_price with ON_RADAR kinetic ignition; block all passive re-entry!
                allow_breakout_grad = False
                if (
                    blocked_radar_pairs.get((sym.upper().strip(), direction_key)) == "demoted_watchlist_locked"
                    and o.get("publication_lane") != "WATCHLIST_COIL"
                ):
                    with contextlib.suppress(Exception):
                        cur_px = Decimal(str(o.get("current_price") or "0"))
                        for wl_ep in _get_auto_watchlist_service(runtime).list_episodes(days=3, now=datetime.now(UTC)):
                            if (getattr(runtime.settings,"emerging_monitoring_enabled",False) is True
                                    and wl_ep.setup_label == "MOMENTUM_EMERGING_LONG"):
                                from algotrader.domain.requalification import (
                                    frozen_requalification_candidate,
                                )
                                restored = frozen_requalification_candidate(wl_ep, o, datetime.now(UTC))
                                if restored is not None:
                                    o.update(restored)
                                    allow_breakout_grad = True
                                    break
                                continue
                            if (
                                wl_ep.symbol.upper().strip() == sym.upper().strip()
                                and wl_ep.direction.lower().strip() == direction_key
                                and wl_ep.status.value == "WATCHLIST"
                                and wl_ep.graduation_count == 0
                                and wl_ep.trigger_price is not None
                                and wl_ep.trigger_price > Decimal("0")
                                and cur_px >= wl_ep.trigger_price * Decimal("0.992")
                            ):
                                allow_breakout_grad = True
                                break
                if not allow_breakout_grad:
                    continue
            if v33_kinetic_on and o.get("publication_lane") == "WATCHLIST_COIL":
                if is_actionable_watchlist_coil(o):
                    pre_ignition_coils.append(o)
                else:
                    dropped_watchlist_coils.append(o)
                continue
            base = o.get("base_asset") or sym.removesuffix("USDT").removesuffix("USDC")
            if base and base not in seen_bases:
                seen_bases.add(base)
                o["radar_origin"] = "fresh"
                o.setdefault("origin_scan_id", run.receipt.scan_id)
                o.setdefault("discovery_price", o.get("current_price"))
                o.setdefault("radar_status", RadarLifecycleState.FRESH_COIL.value)
                o.setdefault("radar_status_label", "FRESH COIL")
                raw_cl = o.get("checklist") or []
                if isinstance(raw_cl, list) and raw_cl:
                    passed_cnt = sum(1 for c in raw_cl if isinstance(c, dict) and c.get("passed"))
                    failed_list = [
                        str(c.get("title", ""))
                        for c in raw_cl
                        if isinstance(c, dict) and not c.get("passed")
                    ]
                    o.setdefault("gates_passed", passed_cnt)
                    o.setdefault("gates_total", len(raw_cl))
                    o.setdefault("failed_gates", failed_list)
                else:
                    o.setdefault("gates_passed", 0)
                    o.setdefault("gates_total", 5)
                    o.setdefault("failed_gates", [])
                deduped_opps.append(o)

        from algotrader.application.opportunity_transition_store import attach_transition_evidence
        await asyncio.to_thread(attach_transition_evidence,deduped_opps,getattr(settings,"state_db_path",None),
                                screening_policy_version_for(settings))
        active_policy_ver = screening_policy_version_for(settings)
        cached_prior, prior_policy_ver = _get_prior_episodes_for_reconciliation()
        prior_policy_current = prior_policy_ver == active_policy_ver
        prior_by_base = {
            str(
                p.get("base_asset")
                or str(p.get("symbol", "")).removesuffix("USDT").removesuffix("USDC")
            ): p
            for p in cached_prior if prior_policy_current
        }
        for fresh in deduped_opps:
            base = str(
                fresh.get("base_asset")
                or str(fresh.get("symbol", "")).removesuffix("USDT").removesuffix("USDC")
            )
            prev = prior_by_base.get(base)
            if not fresh.get("requalification_evidence"):
                fresh["first_seen_at"] = fresh.get("evaluated_at")
            same_active_direction = (
                v33_kinetic_on
                and prev is not None
                and prev.get("symbol") == fresh.get("symbol")
                and prev.get("direction") == fresh.get("direction")
                and prev.get("setup_label") not in ("BREAKDOWN_RETEST_SHORT", "RECOVERY_RECLAIM_LONG")
                and fresh.get("setup_label") not in ("BREAKDOWN_RETEST_SHORT", "RECOVERY_RECLAIM_LONG")
            )
            if prev and (same_radar_episode(prev, fresh) or same_active_direction):
                fresh["first_seen_at"] = prev.get("first_seen_at") or prev.get("evaluated_at")
                if prev.get("radar_triggered_at"):
                    fresh["radar_triggered_at"] = prev["radar_triggered_at"]
        now = datetime.now(UTC)
        radar_events: list[dict[str, Any]] = []

        # Reconcile previously discovered radar candidates so active trades (AT_ENTRY_ZONE,
        # IN_ACTIVE_TRADE, ACTIVE_COIL) are retained until they hit stop loss or final target.
        prior_opps = cached_prior if prior_policy_current else []
        if not prior_policy_current:
            radar_events.extend(
                {
                    "symbol": candidate.get("symbol"), "at": now.isoformat(),
                    "state": "POLICY_CHANGED", "retained": False,
                    "reason": "screening_policy_changed_requires_fresh_qualification",
                    "candidate": {k: v for k, v in candidate.items() if k != "candles"},
                }
                for candidate in cached_prior
            )
        stage0_quotes = getattr(run, "stage0_quotes", None) or None
        publication_quotes: dict[str, Quote] = {}
        raw_retained_prior = await reconcile_radar_cohort(
            prior_opportunities=prior_opps,
            seen_bases=set(),
            futures=futures,
            events=radar_events,
            bearish_continuation_enabled=getattr(settings, "bearish_continuation_enabled", False) is True,
            early_recovery_enabled=getattr(settings, "early_recovery_enabled", False) is True,
            additional_instruments=[inst_map[o["symbol"]] for o in deduped_opps
                                    if o.get("symbol") in inst_map],
            quote_sink=publication_quotes,
            preloaded_quotes=stage0_quotes,
        )
        retained_prior: list[dict[str, Any]] = []
        for p in raw_retained_prior:
            failed_g = p.get("failed_gates") or []
            first_seen_raw = p.get("first_seen_at") or p.get("evaluated_at")
            age_hours = float("inf")
            if isinstance(first_seen_raw, str) and first_seen_raw:
                with contextlib.suppress(ValueError, TypeError):
                    discovered_at = datetime.fromisoformat(first_seen_raw)
                    if discovered_at.tzinfo is not None and discovered_at <= now:
                        age_hours = (now - discovered_at).total_seconds() / 3600.0
            checklist = p.get("checklist") or []
            gates_verified = (
                p.get("radar_data_status") == "current"
                and len(checklist) == 5
                and all(item.get("passed") is True and item.get("status", "passed") == "passed"
                        for item in checklist)
            )
            if failed_g or not gates_verified:
                radar_events.append(
                    {
                        "symbol": p.get("symbol"),
                        "at": now.isoformat(),
                        "state": "INVALIDATED" if failed_g else "DATA_UNAVAILABLE",
                        "retained": False,
                        "reason": "radar_gates_degraded" if failed_g else "radar_gates_unverified",
                        "failed_gates": list(failed_g),
                        "first_seen_at": first_seen_raw,
                        "candidate": {k: v for k, v in p.items() if k != "candles"},
                    }
                )
            elif age_hours > 96.0:
                radar_events.append(
                    {
                        "symbol": p.get("symbol"),
                        "at": now.isoformat(),
                        "state": "EXPIRED",
                        "retained": False,
                        "reason": "max_trade_horizon_exceeded",
                        "first_seen_at": first_seen_raw,
                        "candidate": {k: v for k, v in p.items() if k != "candles"},
                    }
                )
            else:
                retained_prior.append(p)

        macro_narrative = (
            opportunities[0].macro_narrative
            if opportunities
            else (
                str(_screener_cache.get("macro_narrative"))
                if retained_prior
                and isinstance(_screener_cache, dict)
                and _screener_cache.get("data_status") not in ("scan_failed", "degraded_zero_usable_inputs")
                and _screener_cache.get("macro_narrative")
                else (
                    _episode_macro_narrative
                    if retained_prior and _episode_macro_narrative
                    else "No qualifying candidates; macro context unavailable in this result."
                )
            )
        )
        # Freshly screened setups lead first, followed by active retained setups
        retained_by_base = {
            str(
                p.get("base_asset")
                or str(p.get("symbol", "")).removesuffix("USDT").removesuffix("USDC")
            ): p
            for p in retained_prior
        }
        final_opps = []
        for fresh in deduped_opps:
            base = str(
                fresh.get("base_asset")
                or str(fresh.get("symbol", "")).removesuffix("USDT").removesuffix("USDC")
            )
            prev = prior_by_base.get(base)
            same_episode = prev is not None and fresh.get("first_seen_at") == (
                prev.get("first_seen_at") or prev.get("evaluated_at")
            )
            if same_episode:
                if base in retained_by_base:
                    final_opps.append(retained_by_base.pop(base))
            elif base in retained_by_base and should_preserve_in_profit_same_direction_thesis(
                retained_by_base[base], fresh
            ):
                preserved = retained_by_base.pop(base)
                final_opps.append(preserved)
                radar_events.append(
                    {
                        "symbol": preserved.get("symbol"),
                        "at": now.isoformat(),
                        "state": "PRESERVED_IN_PROFIT_THESIS",
                        "retained": True,
                        "reason": "same_direction_in_profit_thesis_preserved",
                        "suppressed_setup_label": fresh.get("setup_label"),
                        "candidate": {k: v for k, v in preserved.items() if k != "candles"},
                    }
                )
            else:
                if not fresh.get("requalification_evidence"):
                    record_radar_publication(
                        fresh, publication_quotes.get(str(fresh.get("symbol"))),
                        datetime.now(UTC), run.receipt.scan_id,
                        publication_route="direct_core",
                    )
                else:
                    fresh["radar_quote"] = radar_quote_snapshot(
                        publication_quotes.get(str(fresh.get("symbol"))),
                        str(fresh.get("symbol")), datetime.now(UTC),
                    )
                final_opps.append(fresh)
                superseded = retained_by_base.pop(base, None)
                if superseded is not None:
                    radar_events.append(
                        {
                            "symbol": superseded.get("symbol"),
                            "at": now.isoformat(),
                            "state": "SUPERSEDED",
                            "retained": False,
                            "reason": "replaced_by_new_thesis",
                            "candidate": {k: v for k, v in superseded.items() if k != "candles"},
                        }
                    )
                radar_events.append(
                    {
                        "symbol": fresh.get("symbol"),
                        "at": now.isoformat(),
                        "state": "FRESH_COIL",
                        "retained": True,
                        "reason": "new_setup" if prev is None else "replaced_by_new_setup",
                        "first_seen_at": fresh.get("first_seen_at"),
                        "candidate": {k: v for k, v in fresh.items() if k != "candles"},
                    }
                )
        final_opps.extend(retained_by_base.values())

        result = {
            "timestamp": now.isoformat(),
            "total_scanned": run.counts.get("evaluated", 0),
            "scan_counts": run.counts,
            "scan_id": run.receipt.scan_id,
            "scan_archive": run.receipt.as_dict(),
            "mode": "screener",
            "order_execution_enabled": False,
            "validation_status": "uncalibrated_research",
            "screening_policy_version": active_policy_ver,
            "screening_feature_contract": "discovery_v2",
            "qualifying_count": len(final_opps),
            "fresh_count": sum(p.get("radar_origin") == "fresh" for p in final_opps),
            "retained_count": sum(p.get("radar_origin") == "retained" for p in final_opps),
            "data_unavailable_count": sum(
                p.get("radar_data_status") == "unavailable" for p in final_opps
            ),
            "macro_narrative": macro_narrative,
            "opportunities": final_opps,
            "radar_events": radar_events,
            "radar_lifecycle_version": RADAR_PUBLICATION_VERSION,
        }
        # Persist every reconciliation, including removals, independently of the sidebar.
        # This is an operational audit trail, not prospective study enrollment.
        try:
            event_settings = runtime.settings
            cfg_snapshot = (
                screening_configuration(event_settings)
                if isinstance(event_settings, Settings)
                else {}
            )
            enriched_events = _enrich_radar_events_with_evidence(
                radar_events,
                event_settings,
                default_route="direct_core",
            )
            source_hash = await asyncio.to_thread(
                _process_source_hash,
                event_settings if isinstance(event_settings, Settings) else None,
            )
            await asyncio.to_thread(
                atomic_write_json,
                Path("data/radar_events") / f"{uuid4()}.json",
                {
                    "schema": "atlas-radar-events-v2",
                    "scan_id": run.receipt.scan_id,
                    "at": now.isoformat(),
                    "policy": active_policy_ver,
                    "source_hash": source_hash,
                    "screening_configuration": cfg_snapshot,
                    "events": enriched_events,
                },
            )
            result["radar_audit_status"] = "persisted"
        except Exception:
            result["radar_audit_status"] = "unavailable"
        result["data_status"] = "current"
        result["stale"] = False
        result["coi_status"] = (
            "active" if run.counts.get("coi_regime_active") else "neutral_unconfigured"
        )
        for opp_item in final_opps:
            opp_item.setdefault("screening_policy_version", active_policy_ver)
        baseline_observed_at = datetime.now(UTC)
        _screener_cache = result
        _cache_timestamp = now
        _episode_roster = list(final_opps)
        _episode_policy_version = active_policy_ver
        _episode_macro_narrative = macro_narrative
        _last_scan_succeeded_at = now
        _last_scan_error = None
        _consecutive_scan_failures = 0

        # Persist latest live scan to disk atomically off the main event loop thread
        try:
            cache_file = Path("data/screener_latest.json")
            await asyncio.to_thread(atomic_write_json, cache_file, result)
            result["cache_persisted"] = True
        except Exception:
            result["cache_persisted"] = False

        # Capture shadow PBU handoff frame and bounded supplemental derivatives immediately
        # after baseline observation so the full 15s skew window is available before auto-watchlist I/O.
        capture_started_at = getattr(run, "capture_started_at", None)
        capture_completed_at = getattr(run, "capture_completed_at", None)
        if (
            getattr(settings, "pbu_handoff_capture_enabled", False) is True
            and settings.post_blowoff_unwind_watch_enabled
            and screener_mode is ScreenerMode.ALL and run.receipt.status == "saved"
            and capture_started_at is not None and capture_completed_at is not None
        ):
            from algotrader.application.pbu_handoff_capture import (
                capture_pbu_derivatives_frame,
                record_pbu_handoff_frame,
                summarize_derivatives_coverage,
            )

            pbu_archive = LocalScanArchive(settings.research_archive_dir)

            def capture_shadow_frame() -> dict[str, Any]:
                return record_pbu_handoff_frame(
                    archive=pbu_archive,
                    store=_get_pbu_watch_service(runtime).store,
                    scan_id=run.receipt.scan_id,
                    started_at=capture_started_at,
                    decision_at=capture_completed_at,
                    baseline_observed_at=baseline_observed_at,
                    published=final_opps,
                    blocked_radar_pairs=blocked_radar_pairs if watchlist_vetoes_known else None,
                )

            shadow_frame: dict[str, Any] | None = None
            try:
                shadow_frame = await asyncio.to_thread(capture_shadow_frame)
            except Exception:
                logging.getLogger(__name__).exception("PBU handoff archive capture failed")

            if (
                shadow_frame is not None
                and getattr(settings, "pbu_handoff_derivatives_capture_enabled", True) is True
                and futures is not None
                and callable(getattr(futures, "derivatives_snapshot", None))
            ):
                quote_fn = getattr(futures, "symbol_quote", None)
                try:
                    async with asyncio.timeout(12.0):
                        deriv_attempts = await capture_pbu_derivatives_frame(
                            pbu_archive,
                            shadow_frame,
                            futures,
                            quote_provider=quote_fn if callable(quote_fn) else None,
                        )
                    if deriv_attempts:
                        cov = summarize_derivatives_coverage(deriv_attempts)
                        logging.getLogger(__name__).info(
                            "PBU M2 supplemental derivatives scan=%s reused=%s captured=%s stale=%s unavailable=%s verified_pct=%s",
                            run.receipt.scan_id,
                            cov["reused"],
                            cov["captured"],
                            cov["stale"],
                            cov["unavailable"],
                            cov["verified_coverage_pct"],
                        )
                except Exception:
                    logging.getLogger(__name__).exception("PBU supplemental derivatives archive capture failed")

        # Automatically enroll verified 5/5 episodes into the 48h Auto-Watchlist & update outcomes
        # ALFA v3.7 (P0-4 + P1-2 + P2-1): Reuse Stage-0 quotes + Stage-1 1H/4H candles and log errors explicitly.
        auto_watch_synced = False
        try:
            auto_watch = _get_auto_watchlist_service(runtime)
            ledger_now = datetime.now(UTC)
            await asyncio.to_thread(
                auto_watch.sync_from_scan,
                published_opportunities=final_opps,
                radar_events=radar_events,
                now=ledger_now,
                scan_id=run.receipt.scan_id,
            )
            if pre_ignition_coils:
                for coil_cand in pre_ignition_coils:
                    coil_cand.setdefault("screening_policy_version", active_policy_ver)
                    await asyncio.to_thread(
                        auto_watch.enroll_pre_ignition_coil,
                        coil_cand,
                        published_at=now,
                        scan_id=run.receipt.scan_id,
                    )
            futures_market = runtime.futures_market
            if _cached_instruments is None:
                with contextlib.suppress(Exception):
                    _cached_instruments = await asyncio.wait_for(
                        futures_market.instruments(), timeout=3.0
                    )
            if _cached_instruments:
                await asyncio.wait_for(
                    auto_watch.refresh_and_evaluate(
                        futures_market,
                        _cached_instruments,
                        force_refresh=True,
                        internal_scheduler=True,
                        now=ledger_now,
                        preloaded_quotes=stage0_quotes,
                        preloaded_candles_1h=getattr(run, "stage1_candles_1h", None) or None,
                        preloaded_candles_4h=getattr(run, "stage1_candles_4h", None) or None,
                    ),
                    timeout=10.0,
                )
            scan_gate_audit = getattr(run, "scan_long_gate_audit", None) or None
            if scan_gate_audit:
                await asyncio.to_thread(
                    auto_watch.apply_scan_gate_reverification,
                    scan_gate_audit,
                    scan_id=run.receipt.scan_id,
                    now=ledger_now,
                    quotes=stage0_quotes,
                )
            auto_watch_synced = True
            if shadow_out is not None:
                shadow_out.update(
                    {
                        "runtime": runtime,
                        "scan_id": run.receipt.scan_id,
                        "now": now,
                        "published_radar": list(final_opps),
                        "pre_ignition_coils": list(pre_ignition_coils),
                        "dropped_watchlist_coils": list(dropped_watchlist_coils),
                        "stage1_candles_1h": dict(getattr(run, "stage1_candles_1h", None) or {}),
                        "stage2_regime_tail_shadow": getattr(run, "stage2_regime_tail_shadow", None),
                        "leadership_flow_shadow": getattr(run, "leadership_flow_shadow", None),
                        "blocked_radar_pairs": dict(blocked_radar_pairs),
                        "all_verified_longs": [
                            o for o in opps_list
                            if str(o.get("direction", "")).lower() == "long"
                        ],
                    }
                )
        except Exception:
            logging.getLogger(__name__).exception("Auto-watchlist post-scan sync/refresh failed")

        # Automatically prune old/excess raw scan archives:
        # Keep up to 49 hourly scans (inclusive 48h window: 0h..48h) / 8 GiB cap,
        # and ALWAYS pin scan IDs referenced by active episodes.
        pinned_scan_ids = frozenset(
            {run.receipt.scan_id}
            | {
                str(opp["origin_scan_id"])
                for opp in final_opps
                if isinstance(opp.get("origin_scan_id"), str) and opp["origin_scan_id"]
            }
        )
        with contextlib.suppress(Exception):
            await asyncio.to_thread(
                LocalScanArchive(settings.research_archive_dir).prune_scans,
                max_age_days=5,
                max_scans=49,
                max_bytes=8_589_934_592,
                preserve_scan_ids=pinned_scan_ids,
                exclude_pinned_from_count=True,
            )

        if shadow_out is not None and getattr(run.receipt, "scan_id", None):
            shadow_out["st2_runtime"] = runtime
            shadow_out["st2_scan_id"] = run.receipt.scan_id

        _signal_telegram_radar(include_watchlist=auto_watch_synced)
        return result
    except Exception as exc:
        # Preserve private episode roster for recovery while withholding unverified cards
        # and atomically persisting the operational failure envelope across restarts.
        return await _persist_degraded_state(
            data_status="scan_failed",
            stale_reason="last_scan_failed",
            error_message=str(exc),
            macro_narrative=f"Live scan issue: {exc}",
        )
    finally:
        _is_refreshing = False


@portal_router.get("/screener/live")
async def get_live_screener(
    mode: str = "all",
    min_score: float = 50.0,
    max_symbols: int = 320,
    scope: str = "core",
    refresh: bool = False,
    wait: bool = False,
    response: Response = None,  # type: ignore[assignment]
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Retrieves verified live pre-breakout institutional screener results with candles.

    Anonymous GET requests are strictly read-only. Explicit `refresh=True` requires operator auth.
    """
    global _screener_cache, _cache_timestamp, _screener_task, _last_manual_refresh_at

    if response:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"

    try:
        ScreenerMode(mode.lower())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Unsupported screener mode: {mode}") from exc
    bounded_max = max(1, min(max_symbols, 500))
    effective_max = 500 if scope.lower() == "full" or bounded_max >= 500 else bounded_max

    if refresh:
        _require_operator_auth(authorization)
        now_req = datetime.now(UTC)
        if (
            _last_manual_refresh_at is not None
            and (now_req - _last_manual_refresh_at).total_seconds() < MANUAL_REFRESH_COOLDOWN_SECONDS
            and (_screener_task is None or _screener_task.done())
        ):
            raise HTTPException(
                status_code=429,
                detail="Manual refresh cooldown active; wait before triggering another universe scan",
            )
        # Launch non-blocking background scan so HTTP request never times out
        # If a scheduled cron sweep is already executing, do not enqueue a redundant duplicate scan.
        async with _screener_task_lock:
            if (_screener_task is None or _screener_task.done()) and not _is_refreshing:
                _last_manual_refresh_at = now_req
                _screener_task = asyncio.create_task(
                    _do_crypto_screen(mode, min_score, effective_max)
                )
        if wait and _screener_task:
            await _screener_task

    is_manual_scanning = _screener_task is not None and not _screener_task.done()

    if is_manual_scanning:
        if _screener_cache.get("data_status") == "startup_revalidation_required":
            active_settings = (
                _shared_runtime.settings if _shared_runtime is not None else load_settings()
            )
            _, projected = _project_public_screener_state(active_settings)
            projected["is_scanning"] = True
            projected["scan_source"] = "scheduled"
            return projected
        # Never serve cached candidate results while an explicit manual/init scan is running
        return {
            "timestamp": datetime.now(UTC).isoformat(),
            "total_scanned": 0,
            "qualifying_count": 0,
            "macro_narrative": "Live algorithmic universe scan in progress...",
            "opportunities": [],
            "is_scanning": True,
            "scan_source": "manual_or_init",
        }

    # If no live scan exists yet in memory, attempt warm-up from persistent disk before initiating scan
    if not _screener_cache:
        await asyncio.to_thread(warm_screener_cache)

    # Use the single authoritative publication projection shared with /chart/{symbol}.
    active_settings = _shared_runtime.settings if _shared_runtime is not None else load_settings()
    pub_status, projected = _project_public_screener_state(active_settings)

    if pub_status == "needs_refresh":
        async with _screener_task_lock:
            if _screener_task is None or _screener_task.done():
                _screener_task = asyncio.create_task(
                    _do_crypto_screen("all", 50.0, 320)
                )
        return {
            "timestamp": datetime.now(UTC).isoformat(),
            "total_scanned": 0,
            "qualifying_count": 0,
            "macro_narrative": "Initiating live algorithmic scan across Binance universe...",
            "opportunities": [],
            "is_scanning": True,
        }

    if pub_status == "startup_revalidation_required":
        async with _screener_task_lock:
            if _screener_task is None or _screener_task.done():
                _screener_task = asyncio.create_task(_do_crypto_screen("all", 50.0, 320))
        projected["is_scanning"] = True
        projected["scan_source"] = "scheduled"
        return projected

    if pub_status != "current":
        return projected

    projected["is_scanning"] = bool(_is_refreshing)
    if _is_refreshing:
        projected["scan_source"] = "scheduled"
    return projected


@portal_router.post("/screener/rescan")
async def trigger_screener_rescan(
    mode: str = "all",
    min_score: float = 50.0,
    max_symbols: int = 320,
    scope: str = "core",
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Operator-only synchronous deep rescan returning newly qualified candidates."""
    _require_operator_auth(authorization)
    return await get_live_screener(
        mode=mode,
        min_score=min_score,
        max_symbols=max_symbols,
        scope=scope,
        refresh=True,
        wait=True,
        authorization=authorization,
    )


# --- Automated Hourly Screener Cron Service ---
_cron_task: asyncio.Task[None] | None = None
_last_cron_run: datetime | None = None
_next_cron_run: datetime | None = None


def seconds_until_next_cycle(
    now: datetime, interval_hours: int = 1, grace_seconds: int = 60
) -> float:
    """Calculates seconds until the next aligned UTC cycle (e.g., at XX:01:00 UTC for 1H)."""
    utc_now = now.astimezone(UTC)
    boundary_hour = (utc_now.hour // interval_hours) * interval_hours
    boundary = utc_now.replace(hour=boundary_hour, minute=0, second=0, microsecond=0)
    target = boundary + timedelta(seconds=grace_seconds)
    if target <= utc_now:
        target = boundary + timedelta(hours=interval_hours, seconds=grace_seconds)
    return max(0.0, (target - utc_now).total_seconds())


# Backwards compatibility alias
seconds_until_next_8h_cycle = seconds_until_next_cycle


async def _screener_cron_loop(interval_hours: int = 1) -> None:
    global _last_cron_run, _next_cron_run, _screener_task
    # If cache on startup is stale (>interval_hours) or lacks the current publication policy, refresh immediately
    now_init = datetime.now(UTC)
    cache_age_hours = (
        (now_init - _cache_timestamp).total_seconds() / 3600.0
        if _cache_timestamp is not None
        else 999.0
    )
    cron_settings = _shared_runtime.settings if _shared_runtime is not None else load_settings()
    if (
        not _screener_cache
        or _screener_cache.get("data_status") == "startup_revalidation_required"
        or cache_age_hours >= float(interval_hours)
        or _screener_cache.get("radar_lifecycle_version") != RADAR_PUBLICATION_VERSION
        or _screener_cache.get("screening_policy_version") != screening_policy_version_for(cron_settings)
    ):
        try:
            async with _screener_task_lock:
                if _screener_task is None or _screener_task.done():
                    _screener_task = asyncio.create_task(
                        _do_crypto_screen(mode="all", min_score=50.0, max_symbols=320)
                    )
            if _screener_task:
                await _screener_task
            try:
                await _run_short_watch_cycle()
            except Exception:
                logging.getLogger(__name__).exception("Top-gainer short-watch cycle failed")
            if load_settings().post_blowoff_unwind_watch_enabled:
                try:
                    await asyncio.wait_for(_run_pbu_watch_cycle(), timeout=25.0)
                except Exception:
                    logging.getLogger(__name__).exception("Shadow PBU watch cycle failed")
        except Exception as init_exc:
            print(f"❌ [Cron] Initial startup refresh error: {init_exc}")

    while True:
        try:
            delay = seconds_until_next_cycle(
                datetime.now(UTC), interval_hours=interval_hours, grace_seconds=60
            )
            _next_cron_run = datetime.now(UTC) + timedelta(seconds=delay)
            print(
                f"⏰ [Cron] Sleeping {delay:.0f}s ({delay / 60:.1f}m) until next {interval_hours}-hour cycle at "
                f"{_next_cron_run.strftime('%Y-%m-%d %H:%M:%S UTC')}..."
            )
            await asyncio.sleep(delay)
            _last_cron_run = datetime.now(UTC)
            print(
                f"🚀 [Cron] Waking up for aligned {interval_hours}-hour USD-M screener sweep (all liquid contracts)..."
            )
            async with _screener_task_lock:
                active_manual_scan = (
                    _screener_task
                    if _screener_task is not None and not _screener_task.done()
                    else None
                )
            if active_manual_scan is not None:
                await active_manual_scan
            else:
                await _do_crypto_screen(mode="all", min_score=50.0, max_symbols=320)
            try:
                # ALFA v3.7 (P0-4): Stagger Top-Gainer Short Watch into the next fresh UTC Binance
                # weight minute so it never collides with the :01-:02 320-symbol sweep window.
                now_sw = datetime.now(UTC)
                if now_sw.minute <= 2:
                    stagger_s = max(2.0, 61.0 - (now_sw.timestamp() % 60.0))
                    await asyncio.sleep(stagger_s)
                await _run_short_watch_cycle()
            except Exception:
                logging.getLogger(__name__).exception("Top-gainer short-watch cycle failed")
            if load_settings().post_blowoff_unwind_watch_enabled:
                try:
                    await asyncio.wait_for(_run_pbu_watch_cycle(), timeout=25.0)
                except Exception:
                    logging.getLogger(__name__).exception("Shadow PBU watch cycle failed")
        except asyncio.CancelledError:
            break
        except Exception as exc:
            print(f"❌ [Cron] Error during scheduled scan cycle: {exc}")
            await asyncio.sleep(60.0)


async def _merge_scout_promotions(
    promoted: list[dict[str, Any]],
    promoted_at: datetime,
    scan_id: str,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Enroll exactly the Scout cards accepted into the current Radar roster."""
    global _screener_cache, _cache_timestamp, _episode_roster
    from algotrader.application.opportunity_transition_store import attach_transition_evidence

    runtime = _shared_runtime
    settings = runtime.settings if runtime is not None else load_settings()
    status, public_cache = _project_public_screener_state(settings, now=promoted_at)
    if status != "current":
        return [], {"radar_cache_withheld": len(promoted)}

    existing = list(public_cache.get("opportunities") or [])

    def base_key(item: dict[str, Any]) -> str:
        return str(
            item.get("base_asset")
            or str(item.get("symbol", "")).removesuffix("USDT").removesuffix("USDC")
        ).upper()

    existing_bases = {base_key(o) for o in existing}
    accepted: list[dict[str, Any]] = []
    blocked: Counter[str] = Counter()
    active_policy_ver = screening_policy_version_for(settings)
    watchlist = _get_auto_watchlist_service(runtime)
    for candidate in promoted:
        base = base_key(candidate)
        if not base or base in existing_bases:
            blocked["radar_base_conflict"] += 1
            continue
        if len(existing) + len(accepted) >= 16:
            blocked["radar_capacity"] += 1
            continue
        candidate.setdefault("screening_policy_version", active_policy_ver)
        try:
            episode = await asyncio.to_thread(
                watchlist.enroll_candidate, candidate, published_at=promoted_at, scan_id=scan_id,
            )
        except Exception:
            logging.getLogger(__name__).exception("Scout ledger enrollment failed")
            blocked["radar_ledger_error"] += 1
            continue
        if episode is None or episode.status is not AutoWatchStatus.ON_RADAR:
            blocked["radar_ledger_rejected"] += 1
            continue
        candidate["ledger_episode_id"] = episode.episode_id
        if episode.radar_activation is not None:
            candidate["staging_episode_id"] = episode.episode_id
        existing_bases.add(base)
        accepted.append(candidate)

    if not accepted:
        return [], dict(blocked)
    # Commit the in-process projection before optional telemetry or cache writes.
    merged = accepted + existing
    updated = dict(_screener_cache)
    updated["opportunities"] = merged
    updated["qualifying_count"] = len(merged)
    updated["fresh_count"] = sum(p.get("radar_origin") == "fresh" for p in merged)
    updated["retained_count"] = sum(p.get("radar_origin") == "retained" for p in merged)
    updated["last_scout_scan_id"] = scan_id
    updated["last_scout_at"] = promoted_at.isoformat()
    _screener_cache = updated
    _cache_timestamp = promoted_at
    _episode_roster = list(merged)
    with contextlib.suppress(Exception):
        await asyncio.to_thread(
            attach_transition_evidence, accepted, settings.state_db_path, screening_policy_version_for(settings),
        )
    scout_events = [
        {
            "symbol": candidate.get("symbol"),
            "at": promoted_at.isoformat(),
            "state": "FRESH_COIL",
            "retained": True,
            "reason": "scout_kinetic_promotion",
            "first_seen_at": candidate.get("first_seen_at") or promoted_at.isoformat(),
            "candidate": {k: v for k, v in candidate.items() if k != "candles"},
        }
        for candidate in accepted
    ]
    with contextlib.suppress(Exception):
        scout_policy = screening_policy_version_for(settings)
        scout_source_hash = await asyncio.to_thread(_process_source_hash, settings)
        enriched_scout_events = _enrich_radar_events_with_evidence(
            scout_events,
            settings,
            default_route="scout_promotion",
        )
        await asyncio.to_thread(
            atomic_write_json,
            Path("data/radar_events") / f"{uuid4()}.json",
            {
                "schema": "atlas-radar-events-v2",
                "scan_id": scan_id,
                "at": promoted_at.isoformat(),
                "policy": scout_policy,
                "source_hash": scout_source_hash,
                "screening_configuration": screening_configuration(settings),
                "events": enriched_scout_events,
            },
        )
    with contextlib.suppress(Exception):
        await asyncio.to_thread(atomic_write_json, Path("data/screener_latest.json"), updated)

    _signal_telegram_radar(include_watchlist=True)
    return accepted, dict(blocked)


def _persist_scout_receipt(
    directory: Path, when: datetime, receipt: dict[str, Any], capture_enabled: bool = False,
) -> None:
    bucket = scout_slot(when)
    payload = {
        "schema": "atlas-scout-slot-v1", "scheduled_at": when.isoformat(),
        **{key: value for key, value in receipt.items() if key != CAPTURE_KEY},
    }
    if capture_enabled:
        evidence = receipt.get(CAPTURE_KEY)
        scan_id = receipt.get("scan_id")
        if isinstance(evidence, dict) and isinstance(scan_id, str):
            try:
                payload["h1_evidence"] = write_scout_evidence(
                    directory.parent / "scout-evidence", when, scan_id, evidence,
                )
            except (OSError, TypeError, ValueError) as exc:
                payload["h1_evidence"] = {"schema": SCHEMA, "status": "failed", "reason": type(exc).__name__}
        else:
            payload["h1_evidence"] = {"schema": SCHEMA, "status": "unavailable", "reason": receipt.get("status")}
    atomic_write_json(directory / f"{bucket:03d}.json", payload)


def _next_kinetic_scout_tick_epoch(now_ts: float) -> int:
    """Return the next UTC epoch aligned to :06:00, :15:08, :30:08, or :45:08.

    Running at :06:00 catches top-of-hour (:45 -> :00) 15m cross-and-hold breakouts outside
    the :00..:05 full-universe sweep, while :15:08/:30:08/:45:08 evaluate intra-hour 15m
    candle closes 8 seconds after close instead of sleeping a full minute.
    """
    hour_start = (int(now_ts) // 3600) * 3600
    for minute, second in ((6, 0), (15, 8), (30, 8), (45, 8)):
        candidate = hour_start + minute * 60 + second
        if candidate > now_ts + 1.0:
            return candidate
    return hour_start + 3600 + 6 * 60


async def _refresh_auto_watchlist_on_15m_tick(runtime: Runtime) -> bool:
    """Lightweight 15m Auto-Watchlist evaluation for breakout/breakdown triggers and outcomes.

    Skips whenever a full scan holds `_scan_execution_lock` (zero contention) and reuses
    `AutoWatchlistService`'s own singleflight refresh lock and cooldown.
    """
    global _cached_instruments
    if _scan_execution_lock.locked():
        return False
    auto_watch = _get_auto_watchlist_service(runtime)
    if not auto_watch.refresh_due():
        return False
    try:
        futures = runtime.futures_market
        if _cached_instruments is None:
            _cached_instruments = await asyncio.wait_for(futures.instruments(), timeout=3.0)
        if not _cached_instruments:
            return False
        await asyncio.wait_for(
            auto_watch.refresh_and_evaluate(
                futures,
                _cached_instruments,
                force_refresh=False,
            ),
            timeout=12.0,
        )
        _signal_telegram_watchlist()
        await _grade_pending_shadow_t2_runners(runtime)
        return True
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.getLogger(__name__).warning("15m Auto-Watchlist trigger refresh failed", exc_info=False)
        return False


async def _grade_pending_shadow_t2_runners(runtime: Runtime) -> int:
    """Expire aged runner rows locally. Scout grades runners using its own captured candles."""
    if _scan_execution_lock.locked():
        return 0
    with contextlib.suppress(Exception):
        shadow_svc = _get_shadow_experiments_service(runtime)
        return await asyncio.wait_for(
            asyncio.to_thread(shadow_svc.expire_unrecoverable_t2_runners, now=datetime.now(UTC)),
            timeout=0.75,
        )
    return 0


async def _kinetic_scout_loop() -> None:
    """Aligned :06/:16/:31/:46 UTC 15-minute Kinetic Scout + Watchlist trigger loop."""
    global _kinetic_scout_service
    while True:
        try:
            now = datetime.now(UTC)
            next_q = _next_kinetic_scout_tick_epoch(now.timestamp())
            delay = max(5.0, float(next_q - now.timestamp()))
            await asyncio.sleep(delay)
            runtime = await get_portal_runtime()
            if getattr(runtime.settings, "kinetic_scout_15m_enabled", False) is True:
                if _kinetic_scout_service is None:
                    _kinetic_scout_service = KineticScoutService(
                        settings=runtime.settings,
                        market=runtime.futures_market,
                        derivatives=runtime.futures_market,
                        macro_provider=runtime.macro_provider,
                        auto_watchlist=_get_auto_watchlist_service(runtime),
                        scan_lock=_scan_execution_lock,
                        publish=_merge_scout_promotions,
                        spot_market=runtime.spot_market,
                        shadow_experiments=_get_shadow_experiments_service(runtime),
                    )
                scheduled_at = datetime.fromtimestamp(next_q, tz=UTC)
                try:
                    receipt = await _kinetic_scout_service.run_scheduled_tick(scheduled_at=scheduled_at)
                except Exception as exc:
                    logging.getLogger(__name__).exception("Kinetic 15m scout cycle failed")
                    receipt = {"status": "failed", "error_type": type(exc).__name__}
                await asyncio.to_thread(
                    _persist_scout_receipt,
                    runtime.settings.research_archive_dir / "scout-receipts",
                    scheduled_at,
                    receipt,
                    runtime.settings.scout_h1_evidence_capture_enabled,
                )
            await _refresh_auto_watchlist_on_15m_tick(runtime)
        except asyncio.CancelledError:
            break
        except Exception:
            logging.getLogger(__name__).exception("Kinetic 15m scout cycle failed")
            await asyncio.sleep(30.0)


async def _st2_entry_tick(runtime: Runtime) -> None:
    """A low-priority, single-pick check. Never acquires the publication lock."""
    def can_request() -> bool:
        return not _scan_execution_lock.locked() and all(client.used_weight_1m < 1800 for client in runtime.clients)

    if not can_request():
        return
    service = await asyncio.to_thread(_get_st2_shadow_service, runtime)
    def clock() -> datetime:
        return datetime.now(UTC)
    candidate = await asyncio.to_thread(service.claim_entry_check, clock())
    if candidate is None:
        return
    result = await check_entry(candidate, runtime.futures_market, clock, can_request)
    await asyncio.to_thread(
        service.save_entry_check, candidate,
        result if result is not None else {"status": "unknown_market_budget", "checked_at": clock().isoformat()},
    )


async def _st2_entry_loop(runtime: Runtime) -> None:
    while True:
        try:
            await _st2_entry_tick(runtime)
        except Exception:
            logging.getLogger(__name__).exception("ST2 entry shadow tick failed")
        await asyncio.sleep(10)


def start_st2_entry_shadow(runtime: Runtime) -> None:
    global _st2_entry_task
    if (runtime.settings.st2_v3_shadow_enabled and runtime.settings.st2_entry_shadow_enabled
            and (_st2_entry_task is None or _st2_entry_task.done())):
        _st2_entry_task = asyncio.create_task(_st2_entry_loop(runtime), name="atlas-st2-entry-shadow")


def start_screener_cron(interval_hours: int = 1) -> None:
    """Starts the background screener daemon (and 15m kinetic scout / watchlist trigger loop)."""
    global _cron_task, _kinetic_scout_task
    if not _screener_cache:
        warm_screener_cache()
    if _cron_task is None or _cron_task.done():
        _cron_task = asyncio.create_task(
            _screener_cron_loop(interval_hours=interval_hours),
            name=f"atlas-{interval_hours}h-screener-cron",
        )
        print(
            f"✅ [Cron] Atlas {interval_hours}-hour background screener cron started successfully."
        )
    active_settings = _shared_runtime.settings if _shared_runtime is not None else load_settings()
    if (
        getattr(active_settings, "kinetic_scout_15m_enabled", False) is True
        or getattr(active_settings, "telegram_alerts_enabled", False) is True
    ):
        if _kinetic_scout_task is None or _kinetic_scout_task.done():
            _kinetic_scout_task = asyncio.create_task(
                _kinetic_scout_loop(),
                name="atlas-15m-kinetic-scout",
            )


async def stop_portal() -> None:
    """Cancel scans before closing their shared public-data clients."""
    global _cron_task, _screener_task, _kinetic_scout_task, _kinetic_scout_service
    global _st2_entry_task, _st2_shadow_service
    global _telegram_alert_service
    global _shared_runtime, _cached_instruments, _short_watch_service, _pbu_watch_service
    global _auto_watchlist_service, _auto_watchlist_backfilled
    global _cache_timestamp, _last_cron_run, _next_cron_run
    global _episode_roster, _episode_policy_version, _episode_macro_narrative
    global _last_scan_attempted_at, _last_scan_succeeded_at, _last_scan_error
    global _consecutive_scan_failures, _last_manual_refresh_at
    tasks = [task for task in (_cron_task, _screener_task, _kinetic_scout_task, _st2_entry_task) if task is not None]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    _cron_task = None
    _screener_task = None
    _kinetic_scout_task = None
    _st2_entry_task = None
    _st2_shadow_service = None
    _kinetic_scout_service = None
    _short_watch_service = None
    _pbu_watch_service = None
    _auto_watchlist_service = None
    _auto_watchlist_backfilled = False
    if _telegram_alert_service is not None:
        await _telegram_alert_service.stop()
        _telegram_alert_service = None
    async with _runtime_lock:
        if _shared_runtime is not None:
            await _shared_runtime.close()
            _shared_runtime = None
    _cached_instruments = None
    _screener_cache.clear()
    _episode_roster = []
    _episode_policy_version = None
    _episode_macro_narrative = None
    _cache_timestamp = _last_cron_run = _next_cron_run = None
    _last_scan_attempted_at = _last_scan_succeeded_at = _last_scan_error = None
    _consecutive_scan_failures = 0
    _last_manual_refresh_at = None


@portal_router.get("/screener/short-watch")
async def get_short_watch() -> dict[str, Any]:
    """Returns bounded Top-Gainer Short Watch episodes (never alters live 5/5 publication)."""
    service = _get_short_watch_service()
    return service.snapshot()


@portal_router.post("/screener/short-watch/tick")
async def trigger_short_watch_tick(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """Operator-only manual cycle; public readers cannot enqueue market scans."""
    _require_operator_auth(authorization)
    return await _run_short_watch_cycle()


@portal_router.get("/screener/pbu-watch")
async def get_pbu_watch(episode_id: UUID | None = None) -> dict[str, Any]:
    """Returns shadow-only Post-Blow-Off Unwind watch episodes (never alters live 5/5 Radar)."""
    def read() -> dict[str, Any]:
        service = _get_pbu_watch_service()
        if episode_id is None:
            return service.snapshot()
        view = service.episode_view(str(episode_id))
        if view is None:
            raise HTTPException(status_code=404, detail="PBU episode not found")
        return view

    return await asyncio.to_thread(read)


@portal_router.post("/screener/pbu-watch/tick")
async def trigger_pbu_watch_tick(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """Operator-only manual cycle for shadow PBU watch; disabled by default."""
    _require_operator_auth(authorization)
    try:
        return await asyncio.wait_for(_run_pbu_watch_cycle(), timeout=25.0)
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="Shadow PBU watch cycle timed out") from exc


@portal_router.get("/screener/cron/status")
async def get_cron_status() -> dict[str, Any]:
    """Returns the current operational status and next run time of the screener cron."""
    global _last_cron_run, _next_cron_run, _cron_task
    now = datetime.now(UTC)
    settings = load_settings()
    interval_hours = settings.screener_interval_hours
    delay = seconds_until_next_cycle(now, interval_hours=interval_hours, grace_seconds=60)
    next_run = _next_cron_run or (now + timedelta(seconds=delay))
    is_running = _cron_task is not None and not _cron_task.done()
    unit = "hour" if interval_hours == 1 else "hours"
    return {
        "status": "running" if is_running else "idle",
        "interval_hours": interval_hours,
        "schedule": f"Every {interval_hours} {unit} at aligned UTC candle closes plus 60 seconds",
        "last_run": _last_cron_run.isoformat() if _last_cron_run else None,
        "next_run": next_run.isoformat(),
        "seconds_remaining": int(delay),
        "total_universe_scanned": _screener_cache.get("total_scanned", 0),
    }


@portal_router.get("/screener/universe")
async def get_screener_universe() -> dict[str, Any]:
    """Returns the canonical Binance USD-M Futures crypto token universe for global search."""
    global _cached_instruments
    runtime = await get_portal_runtime()
    futures = runtime.futures_market
    settings = runtime.settings

    if _cached_instruments is None:
        async with _instruments_lock:
            if _cached_instruments is None:
                try:
                    fetched = await asyncio.wait_for(futures.instruments(), timeout=5.0)
                    if fetched:
                        _cached_instruments = fetched
                except Exception:
                    pass

    instruments_snapshot = _cached_instruments or []

    from algotrader.domain.models import AssetClass

    toxic_symbols = {
        "PAXG", "XAU", "XAG", "XAUT", "XAUTUSDT", "COPPER", "SPY", "QQQ", "WLFI",
        "USDT", "USDC", "FDUSD", "TUSD", "USDP", "DAI", "EUR",
        "USDCUSDT", "FDUSDUSDT", "TUSDUSDT", "USDPUSDT", "DAIUSDT",
        "BTCDOM", "BTCDOMUSDT", "DEFI", "DEFIUSDT",
    }
    excluded = set(settings.excluded_base_assets) | toxic_symbols

    # Canonical single-pair-per-base-asset deduplication (prefer USDT over USDC)
    by_base: dict[str, Any] = {}
    for inst in instruments_snapshot:
        if not inst.trading or inst.asset_class is not AssetClass.CRYPTO:
            continue
        if inst.quote_asset not in ("USDT", "USDC"):
            continue
        if not inst.base_asset.isascii():
            continue
        if inst.base_asset in excluded or inst.id.symbol in toxic_symbols:
            continue
        existing = by_base.get(inst.base_asset)
        if existing is None or (existing.quote_asset != "USDT" and inst.quote_asset == "USDT"):
            by_base[inst.base_asset] = inst

    tokens = sorted(
        (
            {
                "symbol": inst.id.symbol,
                "base_asset": inst.base_asset,
                "quote_asset": inst.quote_asset,
                "tick_size": str(inst.price_tick),
            }
            for inst in by_base.values()
        ),
        key=lambda item: item["symbol"],
    )
    return {
        "venue": futures.venue.value,
        "market_kind": "futures",
        "count": len(tokens),
        "tokens": tokens,
    }


@portal_router.get("/insights/{symbol}")
async def get_symbol_insights(
    request: Request,
    symbol: str = PathParam(pattern=r"^[A-Za-z0-9_]{2,20}$"),
) -> dict[str, Any]:
    """Read-only, single-symbol evaluation. Publication retains sole ownership of Radar."""
    runtime = await get_portal_runtime()
    clean_symbol = symbol.upper()

    async def analyze() -> dict[str, Any]:
        return await analyze_symbol(
            symbol=clean_symbol, market=runtime.futures_market, macro_provider=runtime.macro_provider,
            settings=runtime.settings, instruments=_cached_instruments or (),
        )

    try:
        service: SymbolInsights = request.app.state.symbol_insights
        return await service.get(
            symbol=clean_symbol, policy=screening_policy_version_for(runtime.settings),
            radar_busy=_scan_execution_lock.locked, analyze=analyze,
        )
    except UnknownInsightSymbol:
        raise HTTPException(status_code=404, detail="USD-M contract unavailable") from None
    except InsightsBusy:
        raise HTTPException(
            status_code=429, detail="Analysis is busy. Try again shortly.",
            headers={"Retry-After": "30"},
        ) from None
    except TimeoutError:
        raise HTTPException(status_code=504, detail="Market data timed out") from None
    except VenueError:
        raise HTTPException(status_code=503, detail="Market data unavailable") from None


@portal_router.get("/chart/{symbol}")
async def get_symbol_chart(symbol: str, interval: str = "1h", limit: int = 250) -> dict[str, Any]:
    """Fetches high-resolution candles and calculated indicators/opportunity for a specific symbol."""
    global _cached_instruments, _screener_cache
    runtime = await get_portal_runtime()
    futures = runtime.futures_market

    sym_clean = symbol.upper()
    if _cached_instruments is None:
        try:
            _cached_instruments = await asyncio.wait_for(futures.instruments(), timeout=5.0)
        except Exception:
            _cached_instruments = []

    inst = next((i for i in _cached_instruments if i.id.symbol == sym_clean), None)
    if not inst:
        try:
            _cached_instruments = await asyncio.wait_for(futures.instruments(), timeout=5.0)
            inst = next((i for i in _cached_instruments if i.id.symbol == sym_clean), None)
        except Exception:
            pass

    if not inst:
        from algotrader.domain.models import AssetClass, Instrument, InstrumentId, MarketKind

        inst = Instrument(
            id=InstrumentId(futures.venue, sym_clean),
            base_asset=sym_clean.replace("USDT", ""),
            quote_asset="USDT",
            asset_class=AssetClass.CRYPTO,
            market_kind=MarketKind.FUTURES,
            trading=True,
            price_tick=Decimal("0.0001"),
            quantity_step=Decimal("0.1"),
            min_quantity=Decimal("0.1"),
            min_notional=Decimal("5.0"),
        )

    candles_payload: list[dict[str, Any]] = []
    try:
        raw_candles = await futures.candles(inst, interval, limit)
        candles_payload = [
            {
                "time": int(c.closed_at.timestamp()),
                "open": float(c.open),
                "high": float(c.high),
                "low": float(c.low),
                "close": float(c.close),
                "volume": float(c.volume),
            }
            for c in raw_candles
            if c.closed
        ]
    except Exception as exc:
        print(f"Error fetching candles for {sym_clean}: {exc}")

    # Discriminated response provenance:
    # - published_radar_candidate: present in current, non-stale screener publication
    # - watchlist_view: saved watchlist item (never synthesizes passing audit checks or EV)
    # - chart_inspection: raw Binance USD-M futures chart inspection (never synthesizes signal metadata)
    opp_dict: dict[str, Any] | None = None
    watchlist_view: dict[str, Any] | None = None
    inspection: dict[str, Any] | None = None
    record_kind = "chart_inspection"

    # 1. Check ONLY the single authoritative current publication projection (identical to /screener/live).
    active_settings = _shared_runtime.settings if _shared_runtime is not None else load_settings()
    pub_status, projected = _project_public_screener_state(active_settings)
    if pub_status == "current":
        matched_opp = next(
            (
                o
                for o in projected.get("opportunities", [])
                if o.get("symbol", "").upper() == sym_clean
            ),
            None,
        )
        if matched_opp:
            opp_dict = dict(matched_opp)
            opp_dict["record_kind"] = "published_radar_candidate"
            record_kind = "published_radar_candidate"

    # 2. Check if it's on the watchlist (never fabricates passing checks when audit is absent)
    watchlist_item = _watchlist_service.get_item(sym_clean)
    if watchlist_item:
        cur_p = float(watchlist_item.current_price)
        if candles_payload:
            cur_p = candles_payload[-1]["close"]

        trigger_p = float(watchlist_item.trigger_price)
        support_p = float(watchlist_item.support_price)
        stop_p = float(watchlist_item.invalidation_price)
        t1 = float(watchlist_item.target_1)
        t2 = float(watchlist_item.target_2)

        risk = abs(support_p - stop_p)
        reward = abs(t1 - support_p)
        rr: float | None = round(reward / risk, 2) if risk > 0 and reward > 0 else None

        gate_statuses = (
            getattr(watchlist_item.audit, "gate_statuses", None) if watchlist_item.audit else None
        )
        if gate_statuses:
            checklist = [
                {
                    "title": gate_name,
                    "passed": bool(is_passed),
                    "status": "passed" if is_passed else "failed",
                    "detail": "Holding key structural threshold"
                    if is_passed
                    else "Pending threshold trigger",
                }
                for gate_name, is_passed in gate_statuses.items()
            ]
            audit_verified = True
        else:
            checklist = [
                {
                    "title": "Live Audit Pending",
                    "passed": False,
                    "status": "unknown",
                    "detail": "No live audit recorded; saved watchlist levels are unverified.",
                }
            ]
            audit_verified = False

        if opp_dict is None:
            record_kind = "watchlist_view"
            watchlist_view = {
                "record_kind": "watchlist_view",
                "symbol": sym_clean,
                "venue": futures.venue.value,
                "market_kind": "futures",
                "qualified": False,
                "audit_verified": audit_verified,
                "current_price": str(cur_p),
                "tick_size": str(inst.price_tick),
                "stage": str(watchlist_item.stage),
                "timeframe": watchlist_item.timeframe,
                "thesis": watchlist_item.thesis,
                "support_price": str(support_p),
                "trigger_price": str(trigger_p),
                "invalidation_price": str(stop_p),
                "target_1": str(t1),
                "target_2": str(t2),
                "risk_reward_ratio": str(rr) if rr is not None else None,
                "checklist": checklist,
                "checklist_passed": sum(1 for c in checklist if c["passed"]),
                "checklist_total": len(checklist),
                "estimated_win_rate_pct": None,
                "expected_value_r": None,
                "breakout_readiness_status": "WATCHLIST_AUDITED" if audit_verified else "WATCHLIST_UNVERIFIED",
                "notes": watchlist_item.notes,
            }

    # 3. Unqualified symbol inspection: raw futures candles + instrument metadata only.
    if opp_dict is None and watchlist_view is None:
        c_price = candles_payload[-1]["close"] if candles_payload else None
        inspection = {
            "record_kind": "chart_inspection",
            "symbol": sym_clean,
            "venue": futures.venue.value,
            "market_kind": "futures",
            "qualified": False,
            "current_price": str(c_price) if c_price is not None else None,
            "tick_size": str(inst.price_tick),
            "note": f"Direct Binance USD-M futures chart inspection for {sym_clean}. Not a qualified Atlas radar signal.",
        }

    return {
        "record_kind": record_kind,
        "symbol": sym_clean,
        "venue": futures.venue.value,
        "market_kind": "futures",
        "timeframe": interval,
        "count": len(candles_payload),
        "candles": candles_payload,
        "opportunity": opp_dict,
        "watchlist_view": watchlist_view,
        "inspection": inspection,
    }


@portal_router.get("/watchlist/auto")
async def get_auto_watchlist(
    refresh: bool = False,
    days: int = 14,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Returns 48h auto-tracked Radar candidates, immediately resolved outcomes, and performance summary.

    Security invariant (W4):
    - Public reads respect the server-side singleflight cooldown (cache-only when fresh).
    - Explicit forced refresh (`refresh=true`) requires operator authorization and server cooldown.
    """
    global _cached_instruments
    bounded_days = max(1, min(90, days))
    if refresh:
        _require_operator_auth(authorization)
    active_settings = _shared_runtime.settings if _shared_runtime is not None else load_settings()
    rec_enabled = getattr(active_settings, "early_recovery_enabled", False) is True
    auto_watch = _get_auto_watchlist_service()

    def _build_payload(refresh_warning: str | None = None) -> dict[str, Any]:
        live_syms = _live_radar_symbols_from_cache()
        radar_pub = _watchlist_radar_publication(active_settings)
        payload = auto_watch.build_response(
            days=bounded_days,
            live_radar_symbols=live_syms,
            early_recovery_enabled=rec_enabled,
            g2_supported_families=_g2_supported_families_for(active_settings),
            scout_quotes=_kinetic_scout_service.watchlist_quotes if _kinetic_scout_service is not None else None,
        )
        if refresh_warning is not None:
            payload["refresh_warning"] = refresh_warning
        payload["radar_publication"] = radar_pub
        return payload

    if not refresh and not auto_watch.refresh_due():
        return _build_payload()
    try:
        runtime = await get_portal_runtime()
        if isinstance(getattr(runtime, "settings", None), Settings):
            active_settings = runtime.settings
        rec_enabled = getattr(runtime.settings, "early_recovery_enabled", False) is True
        auto_watch = _get_auto_watchlist_service(runtime)
        futures = runtime.futures_market
        if _cached_instruments is None:
            _cached_instruments = await asyncio.wait_for(futures.instruments(), timeout=3.0)
        if _cached_instruments:
            await asyncio.wait_for(
                auto_watch.refresh_and_evaluate(
                    futures,
                    _cached_instruments,
                    force_refresh=refresh,
                ),
                timeout=12.0,
            )
            _signal_telegram_watchlist()
        return _build_payload()
    except HTTPException:
        raise
    except Exception as exc:
        return _build_payload(refresh_warning=f"{type(exc).__name__}: {exc}")


@portal_router.get("/screener/shadow-experiments")
async def get_shadow_experiments(
    days: int = 14,
    limit: int = 50,
) -> dict[str, Any]:
    """Read-only summary and receipts for isolated shadow experiments (zero exchange calls)."""
    bounded_days = max(1, min(30, days))
    bounded_limit = max(1, min(200, limit))
    service = _get_shadow_experiments_service()
    return await asyncio.to_thread(
        service.build_summary,
        days=bounded_days,
        limit=bounded_limit,
    )


@portal_router.get("/screener/st2-shadow")
async def get_st2_shadow(
    days: int = 14,
    limit: int = 50,
) -> dict[str, Any]:
    """Private read-only summary for archive-only `ranked-st2-observer-v2` paired shadow."""
    bounded_days = max(1, min(30, days))
    bounded_limit = max(1, min(200, limit))
    service = _get_st2_shadow_service()
    return await asyncio.to_thread(
        service.build_summary,
        days=bounded_days,
        limit=bounded_limit,
    )


@portal_router.get("/screener/st2-shadow/receipt/{scan_id}")
async def get_st2_shadow_receipt(
    scan_id: UUID, authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_operator_auth(authorization)
    service = _get_st2_shadow_service()
    receipt = await asyncio.to_thread(service.read_receipt, str(scan_id))
    if receipt is None:
        raise HTTPException(status_code=404, detail="ST2 receipt not found")
    return receipt


@portal_router.get("/screener/st2-momentum")
async def get_st2_momentum(
    days: int = 14,
    limit: int = 50,
) -> dict[str, Any]:
    """Public read-only feed for the dedicated ST2 Momentum (Beta) lane (0 extra exchange calls)."""
    bounded_days = max(1, min(30, days))
    bounded_limit = max(1, min(200, limit))
    service = _get_st2_shadow_service()
    return await asyncio.to_thread(
        service.build_momentum_feed,
        days=bounded_days,
        limit=bounded_limit,
    )


@portal_router.post("/alerts/telegram/test")
async def trigger_telegram_test_alert(
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Backend-only operator smoke test for Telegram Bot delivery (fixed error codes only)."""
    _require_operator_auth(authorization)
    active_settings = _shared_runtime.settings if _shared_runtime is not None else load_settings()
    service = _get_telegram_alert_service(active_settings)
    result = await service.send_test_message()
    return {
        "ok": result.ok,
        "configured": result.configured,
        "message_id": result.message_id,
        "error_code": result.error_code,
    }


@portal_router.get("/watchlist")
async def get_watchlist(
    live_audit: bool = True,
    refresh: bool = False,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Returns all tokens on institutional watch for coming days, enriched with live gate audits."""
    global _cached_instruments
    if refresh:
        _require_operator_auth(authorization)
    if not live_audit:
        items = _watchlist_service.list_items()
        return {
            "items": [item.as_dict() for item in items],
            "total": len(items),
        }

    if not _watchlist_service.audit_refresh_due():
        items = _watchlist_service.list_items()
        fresh_cached = _watchlist_service.get_fresh_audit_cache()
        enriched_cached = []
        for item in items:
            aud = fresh_cached.get(item.symbol) or _watchlist_service.audit_item(
                item, None, [], [], None
            )
            eff_price = aud.live_price if (aud.live_price is not None and aud.live_price > 0) else item.current_price
            enriched_cached.append(
                replace(
                    item,
                    current_price=eff_price,
                    distance_to_trigger_pct=(
                        abs(item.trigger_price - eff_price) / eff_price * Decimal("100")
                        if eff_price > 0
                        else item.distance_to_trigger_pct
                    ),
                    audit=aud,
                )
            )
        return {
            "items": [item.as_dict() for item in enriched_cached],
            "total": len(enriched_cached),
        }

    try:
        runtime = await get_portal_runtime()
        futures = runtime.futures_market
        if _cached_instruments is None:
            _cached_instruments = await asyncio.wait_for(futures.instruments(), timeout=3.0)

        items = await asyncio.wait_for(
            _watchlist_service.list_items_with_audit(
                futures, _cached_instruments, force_refresh=refresh
            ),
            timeout=12.0,
        )
        return {
            "items": [item.as_dict() for item in items],
            "total": len(items),
        }
    except HTTPException:
        raise
    except Exception as exc:
        items = _watchlist_service.list_items()
        cached = _watchlist_service.get_fresh_audit_cache()
        enriched = []
        for item in items:
            aud = cached.get(item.symbol) or _watchlist_service.audit_item(
                item, None, [], [], None
            )
            eff_price = aud.live_price if (aud.live_price is not None and aud.live_price > 0) else item.current_price
            enriched.append(
                replace(
                    item,
                    current_price=eff_price,
                    distance_to_trigger_pct=(
                        abs(item.trigger_price - eff_price) / eff_price * Decimal("100")
                        if eff_price > 0
                        else item.distance_to_trigger_pct
                    ),
                    audit=aud,
                )
            )
        return {
            "items": [item.as_dict() for item in enriched],
            "total": len(enriched),
            "audit_warning": f"{type(exc).__name__}: {exc}",
        }


@portal_router.get("/watchlist/audit")
async def get_watchlist_audit(
    refresh: bool = False,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Runs or retrieves real-time technical health and gate diagnostics for all watched positions."""
    global _cached_instruments
    if refresh:
        _require_operator_auth(authorization)
    if not _watchlist_service.audit_refresh_due():
        fresh_cached = _watchlist_service.get_fresh_audit_cache()
        if fresh_cached:
            return {
                "audits": {sym: audit.as_dict() for sym, audit in fresh_cached.items()},
                "count": len(fresh_cached),
            }
    try:
        runtime = await get_portal_runtime()
        futures = runtime.futures_market
        if _cached_instruments is None:
            _cached_instruments = await asyncio.wait_for(futures.instruments(), timeout=3.0)

        audits = await asyncio.wait_for(
            _watchlist_service.run_live_audit(futures, _cached_instruments, force_refresh=refresh),
            timeout=12.0,
        )
        return {
            "audits": {sym: audit.as_dict() for sym, audit in audits.items()},
            "count": len(audits),
        }
    except HTTPException:
        raise
    except Exception as exc:
        items = _watchlist_service.list_items()
        cached = _watchlist_service.get_fresh_audit_cache()
        results = {}
        for item in items:
            aud = cached.get(item.symbol) or _watchlist_service.audit_item(
                item, None, [], [], None
            )
            results[item.symbol] = aud.as_dict()
        return {"audits": results, "count": len(results), "warning": f"{type(exc).__name__}: {exc}"}


@portal_router.post("/watchlist/audit")
async def post_watchlist_audit(payload: BatchAuditWatchlistRequest) -> dict[str, Any]:
    """Stateless per-user live gate audit endpoint for user-specific Supabase watchlist items."""
    global _cached_instruments
    domain_items: list[WatchlistItem] = []
    for req in payload.items:
        win_rate, _ = calculate_opportunity_win_rate_and_ev(
            setup_label=req.stage,
            score=Decimal(str(req.score)),
            checklist_passed=req.checklist_passed,
            checklist_total=req.checklist_total,
            risk_reward_ratio=Decimal("3.0"),
        )
        domain_items.append(
            WatchlistItem(
                symbol=req.symbol.upper(),
                name=req.name or req.symbol.upper(),
                sector=req.sector,
                stage=WyckoffStage(req.stage)
                if req.stage in [s.value for s in WyckoffStage]
                else req.stage,
                timeframe=req.timeframe,
                current_price=Decimal(str(req.current_price)),
                trigger_price=Decimal(str(req.trigger_price)),
                support_price=Decimal(str(req.support_price)),
                invalidation_price=Decimal(str(req.invalidation_price)),
                target_1=Decimal(str(req.target_1)),
                target_2=Decimal(str(req.target_2)),
                distance_to_trigger_pct=Decimal(str(req.distance_to_trigger_pct)),
                score=Decimal(str(req.score)),
                thesis=req.thesis,
                checklist_passed=req.checklist_passed,
                checklist_total=req.checklist_total,
                priority=WatchlistPriority(req.priority)
                if req.priority in [p.value for p in WatchlistPriority]
                else WatchlistPriority.HIGH,
                notes=req.notes,
                estimated_win_rate_pct=win_rate,
            )
        )

    if not domain_items:
        return {"items": [], "audits": {}, "total": 0}

    try:
        runtime = await get_portal_runtime()
        futures = runtime.futures_market
        if _cached_instruments is None:
            _cached_instruments = await asyncio.wait_for(futures.instruments(), timeout=3.0)

        enriched = await asyncio.wait_for(
            _watchlist_service.enrich_items_with_audit(
                domain_items, futures, _cached_instruments, force_refresh=False
            ),
            timeout=12.0,
        )
        return {
            "items": [item.as_dict() for item in enriched],
            "audits": {
                item.symbol: item.audit.as_dict()
                for item in enriched
                if item.audit is not None
            },
            "total": len(enriched),
        }
    except Exception as exc:
        fallback_items: list[WatchlistItem] = []
        audits_map: dict[str, Any] = {}
        for item in domain_items:
            aud = _watchlist_service.audit_item(item, None, [], [], None)
            audits_map[item.symbol] = aud.as_dict()
            fallback_items.append(replace(item, audit=aud))
        return {
            "items": [item.as_dict() for item in fallback_items],
            "audits": audits_map,
            "total": len(fallback_items),
            "warning": f"{type(exc).__name__}: {exc}",
        }


@portal_router.post("/watchlist")
async def add_to_watchlist(
    payload: AddWatchlistRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Operator-only route to add or update a token in the watchlist."""
    _require_operator_auth(authorization)
    win_rate, _ = calculate_opportunity_win_rate_and_ev(
        setup_label=payload.stage,
        score=Decimal(str(payload.score)),
        checklist_passed=payload.checklist_passed,
        checklist_total=payload.checklist_total,
        risk_reward_ratio=Decimal("3.0"),
    )
    item = WatchlistItem(
        symbol=payload.symbol.upper(),
        name=payload.name or payload.symbol.upper(),
        sector=payload.sector,
        stage=WyckoffStage(payload.stage)
        if payload.stage in [s.value for s in WyckoffStage]
        else WyckoffStage.COIL_IMMINENT,
        timeframe=payload.timeframe,
        current_price=Decimal(str(payload.current_price)),
        trigger_price=Decimal(str(payload.trigger_price)),
        support_price=Decimal(str(payload.support_price)),
        invalidation_price=Decimal(str(payload.invalidation_price)),
        target_1=Decimal(str(payload.target_1)),
        target_2=Decimal(str(payload.target_2)),
        distance_to_trigger_pct=Decimal(str(payload.distance_to_trigger_pct)),
        score=Decimal(str(payload.score)),
        thesis=payload.thesis,
        checklist_passed=payload.checklist_passed,
        checklist_total=payload.checklist_total,
        priority=WatchlistPriority(payload.priority)
        if payload.priority in [p.value for p in WatchlistPriority]
        else WatchlistPriority.HIGH,
        notes=payload.notes,
        estimated_win_rate_pct=win_rate,
    )
    saved = _watchlist_service.add_or_update(item)
    return {"status": "success", "item": saved.as_dict()}


@portal_router.delete("/watchlist/{symbol}")
async def delete_from_watchlist(
    symbol: str,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Operator-only route to delete a token from the watchlist."""
    _require_operator_auth(authorization)
    success = _watchlist_service.delete_item(symbol)
    if not success:
        raise HTTPException(status_code=404, detail="Token not in watchlist")
    return {"status": "success", "deleted": symbol.upper()}


@portal_router.patch("/watchlist/{symbol}/notes")
async def update_watchlist_notes(
    symbol: str,
    payload: UpdateNotesRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Operator-only route to update custom notes/thesis for a watchlist token."""
    _require_operator_auth(authorization)
    success = _watchlist_service.update_notes(symbol, payload.notes)
    if not success:
        raise HTTPException(status_code=404, detail="Token not in watchlist")
    return {"status": "success", "symbol": symbol.upper(), "notes": payload.notes}


_macro_service: MacroIntelligenceService | None = None


def get_macro_service() -> MacroIntelligenceService:
    global _macro_service
    if _macro_service is None:
        from algotrader.application.macro_service import MacroIntelligenceService

        _macro_service = MacroIntelligenceService()
    return _macro_service


@portal_router.get("/macro")
async def get_macro_context(refresh: bool = False) -> dict[str, Any]:
    """Returns the comprehensive macro sentiment and market overextension intelligence snapshot."""
    service = get_macro_service()
    report = await service.get_overextension_report(force_refresh=refresh)
    data = report.as_dict()
    # Backwards-compatibility fields for baseline cards
    data["fear_greed_score"] = report.liquidity_divergence.fear_greed_score
    data["fear_greed_classification"] = report.liquidity_divergence.fear_greed_classification
    data["btc_dominance"] = report.liquidity_divergence.btc_dominance
    data["stablecoin_net_flow_7d"] = report.liquidity_divergence.stablecoin_net_flow_7d
    data["stablecoin_total_usd"] = report.liquidity_divergence.stablecoin_total_usd
    data["narrative"] = (
        f"F&G: {report.liquidity_divergence.fear_greed_score}/100 ({report.liquidity_divergence.fear_greed_classification}) | BTC.D: {report.liquidity_divergence.btc_dominance}% | Funding APR: {report.derivatives_heat.annualized_apr:+.1f}%"
    )
    return data


@portal_router.get("/macro/overextension")
async def get_macro_overextension(refresh: bool = False) -> dict[str, Any]:
    """Returns deep quantitative analytics on market overextension, exhaustion, and cool-off risk."""
    service = get_macro_service()
    report = await service.get_overextension_report(force_refresh=refresh)
    return report.as_dict()


# ------------------------------------------------------------------------------
