"""Persistent disjoint 5/5 Radar -> 48h Potential Watchlist -> Resolved Ledger service.

Stores Radar episodes in SQLite (`ATLAS_STATE_DB_PATH`) across restarts with:
- Zero duplication between live 5/5 Radar (`ON_RADAR`) and 48h Potential Watchlist (`WATCHLIST`).
- Certified measurement metadata (`measurement_json`) preserving coverage & barrier certification.
- Singleflight concurrency coalescing and 30s force-refresh cooldown (with `internal_scheduler=True`
  override for post-scan evaluation).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Lock
from typing import Any, cast

from algotrader.domain.auto_watchlist import (
    _SCAN_GATE_TO_CHECKLIST_TITLE,
    AUTO_WATCH_WINDOW_HOURS,
    BREAKOUT_ONLY_MODES,
    DEFAULT_G2_WATCH_FAMILIES,
    MEASUREMENT_SCHEMA_VERSION,
    AutoWatchEpisode,
    AutoWatchStatus,
    RadarPresence,
    build_auto_watch_episode,
    build_radar_activation_plan,
    classify_radar_eviction,
    closed_watchlist_candle_grid,
    compute_performance_summary,
    directional_return_pct,
    evaluate_auto_watch_episode,
    grade_invalidation_followthrough,
    has_verified_g2_graduation,
    update_post_t1_continuation,
)
from algotrader.domain.g2_watchlist_attention import (
    ATTENTION_RANK,
    WATCHLIST_DISPLAY_QUOTE_MAX_AGE_SECONDS,
    watchlist_quote_attention,
)
from algotrader.domain.models import Candle, Instrument, Quote
from algotrader.domain.ports import MarketDataPort

WATCHLIST_MINUTE_REQUEST_CAP = 8
WATCHLIST_EVIDENCE_RETRY_WINDOW = timedelta(hours=16)


def _needs_terminal_evidence(episode: AutoWatchEpisode, now: datetime) -> bool:
    return (
        episode.resolved_at is not None
        and timedelta(0) <= now - episode.resolved_at <= WATCHLIST_EVIDENCE_RETRY_WINDOW
        and (
            episode.status in (AutoWatchStatus.TARGET_REACHED, AutoWatchStatus.STOP_BREACHED)
            and episode.measurement_status in ("uncertified_gap", "eviction_recorded")
            or episode.status is AutoWatchStatus.EXPIRED_48H
            and episode.resolution_reason == "max_retention_age_exceeded"
            and not episode.is_measured_outcome
        )
    )


def _repair_terminal_evidence(
    episode: AutoWatchEpisode,
    candles: Sequence[Candle],
    minutes: Sequence[Candle],
    now: datetime,
) -> AutoWatchEpisode:
    assert episode.resolved_at is not None
    boundary = min(episode.resolved_at, episode.expires_at)
    # Binance timestamps the close one millisecond before the next interval.
    cutoff = boundary + timedelta(milliseconds=1) if boundary.microsecond == 999_000 else boundary
    replay = evaluate_auto_watch_episode(
        replace(
            episode, status=AutoWatchStatus.ON_RADAR, expires_at=cutoff,
            peak_mfe_pct=None, peak_mfe_at=None, worst_mae_pct=None, worst_mae_at=None,
            has_observations=False, last_observed_price=None,
            breakout_touched=False, retest_touched=False,
        ),
        candles=candles, subhour_candles=minutes, now=cutoff, live_price=None,
    )
    if replay.status in (AutoWatchStatus.STOP_BREACHED, AutoWatchStatus.TARGET_REACHED):
        if replay.barrier_order_certified and replay.resolved_at is not None and replay.resolved_at <= boundary:
            return replace(
                replay, expires_at=episode.expires_at, last_checked_at=now,
                radar_status_label=replay.status.value.replace("_", " "),
                post_t1_continuation=None,
            )
    elif (
        episode.resolution_reason == "max_retention_age_exceeded"
        and replay.coverage_complete and replay.endpoint_observed_at is not None
        and replay.endpoint_observed_at <= boundary
    ):
        return replace(
            replay, expires_at=episode.expires_at, last_checked_at=now,
            resolved_at=episode.resolved_at, resolution_reason=episode.resolution_reason,
            radar_status_label="TIME EXIT", measurement_status="retention_exit_measured",
        )
    return replace(episode, last_checked_at=now)


def _extract_candidate_episode_id(candidate: Mapping[str, Any]) -> str | None:
    """Derive the canonical episode_id matching `build_auto_watch_episode` without requiring 5/5 gates."""
    radar_signal = candidate.get("radar_signal")
    if isinstance(radar_signal, Mapping):
        ep_id = str(radar_signal.get("episode_id") or "").strip()
        if ep_id:
            return ep_id
    symbol = str(candidate.get("symbol", "")).upper().strip()
    if not symbol:
        return None
    direction = str(candidate.get("direction", "long")).lower().strip()
    setup_label = str(candidate.get("setup_label", "UNKNOWN")).strip() or "UNKNOWN"
    origin_raw = candidate.get("first_seen_at") or candidate.get("evaluated_at")
    if not isinstance(origin_raw, str) or not origin_raw:
        return None
    try:
        origin_dt = datetime.fromisoformat(origin_raw)
        if origin_dt.tzinfo is None or origin_dt.utcoffset() is None:
            return None
        origin_iso = origin_dt.astimezone(UTC).isoformat()
    except ValueError:
        return None
    raw_key = f"{symbol}|{direction}|{setup_label}|{origin_iso}"
    return hashlib.sha256(raw_key.encode()).hexdigest()[:32]


def _extract_event_episode_id(event: Mapping[str, Any]) -> str | None:
    cand = event.get("candidate")
    if isinstance(cand, Mapping):
        return _extract_candidate_episode_id(cand)
    return None


class AutoWatchlistService:
    """Manages disjoint ON_RADAR -> WATCHLIST (48h) -> RESOLVED episodes in SQLite."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        window_hours: int = AUTO_WATCH_WINDOW_HOURS,
        emerging_monitoring: bool = False,
        unknown_telemetry_grace_cycles: int = 0,
        leadership_flow_ranking_enabled: bool = False,
    ) -> None:
        raw_path = db_path or os.environ.get("ATLAS_STATE_DB_PATH", "atlas_state.sqlite3")
        self._db_path = Path(raw_path)
        if str(self._db_path.parent) not in (".", ""):
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._window_hours = max(1, int(window_hours))
        self._emerging_monitoring = emerging_monitoring
        self._unknown_telemetry_grace_cycles = max(0, int(unknown_telemetry_grace_cycles))
        self._leadership_flow_ranking_enabled = leadership_flow_ranking_enabled
        self._lock = Lock()
        self._refresh_lock = asyncio.Lock()
        self._last_refresh_at: datetime | None = None
        self._watchlist_books: dict[str, Quote] = {}
        self._hour_1m_cache: dict[tuple[str, datetime], tuple[Candle, ...]] = {}
        self._minute_request_cursor: tuple[str, datetime] | None = None
        self._ensure_table()

    @contextlib.contextmanager
    def _get_connection(self) -> Iterator[sqlite3.Connection]:
        # ALFA v3.7 (P2-1): Enable WAL journal mode and 5s busy_timeout so concurrent API reads
        # and post-scan writes never collide with transient sqlite3.OperationalError locks.
        conn = sqlite3.connect(str(self._db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        with contextlib.suppress(sqlite3.OperationalError):
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _ensure_table(self) -> None:
        sql = """
            CREATE TABLE IF NOT EXISTS radar_auto_watchlist (
                episode_id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                direction TEXT NOT NULL,
                setup_label TEXT NOT NULL,
                execution_mode TEXT NOT NULL,
                score TEXT NOT NULL,
                tick_size TEXT NOT NULL,
                published_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                signal_price TEXT NOT NULL,
                entry_price TEXT NOT NULL,
                trigger_price TEXT,
                stop_price TEXT NOT NULL,
                target_1 TEXT NOT NULL,
                target_2 TEXT,
                target_3 TEXT,
                poc_price TEXT,
                vah_price TEXT,
                val_price TEXT,
                status TEXT NOT NULL,
                radar_presence TEXT NOT NULL,
                radar_status_label TEXT NOT NULL,
                eviction_reason TEXT,
                soft_gate_summary TEXT,
                checklist_json TEXT NOT NULL DEFAULT '[]',
                measurement_json TEXT,
                last_price TEXT NOT NULL,
                last_checked_at TEXT,
                current_return_pct TEXT,
                peak_mfe_pct TEXT,
                peak_mfe_at TEXT,
                worst_mae_pct TEXT,
                worst_mae_at TEXT,
                retest_touched INTEGER NOT NULL DEFAULT 0,
                breakout_touched INTEGER NOT NULL DEFAULT 0,
                was_promoted_to_watchlist INTEGER NOT NULL DEFAULT 0,
                graduation_count INTEGER NOT NULL DEFAULT 0,
                resolved_at TEXT,
                resolved_price TEXT,
                resolved_return_pct TEXT,
                resolution_reason TEXT,
                source_scan_id TEXT,
                policy_version TEXT,
                radar_episode_id TEXT,
                radar_activation_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_radar_auto_watchlist_status_pub
                ON radar_auto_watchlist (status, published_at DESC);
            CREATE INDEX IF NOT EXISTS idx_radar_auto_watchlist_symbol
                ON radar_auto_watchlist (symbol, published_at DESC);
        """
        with self._lock, self._get_connection() as conn:
            conn.executescript(sql)
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(radar_auto_watchlist)").fetchall()
            }
            if "soft_gate_summary" not in cols:
                conn.execute("ALTER TABLE radar_auto_watchlist ADD COLUMN soft_gate_summary TEXT")
            if "checklist_json" not in cols:
                conn.execute(
                    "ALTER TABLE radar_auto_watchlist ADD COLUMN checklist_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "measurement_json" not in cols:
                conn.execute("ALTER TABLE radar_auto_watchlist ADD COLUMN measurement_json TEXT")
            if "was_promoted_to_watchlist" not in cols:
                conn.execute(
                    "ALTER TABLE radar_auto_watchlist ADD COLUMN was_promoted_to_watchlist INTEGER NOT NULL DEFAULT 0"
                )
            if "graduation_count" not in cols:
                conn.execute(
                    "ALTER TABLE radar_auto_watchlist ADD COLUMN graduation_count INTEGER NOT NULL DEFAULT 0"
                )
            if "policy_version" not in cols:
                conn.execute("ALTER TABLE radar_auto_watchlist ADD COLUMN policy_version TEXT")
            if "radar_episode_id" not in cols:
                conn.execute("ALTER TABLE radar_auto_watchlist ADD COLUMN radar_episode_id TEXT")
            if "radar_activation_json" not in cols:
                conn.execute("ALTER TABLE radar_auto_watchlist ADD COLUMN radar_activation_json TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_radar_auto_watchlist_radar_ep ON radar_auto_watchlist (radar_episode_id)"
            )
            conn.execute(
                """
                UPDATE radar_auto_watchlist
                SET status = CASE
                    WHEN radar_presence = 'ON_RADAR' THEN 'ON_RADAR'
                    ELSE 'WATCHLIST'
                END
                WHERE status = 'ACTIVE'
                """
            )

    @staticmethod
    def _row_to_episode(row: sqlite3.Row) -> AutoWatchEpisode:
        def _opt_dec(val: Any) -> Decimal | None:
            return Decimal(str(val)) if val is not None and str(val) != "" else None

        def _opt_dt(val: Any) -> datetime | None:
            return datetime.fromisoformat(str(val)).astimezone(UTC) if val else None

        raw_status = str(row["status"])
        if raw_status == "ACTIVE":
            status = (
                AutoWatchStatus.ON_RADAR
                if str(row["radar_presence"]) == RadarPresence.ON_RADAR.value
                else AutoWatchStatus.WATCHLIST
            )
        else:
            status = AutoWatchStatus(raw_status)

        keys = set(row.keys())
        checklist_raw = row["checklist_json"] if "checklist_json" in keys else "[]"
        try:
            parsed_cl = json.loads(checklist_raw or "[]")
            checklist = tuple(parsed_cl) if isinstance(parsed_cl, list) else ()
        except Exception:
            checklist = ()

        meas_raw = row["measurement_json"] if "measurement_json" in keys else None
        if meas_raw:
            try:
                meas = json.loads(meas_raw)
            except Exception:
                meas = None
        else:
            meas = None

        followthrough = None
        origin_lane: str | None = None
        leadership_flow: dict[str, Any] | None = None
        scan_gate_fail_streak = 0
        last_gate_audit_scan_id: str | None = None
        last_gate_audit_observed_at: datetime | None = None
        if isinstance(meas, dict) and meas.get("version") == MEASUREMENT_SCHEMA_VERSION:
            has_obs = bool(meas.get("has_observations", False))
            cov_complete = bool(meas.get("coverage_complete", False))
            cov_gaps = int(meas.get("coverage_gaps", 0))
            barrier_cert = bool(meas.get("barrier_order_certified", False))
            endpoint_obs_at = _opt_dt(meas.get("endpoint_observed_at"))
            last_obs_px = _opt_dec(meas.get("last_observed_price"))
            meas_status = str(meas.get("measurement_status") or "pending")
            unk_streak = int(meas.get("unknown_telemetry_streak", 0))
            raw_origin_lane = meas.get("origin_lane")
            if raw_origin_lane in ("ON_RADAR", "WATCHLIST_COIL"):
                origin_lane = str(raw_origin_lane)
            raw_followthrough = meas.get("invalidation_followthrough")
            if isinstance(raw_followthrough, dict):
                followthrough = raw_followthrough
            raw_post_t1 = meas.get("post_t1_continuation")
            post_t1_cont = dict(raw_post_t1) if isinstance(raw_post_t1, dict) else None
            raw_lf = meas.get("leadership_flow")
            if isinstance(raw_lf, dict):
                leadership_flow = dict(raw_lf)
            raw_streak = meas.get("scan_gate_fail_streak")
            if isinstance(raw_streak, int) and raw_streak >= 0:
                scan_gate_fail_streak = raw_streak
            raw_audit_sid = meas.get("last_gate_audit_scan_id")
            if isinstance(raw_audit_sid, str) and raw_audit_sid:
                last_gate_audit_scan_id = raw_audit_sid
            last_gate_audit_observed_at = _opt_dt(meas.get("last_gate_audit_observed_at"))
        else:
            # Legacy row without verified measurement metadata
            has_obs = False
            cov_complete = False
            cov_gaps = 0
            barrier_cert = False
            endpoint_obs_at = None
            last_obs_px = None
            unk_streak = 0
            post_t1_cont = None
            meas_status = (
                "legacy_unverified"
                if status not in (AutoWatchStatus.ON_RADAR, AutoWatchStatus.WATCHLIST)
                else "pending"
            )

        radar_act_raw = row["radar_activation_json"] if "radar_activation_json" in keys else None
        radar_activation: dict[str, Any] | None = None
        if radar_act_raw:
            try:
                parsed_act = json.loads(radar_act_raw)
                if isinstance(parsed_act, dict):
                    radar_activation = parsed_act
            except Exception:
                radar_activation = None

        return AutoWatchEpisode(
            episode_id=str(row["episode_id"]),
            symbol=str(row["symbol"]),
            direction=str(row["direction"]),
            setup_label=str(row["setup_label"]),
            execution_mode=str(row["execution_mode"]),
            score=Decimal(str(row["score"])),
            tick_size=Decimal(str(row["tick_size"])),
            published_at=datetime.fromisoformat(str(row["published_at"])).astimezone(UTC),
            expires_at=datetime.fromisoformat(str(row["expires_at"])).astimezone(UTC),
            signal_price=Decimal(str(row["signal_price"])),
            entry_price=Decimal(str(row["entry_price"])),
            trigger_price=_opt_dec(row["trigger_price"]),
            stop_price=Decimal(str(row["stop_price"])),
            target_1=Decimal(str(row["target_1"])),
            target_2=_opt_dec(row["target_2"]),
            target_3=_opt_dec(row["target_3"]),
            poc_price=_opt_dec(row["poc_price"]),
            vah_price=_opt_dec(row["vah_price"]),
            val_price=_opt_dec(row["val_price"]),
            status=status,
            radar_presence=RadarPresence(str(row["radar_presence"])),
            radar_status_label=str(row["radar_status_label"]),
            eviction_reason=row["eviction_reason"],
            soft_gate_summary=row["soft_gate_summary"] if "soft_gate_summary" in keys else None,
            checklist=checklist,
            last_price=Decimal(str(row["last_price"])),
            last_observed_price=last_obs_px,
            last_checked_at=_opt_dt(row["last_checked_at"]),
            current_return_pct=_opt_dec(row["current_return_pct"]),
            peak_mfe_pct=_opt_dec(row["peak_mfe_pct"]),
            peak_mfe_at=_opt_dt(row["peak_mfe_at"]),
            worst_mae_pct=_opt_dec(row["worst_mae_pct"]),
            worst_mae_at=_opt_dt(row["worst_mae_at"]),
            retest_touched=bool(row["retest_touched"]),
            breakout_touched=bool(row["breakout_touched"]),
            was_promoted_to_watchlist=bool(
                row["was_promoted_to_watchlist"] if "was_promoted_to_watchlist" in keys else 0
            ),
            graduation_count=int(
                row["graduation_count"] if "graduation_count" in keys and row["graduation_count"] is not None else 0
            ),
            has_observations=has_obs,
            coverage_complete=cov_complete,
            coverage_gaps=cov_gaps,
            barrier_order_certified=barrier_cert,
            endpoint_observed_at=endpoint_obs_at,
            measurement_status=meas_status,
            resolved_at=_opt_dt(row["resolved_at"]),
            resolved_price=_opt_dec(row["resolved_price"]),
            resolved_return_pct=_opt_dec(row["resolved_return_pct"]),
            resolution_reason=row["resolution_reason"],
            source_scan_id=row["source_scan_id"],
            policy_version=(
                str(row["policy_version"])
                if "policy_version" in keys and row["policy_version"] is not None
                else None
            ),
            radar_episode_id=(
                str(row["radar_episode_id"])
                if "radar_episode_id" in keys and row["radar_episode_id"] is not None
                else None
            ),
            radar_activation=radar_activation,
            unknown_telemetry_streak=unk_streak,
            post_t1_continuation=post_t1_cont,
            invalidation_followthrough=followthrough,
            origin_lane=origin_lane,
            leadership_flow=leadership_flow,
            scan_gate_fail_streak=scan_gate_fail_streak,
            last_gate_audit_scan_id=last_gate_audit_scan_id,
            last_gate_audit_observed_at=last_gate_audit_observed_at,
        )

    def _upsert_episode_locked(self, conn: sqlite3.Connection, ep: AutoWatchEpisode) -> None:
        conn.execute(
            """
            INSERT INTO radar_auto_watchlist (
                episode_id, symbol, direction, setup_label, execution_mode, score, tick_size,
                published_at, expires_at, signal_price, entry_price, trigger_price, stop_price,
                target_1, target_2, target_3, poc_price, vah_price, val_price,
                status, radar_presence, radar_status_label, eviction_reason,
                soft_gate_summary, checklist_json, measurement_json,
                last_price, last_checked_at, current_return_pct,
                peak_mfe_pct, peak_mfe_at, worst_mae_pct, worst_mae_at,
                retest_touched, breakout_touched, was_promoted_to_watchlist, graduation_count,
                resolved_at, resolved_price, resolved_return_pct, resolution_reason,
                source_scan_id, policy_version, radar_episode_id, radar_activation_json
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?
            )
            ON CONFLICT(episode_id) DO UPDATE SET
                status = excluded.status,
                radar_presence = excluded.radar_presence,
                radar_status_label = excluded.radar_status_label,
                eviction_reason = excluded.eviction_reason,
                soft_gate_summary = excluded.soft_gate_summary,
                checklist_json = excluded.checklist_json,
                measurement_json = excluded.measurement_json,
                last_price = excluded.last_price,
                last_checked_at = excluded.last_checked_at,
                current_return_pct = excluded.current_return_pct,
                peak_mfe_pct = excluded.peak_mfe_pct,
                peak_mfe_at = excluded.peak_mfe_at,
                worst_mae_pct = excluded.worst_mae_pct,
                worst_mae_at = excluded.worst_mae_at,
                retest_touched = excluded.retest_touched,
                breakout_touched = excluded.breakout_touched,
                was_promoted_to_watchlist = excluded.was_promoted_to_watchlist,
                graduation_count = excluded.graduation_count,
                resolved_at = excluded.resolved_at,
                resolved_price = excluded.resolved_price,
                resolved_return_pct = excluded.resolved_return_pct,
                resolution_reason = excluded.resolution_reason,
                policy_version = COALESCE(excluded.policy_version, radar_auto_watchlist.policy_version),
                radar_episode_id = COALESCE(excluded.radar_episode_id, radar_auto_watchlist.radar_episode_id),
                radar_activation_json = COALESCE(excluded.radar_activation_json, radar_auto_watchlist.radar_activation_json)
            """,
            (
                ep.episode_id,
                ep.symbol,
                ep.direction,
                ep.setup_label,
                ep.execution_mode,
                str(ep.score),
                str(ep.tick_size),
                ep.published_at.isoformat(),
                ep.expires_at.isoformat(),
                str(ep.signal_price),
                str(ep.entry_price),
                str(ep.trigger_price) if ep.trigger_price is not None else None,
                str(ep.stop_price),
                str(ep.target_1),
                str(ep.target_2) if ep.target_2 is not None else None,
                str(ep.target_3) if ep.target_3 is not None else None,
                str(ep.poc_price) if ep.poc_price is not None else None,
                str(ep.vah_price) if ep.vah_price is not None else None,
                str(ep.val_price) if ep.val_price is not None else None,
                ep.status.value,
                ep.radar_presence.value,
                ep.radar_status_label,
                ep.eviction_reason,
                ep.soft_gate_summary,
                json.dumps(list(ep.checklist)),
                json.dumps(ep.measurement_dict()),
                str(ep.last_price),
                ep.last_checked_at.isoformat() if ep.last_checked_at else None,
                str(ep.current_return_pct) if ep.current_return_pct is not None else None,
                str(ep.peak_mfe_pct) if ep.peak_mfe_pct is not None else None,
                ep.peak_mfe_at.isoformat() if ep.peak_mfe_at else None,
                str(ep.worst_mae_pct) if ep.worst_mae_pct is not None else None,
                ep.worst_mae_at.isoformat() if ep.worst_mae_at else None,
                int(ep.retest_touched),
                int(ep.breakout_touched),
                int(ep.was_promoted_to_watchlist),
                int(ep.graduation_count),
                ep.resolved_at.isoformat() if ep.resolved_at else None,
                str(ep.resolved_price) if ep.resolved_price is not None else None,
                str(ep.resolved_return_pct) if ep.resolved_return_pct is not None else None,
                ep.resolution_reason,
                ep.source_scan_id,
                ep.policy_version,
                ep.radar_episode_id,
                json.dumps(ep.radar_activation) if ep.radar_activation is not None else None,
            ),
        )

    def retire_prior_policy_episodes(
        self,
        active_policy_version: str,
        *,
        policy_activated_at: datetime | None = None,
        now: datetime | None = None,
    ) -> int:
        """Retire lingering ON_RADAR / WATCHLIST episodes created under an older screening policy.

        Preserves every historical row in `resolved` (`screening_policy_changed_requires_fresh_qualification`)
        without triggering the 12h market-failure cooldown, so the active Watchlist contains only
        episodes qualified under `active_policy_version`.
        """
        clean_ver = active_policy_version.strip()
        if not clean_ver:
            return 0
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        retired = 0
        with self._lock, self._get_connection() as conn:
            if policy_activated_at is not None:
                cut_iso = policy_activated_at.astimezone(UTC).isoformat()
                conn.execute(
                    """
                    UPDATE radar_auto_watchlist
                    SET policy_version = ?
                    WHERE policy_version IS NULL AND published_at >= ?
                    """,
                    (clean_ver, cut_iso),
                )
            rows = conn.execute(
                """
                SELECT * FROM radar_auto_watchlist
                WHERE status IN ('ON_RADAR', 'WATCHLIST')
                """
            ).fetchall()
            for row in rows:
                ep = self._row_to_episode(row)
                if ep.policy_version == clean_ver:
                    continue
                updated = self._apply_eviction_to_episode(
                    ep,
                    eviction_event={
                        "symbol": ep.symbol,
                        "state": "POLICY_CHANGED",
                        "retained": False,
                        "reason": "screening_policy_changed_requires_fresh_qualification",
                    },
                    ref_now=ref_now,
                )
                self._upsert_episode_locked(conn, updated)
                retired += 1
        return retired

    def _deduplicate_watchlist_locked(self, conn: sqlite3.Connection, ref_now: datetime) -> None:
        """Keep at most one active WATCHLIST episode per `(symbol, direction)` (newest wins)."""
        rows = conn.execute(
            """
            SELECT * FROM radar_auto_watchlist
            WHERE status = 'WATCHLIST'
            ORDER BY published_at DESC
            """
        ).fetchall()
        seen_pairs: set[tuple[str, str]] = set()
        for row in rows:
            ep = self._row_to_episode(row)
            key = (ep.symbol.upper().strip(), ep.direction.lower().strip())
            if key not in seen_pairs:
                seen_pairs.add(key)
                continue
            superseded = self._apply_eviction_to_episode(
                ep,
                eviction_event={
                    "symbol": ep.symbol,
                    "state": "SUPERSEDED",
                    "retained": False,
                    "reason": "replaced_by_new_thesis",
                },
                ref_now=ref_now,
            )
            self._upsert_episode_locked(conn, superseded)

    def trigger_graduation_thresholds(
        self,
        *,
        now: datetime | None = None,
    ) -> dict[tuple[str, str], Decimal]:
        """Return `(symbol, direction) -> trigger_price` for demoted WATCHLIST coils with `graduation_count == 0`.

        Passive re-entry below `trigger_price` stays locked (zero ping-pong), while a genuine
        breakout crossing `trigger_price * 0.992` is eligible for its single (`0 -> 1`) graduation.
        """
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        out: dict[tuple[str, str], Decimal] = {}
        with self._lock, self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM radar_auto_watchlist
                WHERE status = 'WATCHLIST'
                ORDER BY published_at DESC
                """
            ).fetchall()
        for row in rows:
            ep = self._row_to_episode(row)
            if ep.expires_at <= ref_now or ep.graduation_count >= 1:
                continue
            if ep.was_promoted_to_watchlist and ep.trigger_price is not None and ep.trigger_price > Decimal("0"):
                key = (ep.symbol.upper().strip(), ep.direction.lower().strip())
                out.setdefault(key, ep.trigger_price)
        return out

    def blocked_from_radar_symbols(
        self,
        *,
        now: datetime | None = None,
        cooldown_hours: float = 12.0,
        short_cooldown_hours: float = 48.0,
    ) -> dict[tuple[str, str], str]:
        """Return `(symbol, direction)` pairs locked out of re-entering ON_RADAR.

        Prevents the 1h Radar <-> Watchlist ping-pong loop and repeated short-squeeze churn:
        1. Any episode currently in `WATCHLIST` with `was_promoted_to_watchlist=True` (already
           demoted from Radar) or `graduation_count >= 1` stays locked in Watchlist.
        2. Any resolved episode (except `replaced_by_new_thesis` or policy change) within
           `cooldown_hours` (longs, default 12h) or `short_cooldown_hours` (shorts, default 48h)
           cannot statically recycle onto ON_RADAR.
        Pre-ignition coils (`status == WATCHLIST`, `was_promoted_to_watchlist == False`,
        `graduation_count == 0`) remain eligible for their 1-time kinetic graduation.
        """
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        blocked: dict[tuple[str, str], str] = {}
        with self._lock, self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM radar_auto_watchlist
                ORDER BY published_at DESC
                """
            ).fetchall()
        for row in rows:
            ep = self._row_to_episode(row)
            key = (ep.symbol.upper().strip(), ep.direction.lower().strip())
            if key in blocked:
                continue
            if ep.status is AutoWatchStatus.WATCHLIST:
                if ep.was_promoted_to_watchlist or ep.graduation_count >= 1:
                    blocked[key] = "demoted_watchlist_locked"
            elif ep.is_resolved and ep.eviction_reason not in (
                "replaced_by_new_thesis",
                "screening_policy_changed_requires_fresh_qualification",
            ):
                res_dt = ep.resolved_at or ep.last_checked_at
                if res_dt is not None:
                    eff_cooldown = short_cooldown_hours if ep.direction == "short" else cooldown_hours
                    age_sec = (ref_now - res_dt).total_seconds()
                    if 0.0 <= age_sec < eff_cooldown * 3600.0:
                        blocked[key] = f"resolved_cooldown:{ep.status.value}"
        return blocked

    def enroll_pre_ignition_coil(
        self,
        candidate: Mapping[str, Any],
        *,
        published_at: datetime | None = None,
        scan_id: str | None = None,
    ) -> AutoWatchEpisode | None:
        """Stage a verified 5/5 pre-ignition coil directly in `WATCHLIST` (`graduation_count=0`)."""
        base_ep = build_auto_watch_episode(
            candidate,
            published_at=published_at,
            scan_id=scan_id,
            window_hours=self._window_hours,
        )
        if base_ep is None:
            return None
        coil_ep = replace(
            base_ep,
            status=AutoWatchStatus.WATCHLIST,
            radar_presence=RadarPresence.EVICTED_FROM_RADAR,
            radar_status_label="PRE-IGNITION COIL",
            eviction_reason="awaiting_kinetic_ignition",
            soft_gate_summary=str(candidate.get("kinetic_reason") or "5/5 base coiled; awaiting kinetic trigger"),
            was_promoted_to_watchlist=False,
            graduation_count=0,
            origin_lane="WATCHLIST_COIL",
        )
        with self._lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM radar_auto_watchlist WHERE episode_id = ?",
                (coil_ep.episode_id,),
            ).fetchone()
            if row is not None:
                existing = self._row_to_episode(row)
                if coil_ep.leadership_flow is not None and coil_ep.leadership_flow != existing.leadership_flow:
                    refreshed = replace(existing, leadership_flow=coil_ep.leadership_flow)
                    self._upsert_episode_locked(conn, refreshed)
                    return refreshed
                return existing
            existing_live = conn.execute(
                """
                SELECT * FROM radar_auto_watchlist
                WHERE symbol = ? AND direction = ? AND status IN ('ON_RADAR', 'WATCHLIST')
                ORDER BY published_at DESC LIMIT 1
                """,
                (coil_ep.symbol, coil_ep.direction),
            ).fetchone()
            if existing_live is not None:
                existing = self._row_to_episode(existing_live)
                if coil_ep.leadership_flow is not None and coil_ep.leadership_flow != existing.leadership_flow:
                    refreshed = replace(existing, leadership_flow=coil_ep.leadership_flow)
                    self._upsert_episode_locked(conn, refreshed)
                    return refreshed
                return existing
            self._upsert_episode_locked(conn, coil_ep)
            return coil_ep

    def enroll_candidate(
        self,
        candidate: Mapping[str, Any],
        *,
        published_at: datetime | None = None,
        scan_id: str | None = None,
    ) -> AutoWatchEpisode | None:
        """Idempotently register a verified 5/5 Radar episode in ON_RADAR state (or graduate a pre-ignition coil once)."""
        ep = build_auto_watch_episode(
            candidate,
            published_at=published_at,
            scan_id=scan_id,
            window_hours=self._window_hours,
        )
        if ep is None:
            return None
        ref_now = (published_at or ep.published_at).astimezone(UTC)
        with self._lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM radar_auto_watchlist WHERE episode_id = ?",
                (ep.episode_id,),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT * FROM radar_auto_watchlist WHERE radar_episode_id = ? LIMIT 1",
                    (ep.episode_id,),
                ).fetchone()
            if row is not None:
                existing_exact = self._row_to_episode(row)
                if existing_exact.status is AutoWatchStatus.WATCHLIST and (
                    existing_exact.was_promoted_to_watchlist or existing_exact.graduation_count >= 1
                ):
                    from algotrader.domain.requalification import emerging_requalification_allowed
                    if not (self._emerging_monitoring and emerging_requalification_allowed(existing_exact,candidate,ref_now)):
                        return None
                else:
                    return existing_exact

            # Check for any live episode on the same (symbol, direction):
            # - If already demoted to WATCHLIST (`was_promoted_to_watchlist=True`), block ping-pong re-entry!
            # - If a pre-ignition WATCHLIST coil (`was_promoted_to_watchlist=False`, `graduation_count==0`),
            #   graduate it IN-PLACE using the same `episode_id`!
            live_sym_row = conn.execute(
                """
                SELECT * FROM radar_auto_watchlist
                WHERE symbol = ? AND direction = ? AND status IN ('ON_RADAR', 'WATCHLIST')
                ORDER BY published_at DESC LIMIT 1
                """,
                (ep.symbol, ep.direction),
            ).fetchone()
            if live_sym_row is not None:
                live_ep = self._row_to_episode(live_sym_row)
                if live_ep.status is AutoWatchStatus.WATCHLIST:
                    graduation_price = ep.signal_price
                    if live_ep.graduation_count >= 1:
                        return None
                    if live_ep.was_promoted_to_watchlist:
                        if self._emerging_monitoring and live_ep.setup_label == "MOMENTUM_EMERGING_LONG":
                            from algotrader.domain.requalification import (
                                emerging_requalification_allowed,
                            )
                            if not emerging_requalification_allowed(live_ep,candidate,ref_now):
                                return None
                            graduation_price = Decimal(str(candidate["current_price"]))
                        # Block passive ping-pong re-entry, EXCEPT allow a single (graduation_count 0 -> 1)
                        # confirmed trigger-breakout graduation when price crosses trigger_price!
                        crossing_trigger = (
                            live_ep.trigger_price is not None
                            and live_ep.trigger_price > Decimal("0")
                            and graduation_price >= live_ep.trigger_price * Decimal("0.992")
                        )
                        if not crossing_trigger:
                            return None
                    activation_route = (
                        "G2_FUTURES_HOLD"
                        if has_verified_g2_graduation(candidate)
                        else "T10_DIRECT_FROM_WATCHLIST"
                    )
                    activation_plan = build_radar_activation_plan(
                        staging_episode_id=live_ep.episode_id,
                        radar_episode=ep,
                        activated_at=ref_now,
                        scan_id=scan_id,
                        activation_route=activation_route,
                    )
                    graduated = replace(
                        live_ep,
                        status=AutoWatchStatus.ON_RADAR,
                        radar_presence=RadarPresence.ON_RADAR,
                        radar_status_label=str(candidate.get("radar_status_label") or "KINETIC BREAKOUT"),
                        eviction_reason=None,
                        soft_gate_summary=None,
                        checklist=ep.checklist or live_ep.checklist,
                        graduation_count=live_ep.graduation_count + 1,
                        last_price=graduation_price,
                        last_checked_at=ref_now,
                        radar_episode_id=ep.episode_id,
                        radar_activation=activation_plan,
                        leadership_flow=ep.leadership_flow or live_ep.leadership_flow,
                    )
                    self._upsert_episode_locked(conn, graduated)
                    return graduated
                if (
                    live_ep.setup_label == ep.setup_label
                    and abs((ep.published_at - live_ep.published_at).total_seconds()) < 6 * 3600
                ):
                    if live_ep.radar_episode_id is None and ep.episode_id != live_ep.episode_id:
                        activation_route = (
                            "G2_FUTURES_HOLD"
                            if has_verified_g2_graduation(candidate)
                            else "T10_DIRECT_FROM_WATCHLIST"
                        )
                        activation_plan = live_ep.radar_activation or build_radar_activation_plan(
                            staging_episode_id=live_ep.episode_id,
                            radar_episode=ep,
                            activated_at=ref_now,
                            scan_id=scan_id,
                            activation_route=activation_route,
                        )
                        linked = replace(
                            live_ep,
                            radar_episode_id=ep.episode_id,
                            radar_activation=activation_plan,
                        )
                        self._upsert_episode_locked(conn, linked)
                        return linked
                    return live_ep
            ep_with_radar = replace(ep, radar_episode_id=ep.radar_episode_id or ep.episode_id)
            self._upsert_episode_locked(conn, ep_with_radar)
            return ep_with_radar

    def _apply_eviction_to_episode(
        self,
        ep: AutoWatchEpisode,
        *,
        eviction_event: Mapping[str, Any] | None,
        ref_now: datetime,
    ) -> AutoWatchEpisode:
        next_status, reason, soft_summary, updated_cl = classify_radar_eviction(
            ep,
            event=eviction_event,
            now=ref_now,
            unknown_telemetry_grace_cycles=self._unknown_telemetry_grace_cycles,
        )
        if next_status is AutoWatchStatus.WATCHLIST:
            is_transient_unk = reason == "transient_unknown_telemetry_grace"
            return replace(
                ep,
                status=AutoWatchStatus.WATCHLIST,
                radar_presence=RadarPresence.EVICTED_FROM_RADAR,
                radar_status_label="DATA GRACE WATCH" if is_transient_unk else "4/5 WATCHLIST",
                eviction_reason=reason,
                soft_gate_summary=soft_summary,
                checklist=updated_cl,
                was_promoted_to_watchlist=True,
                last_checked_at=ref_now,
                unknown_telemetry_streak=(ep.unknown_telemetry_streak + 1 if is_transient_unk else 0),
            )

        if reason == "max_retention_age_exceeded":
            event = eviction_event or {}
            exit_at = ref_now
            exit_px = None
            observed_at = None
            with contextlib.suppress(TypeError, ValueError, ArithmeticError):
                decision = datetime.fromisoformat(event.get("at", ""))
                if decision.utcoffset() is not None and ep.published_at <= decision <= ref_now:
                    exit_at = decision.astimezone(UTC)
                    observation = datetime.fromisoformat(event.get("observed_price_at", ""))
                    price = Decimal(str(event.get("observed_price")))
                    if (
                        observation.utcoffset() is not None
                        and max(ep.published_at, exit_at - timedelta(seconds=60)) <= observation <= exit_at
                        and price.is_finite() and price > 0
                    ):
                        exit_px = price
                        observed_at = observation.astimezone(UTC)
            ret = directional_return_pct(
                direction=ep.direction, reference_price=ep.signal_price, price=exit_px,
            ) if exit_px is not None else None
            return replace(
                ep, status=next_status, radar_presence=RadarPresence.EVICTED_FROM_RADAR,
                radar_status_label="TIME EXIT", eviction_reason=reason, resolution_reason=reason,
                checklist=updated_cl, soft_gate_summary=None, last_checked_at=ref_now,
                resolved_at=exit_at, endpoint_observed_at=observed_at,
                resolved_price=exit_px, resolved_return_pct=ret, current_return_pct=ret,
                last_price=exit_px if exit_px is not None else ep.last_price,
                last_observed_price=exit_px if exit_px is not None else ep.last_observed_price,
                has_observations=ep.has_observations or observed_at is not None,
                barrier_order_certified=False,
                measurement_status="retention_exit_measured" if observed_at is not None else "missing_endpoint",
            )

        raw_cand = eviction_event.get("candidate") if isinstance(eviction_event, Mapping) else None
        cand: Mapping[str, Any] = raw_cand if isinstance(raw_cand, Mapping) else {}
        raw_px = cand.get("current_price")
        resolved_px: Decimal | None = ep.last_observed_price
        if next_status is AutoWatchStatus.STOP_BREACHED:
            resolved_px = ep.stop_price
        elif next_status is AutoWatchStatus.TARGET_REACHED:
            resolved_px = ep.target_1
        elif raw_px is not None:
            with contextlib.suppress(Exception):
                d = Decimal(str(raw_px))
                if d.is_finite() and d > 0:
                    resolved_px = d

        ret = (
            directional_return_pct(
                direction=ep.direction,
                reference_price=ep.signal_price,
                price=resolved_px,
            )
            if resolved_px is not None and resolved_px > 0
            else None
        )
        has_obs = ep.has_observations or (resolved_px is not None and resolved_px > 0)
        peak_mfe = (
            (ret if ep.peak_mfe_pct is None else max(ep.peak_mfe_pct, ret))
            if ret is not None
            else ep.peak_mfe_pct
        )
        worst_mae = (
            (ret if ep.worst_mae_pct is None else min(ep.worst_mae_pct, ret))
            if ret is not None
            else ep.worst_mae_pct
        )
        is_barrier = next_status in (AutoWatchStatus.STOP_BREACHED, AutoWatchStatus.TARGET_REACHED)
        return replace(
            ep,
            status=next_status,
            radar_presence=RadarPresence.EVICTED_FROM_RADAR,
            radar_status_label=next_status.value.replace("_", " "),
            eviction_reason=reason,
            soft_gate_summary=None,
            checklist=updated_cl,
            last_price=resolved_px if resolved_px is not None else ep.last_price,
            last_observed_price=resolved_px,
            last_checked_at=ref_now,
            current_return_pct=ret,
            peak_mfe_pct=peak_mfe,
            worst_mae_pct=worst_mae,
            has_observations=has_obs,
            barrier_order_certified=ep.barrier_order_certified if is_barrier else False,
            endpoint_observed_at=ref_now if resolved_px is not None else ep.endpoint_observed_at,
            measurement_status=(
                "invalidation_mark" if next_status is AutoWatchStatus.HARD_INVALIDATED
                else "measured" if (not is_barrier and ret is not None) or ep.barrier_order_certified
                else "eviction_recorded"
            ),
            resolved_at=ref_now,
            resolved_price=resolved_px,
            resolved_return_pct=ret,
            resolution_reason=reason,
        )

    def sync_from_scan(
        self,
        *,
        published_opportunities: Sequence[Mapping[str, Any]],
        radar_events: Sequence[Mapping[str, Any]],
        now: datetime | None = None,
        scan_id: str | None = None,
        incremental: bool = False,
    ) -> int:
        """Maintain strict disjointness between live 5/5 Radar and 48h Potential Watchlist."""
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        enrolled_count = 0

        active_radar_by_symbol: dict[str, Mapping[str, Any]] = {}
        active_radar_by_episode_id: dict[str, Mapping[str, Any]] = {}
        for opp in published_opportunities:
            sym = str(opp.get("symbol", "")).upper().strip()
            if sym:
                active_radar_by_symbol[sym] = opp
            opp_ep_id = _extract_candidate_episode_id(opp)
            if opp_ep_id:
                active_radar_by_episode_id[opp_ep_id] = opp

        evictions_by_symbol: dict[str, Mapping[str, Any]] = {}
        evictions_by_episode_id: dict[str, Mapping[str, Any]] = {}
        for ev in radar_events:
            if isinstance(ev, Mapping) and ev.get("retained") is False:
                sym = str(ev.get("symbol", "")).upper().strip()
                if sym:
                    evictions_by_symbol[sym] = ev
                ev_ep_id = _extract_event_episode_id(ev)
                if ev_ep_id:
                    evictions_by_episode_id[ev_ep_id] = ev

        # Apply explicit episode-matched evictions (e.g. SUPERSEDED old thesis) BEFORE enrolling
        # newly published candidates so a <6h thesis replacement is never swallowed by dedup.
        applied_eviction_episode_ids: set[str] = set()
        if evictions_by_episode_id:
            with self._lock, self._get_connection() as conn:
                rows = conn.execute(
                    "SELECT * FROM radar_auto_watchlist WHERE status IN ('ON_RADAR', 'WATCHLIST')"
                ).fetchall()
                for row in rows:
                    ep = self._row_to_episode(row)
                    ev_for_ep = evictions_by_episode_id.get(ep.episode_id) or (
                        evictions_by_episode_id.get(ep.radar_episode_id)
                        if ep.radar_episode_id
                        else None
                    )
                    is_active_by_id = ep.episode_id in active_radar_by_episode_id or (
                        ep.radar_episode_id is not None
                        and ep.radar_episode_id in active_radar_by_episode_id
                    )
                    if ev_for_ep is not None and not is_active_by_id:
                        updated = self._apply_eviction_to_episode(
                            ep, eviction_event=ev_for_ep, ref_now=ref_now
                        )
                        self._upsert_episode_locked(conn, updated)
                        applied_eviction_episode_ids.add(ep.episode_id)
                        if ep.radar_episode_id:
                            applied_eviction_episode_ids.add(ep.radar_episode_id)

        for opp in published_opportunities:
            enrolled_ep = self.enroll_candidate(opp, published_at=ref_now, scan_id=scan_id)
            if enrolled_ep is not None:
                enrolled_count += 1
                active_radar_by_episode_id[enrolled_ep.episode_id] = opp
                if enrolled_ep.radar_episode_id:
                    active_radar_by_episode_id[enrolled_ep.radar_episode_id] = opp
                if isinstance(opp, dict):
                    opp["ledger_episode_id"] = enrolled_ep.episode_id
                    if enrolled_ep.radar_activation is not None:
                        opp["staging_episode_id"] = enrolled_ep.episode_id

        with self._lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM radar_auto_watchlist WHERE status IN ('ON_RADAR', 'WATCHLIST')"
            ).fetchall()
            for row in rows:
                ep = self._row_to_episode(row)
                ep_known_ids = {ep.episode_id} | (
                    {ep.radar_episode_id} if ep.radar_episode_id else set()
                )
                ev_for_ep = evictions_by_episode_id.get(ep.episode_id) or (
                    evictions_by_episode_id.get(ep.radar_episode_id)
                    if ep.radar_episode_id
                    else None
                )
                live_for_ep = active_radar_by_episode_id.get(ep.episode_id) or (
                    active_radar_by_episode_id.get(ep.radar_episode_id)
                    if ep.radar_episode_id
                    else None
                )
                live_for_sym = active_radar_by_symbol.get(ep.symbol)
                live_sym_ep_id = (
                    _extract_candidate_episode_id(live_for_sym)
                    if live_for_sym is not None
                    else None
                )

                # Skip episodes whose explicit eviction was already applied in the pre-enrollment
                # pass of this same scan (prevents double-incrementing transient grace streaks).
                if ep_known_ids & applied_eviction_episode_ids and live_for_ep is None:
                    continue

                # If this exact episode was explicitly evicted (including SUPERSEDED by a newer
                # thesis on the same symbol), apply its eviction instead of keeping it ON_RADAR.
                if ev_for_ep is not None and live_for_ep is None:
                    updated = self._apply_eviction_to_episode(
                        ep, eviction_event=ev_for_ep, ref_now=ref_now
                    )
                    self._upsert_episode_locked(conn, updated)
                    continue

                # Monotonic lock: a demoted WATCHLIST episode NEVER flips back to ON_RADAR.
                if ep.status is AutoWatchStatus.WATCHLIST and (
                    ep.was_promoted_to_watchlist or ep.graduation_count >= 1
                ):
                    continue

                # Same episode is live on 5/5 Radar (or live opportunity matches this symbol without
                # a distinct newer episode_id).
                is_same_live_episode = live_for_ep is not None or (
                    live_for_sym is not None
                    and (live_sym_ep_id is None or live_sym_ep_id in ep_known_ids)
                )
                if is_same_live_episode:
                    live_opp = live_for_ep or live_for_sym
                    assert live_opp is not None
                    raw_cl = live_opp.get("checklist")
                    cl = (
                        tuple(
                            {
                                "title": str(i.get("title", "")),
                                "passed": bool(i.get("passed") is True),
                                "status": str(
                                    i.get("status")
                                    or ("passed" if i.get("passed") is True else "failed")
                                ),
                                "detail": str(i.get("detail", "")),
                            }
                            for i in raw_cl
                            if isinstance(i, Mapping)
                        )
                        if isinstance(raw_cl, Sequence) and not isinstance(raw_cl, (str, bytes))
                        else ep.checklist
                    )
                    raw_live_lf = live_opp.get("leadership_flow")
                    next_lf = (
                        dict(raw_live_lf)
                        if isinstance(raw_live_lf, Mapping)
                        else ep.leadership_flow
                    )
                    updated = replace(
                        ep,
                        status=AutoWatchStatus.ON_RADAR,
                        radar_presence=RadarPresence.ON_RADAR,
                        radar_status_label=str(
                            live_opp.get("radar_status_label") or ep.radar_status_label
                        ),
                        eviction_reason=None,
                        soft_gate_summary=None,
                        checklist=cl or ep.checklist,
                        last_checked_at=ref_now,
                        leadership_flow=next_lf,
                    )
                    if updated != ep:
                        self._upsert_episode_locked(conn, updated)
                elif ep.status is AutoWatchStatus.ON_RADAR and not incremental:
                    ev_obj: Mapping[str, Any] | None = ev_for_ep
                    if ev_obj is None:
                        if live_for_sym is not None and live_sym_ep_id not in ep_known_ids:
                            # Replaced on live Radar by a distinct newer episode_id
                            sym_ev = evictions_by_symbol.get(ep.symbol)
                            ev_obj = sym_ev or {
                                "symbol": ep.symbol,
                                "state": "SUPERSEDED",
                                "retained": False,
                                "reason": "replaced_by_new_thesis",
                            }
                        else:
                            ev_obj = evictions_by_symbol.get(ep.symbol)
                    updated = self._apply_eviction_to_episode(
                        ep, eviction_event=ev_obj, ref_now=ref_now
                    )
                    self._upsert_episode_locked(conn, updated)
            self._deduplicate_watchlist_locked(conn, ref_now)
        return enrolled_count

    def _heal_premature_same_scan_superseded_locked(self, conn: sqlite3.Connection) -> int:
        """Delete corrupted rows killed by the legacy same-scan SUPERSEDED symbol-matching bug.

        When an older thesis was superseded in the same scan as a brand-new FRESH_COIL episode,
        the legacy symbol-only backfill marked the brand-new episode HARD_INVALIDATED with
        `replaced_by_new_thesis` within <= 60s of its own `published_at`. Removing those rows
        before chronological replay lets `backfill_from_radar_events_dir` reconstruct their true
        lifecycle (including soft promotion to WATCHLIST).
        """
        rows = conn.execute(
            """
            SELECT episode_id, published_at, resolved_at
            FROM radar_auto_watchlist
            WHERE status = 'HARD_INVALIDATED'
              AND eviction_reason = 'replaced_by_new_thesis'
              AND resolved_at IS NOT NULL
            """
        ).fetchall()
        corrupted_ids: list[tuple[str]] = []
        for row in rows:
            try:
                pub_dt = datetime.fromisoformat(str(row["published_at"])).astimezone(UTC)
                res_dt = datetime.fromisoformat(str(row["resolved_at"])).astimezone(UTC)
                if (res_dt - pub_dt).total_seconds() <= 60.0:
                    corrupted_ids.append((str(row["episode_id"]),))
            except Exception:
                continue
        if corrupted_ids:
            conn.executemany(
                "DELETE FROM radar_auto_watchlist WHERE episode_id = ?",
                corrupted_ids,
            )
        return len(corrupted_ids)

    def backfill_from_radar_events_dir(
        self,
        events_dir: Path | str = Path("data/radar_events"),
        *,
        lookback_days: int = 14,
        live_radar_symbols: Sequence[str] = (),
        now: datetime | None = None,
    ) -> int:
        """Chronologically replay recent radar_events JSON files into ON_RADAR / WATCHLIST / RESOLVED."""
        directory = Path(events_dir)
        if not directory.is_dir():
            return 0
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        cutoff = ref_now - timedelta(days=max(1, lookback_days))

        with self._lock, self._get_connection() as conn:
            self._heal_premature_same_scan_superseded_locked(conn)

        indexed: list[tuple[datetime, Path]] = []
        for path in directory.glob("*.json"):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                mtime = datetime.fromtimestamp(path.stat().st_mtime, UTC)
                if mtime < cutoff - timedelta(days=1):
                    continue
                doc = json.loads(path.read_text(encoding="utf-8"))
                if doc.get("schema") != "atlas-radar-events-v2":
                    continue
                at_raw = doc.get("at")
                at_dt = (
                    datetime.fromisoformat(at_raw).astimezone(UTC)
                    if isinstance(at_raw, str)
                    else mtime
                )
                if at_dt >= cutoff:
                    indexed.append((at_dt, path))
            except Exception:
                continue

        enrolled = 0
        live_set = {s.upper().strip() for s in live_radar_symbols if s}
        for file_at, path in sorted(indexed, key=lambda item: item[0]):
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
                scan_id = str(doc.get("scan_id") or "") or None
                events = doc.get("events") or []

                # 1. Process evictions FIRST (matched by episode_id, falling back to symbol
                #    only when episode_id is absent) so a same-scan SUPERSEDED / INVALIDATED
                #    event for an OLD thesis can NEVER kill a brand-new FRESH_COIL episode.
                evictions_by_ep_id: dict[str, Mapping[str, Any]] = {}
                evictions_by_sym_fallback: dict[str, Mapping[str, Any]] = {}
                fresh_ep_ids_in_file: set[str] = set()
                for ev in events:
                    if not isinstance(ev, Mapping):
                        continue
                    if ev.get("state") == "FRESH_COIL" and ev.get("retained") is True:
                        cand = ev.get("candidate")
                        if isinstance(cand, Mapping):
                            cid = _extract_candidate_episode_id(cand)
                            if cid:
                                fresh_ep_ids_in_file.add(cid)
                    elif ev.get("retained") is False:
                        ev_ep_id = _extract_event_episode_id(ev)
                        if ev_ep_id:
                            evictions_by_ep_id[ev_ep_id] = ev
                        else:
                            sym = str(ev.get("symbol", "")).upper().strip()
                            if sym:
                                evictions_by_sym_fallback[sym] = ev

                has_policy_reset = any(
                    isinstance(ev, Mapping) and ev.get("state") == "POLICY_CHANGED"
                    for ev in events
                )
                if has_policy_reset:
                    with self._lock, self._get_connection() as conn:
                        prior_rows = conn.execute(
                            "SELECT * FROM radar_auto_watchlist WHERE status IN ('ON_RADAR', 'WATCHLIST')"
                        ).fetchall()
                        for prow in prior_rows:
                            pep = self._row_to_episode(prow)
                            if pep.published_at <= file_at + timedelta(seconds=60):
                                retired_ep = self._apply_eviction_to_episode(
                                    pep,
                                    eviction_event={
                                        "symbol": pep.symbol,
                                        "state": "POLICY_CHANGED",
                                        "retained": False,
                                        "reason": "screening_policy_changed_requires_fresh_qualification",
                                    },
                                    ref_now=file_at,
                                )
                                self._upsert_episode_locked(conn, retired_ep)

                if evictions_by_ep_id or evictions_by_sym_fallback:
                    with self._lock, self._get_connection() as conn:
                        rows = conn.execute(
                            "SELECT * FROM radar_auto_watchlist WHERE status = 'ON_RADAR'"
                        ).fetchall()
                        for row in rows:
                            ep = self._row_to_episode(row)
                            if ep.episode_id in fresh_ep_ids_in_file:
                                continue
                            ev_obj = evictions_by_ep_id.get(ep.episode_id)
                            if ev_obj is None:
                                fallback = evictions_by_sym_fallback.get(ep.symbol)
                                if fallback is not None and ep.published_at <= file_at + timedelta(seconds=60):
                                    ev_obj = fallback
                            if ev_obj is None:
                                continue
                            updated = self._apply_eviction_to_episode(
                                ep, eviction_event=ev_obj, ref_now=file_at
                            )
                            self._upsert_episode_locked(conn, updated)

                # 2. Enroll brand-new FRESH_COIL episodes AFTER prior-episode evictions.
                for ev in events:
                    if not isinstance(ev, Mapping):
                        continue
                    if ev.get("state") != "FRESH_COIL" or ev.get("retained") is not True:
                        continue
                    cand = ev.get("candidate")
                    if not isinstance(cand, Mapping):
                        continue
                    ev_at_raw = ev.get("at") or doc.get("at")
                    ev_at = (
                        datetime.fromisoformat(ev_at_raw).astimezone(UTC)
                        if isinstance(ev_at_raw, str)
                        else file_at
                    )
                    new_ep = self.enroll_candidate(cand, published_at=ev_at, scan_id=scan_id)
                    if new_ep is not None:
                        enrolled += 1
                        # Ensure no older ON_RADAR thesis on the same symbol stays orphaned
                        with self._lock, self._get_connection() as conn:
                            older_rows = conn.execute(
                                """
                                SELECT * FROM radar_auto_watchlist
                                WHERE symbol = ? AND status = 'ON_RADAR' AND episode_id != ?
                                """,
                                (new_ep.symbol, new_ep.episode_id),
                            ).fetchall()
                            for older_row in older_rows:
                                older_ep = self._row_to_episode(older_row)
                                if older_ep.published_at < new_ep.published_at:
                                    superseded = self._apply_eviction_to_episode(
                                        older_ep,
                                        eviction_event={
                                            "symbol": older_ep.symbol,
                                            "state": "SUPERSEDED",
                                            "retained": False,
                                            "reason": "replaced_by_new_thesis",
                                        },
                                        ref_now=ev_at,
                                    )
                                    self._upsert_episode_locked(conn, superseded)
            except Exception:
                continue

        if live_set:
            with self._lock, self._get_connection() as conn:
                rows = conn.execute(
                    "SELECT * FROM radar_auto_watchlist WHERE status = 'WATCHLIST' ORDER BY published_at DESC"
                ).fetchall()
                promoted_syms: set[str] = set()
                for row in rows:
                    ep = self._row_to_episode(row)
                    if ep.was_promoted_to_watchlist or ep.graduation_count >= 1:
                        continue
                    if ep.symbol in live_set and ep.symbol not in promoted_syms:
                        promoted_syms.add(ep.symbol)
                        self._upsert_episode_locked(
                            conn,
                            replace(
                                ep,
                                status=AutoWatchStatus.ON_RADAR,
                                radar_presence=RadarPresence.ON_RADAR,
                                eviction_reason=None,
                                soft_gate_summary=None,
                            ),
                        )
        return enrolled

    def apply_scan_gate_reverification(
        self,
        scan_long_gate_audit: Mapping[str, Mapping[str, Any]],
        *,
        scan_id: str | None = None,
        now: datetime | None = None,
        quotes: Mapping[str, Quote] | None = None,
        min_consecutive_failures: int = 2,
        underwater_threshold_pct: Decimal = Decimal("-1.5"),
        max_quote_age_seconds: float = 300.0,
    ) -> int:
        """Evict active Watchlist LONG coils that persistently fail Core hard structural gates.

        Zero extra exchange calls: consumes the completed hourly scan's decision summary.
        Strictly requires a fresh, valid, un-reused book `Quote` within `max_quote_age_seconds`
        of `now` before counting any strike or evicting (never falls back to `last_checked_at`),
        and records decision time (`resolved_at`) separately from quote time (`endpoint_observed_at`).
        """
        if not scan_long_gate_audit or not quotes:
            return 0
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        evicted = 0
        with self._lock, self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT * FROM radar_auto_watchlist WHERE status = 'WATCHLIST'"
            ).fetchall()
            for row in rows:
                ep = self._row_to_episode(row)
                if ep.direction.lower() != "long" or ep.setup_label == "RECOVERY_RECLAIM_LONG":
                    continue
                if scan_id and ep.last_gate_audit_scan_id == scan_id:
                    continue
                if ep.source_scan_id and scan_id and ep.source_scan_id == scan_id:
                    continue
                if (ref_now - ep.published_at).total_seconds() < 600.0:
                    continue

                verdict = scan_long_gate_audit.get(ep.symbol.upper().strip())
                if not isinstance(verdict, Mapping):
                    continue
                status = str(verdict.get("status") or "")
                if status == "unavailable":
                    continue

                # Strictly require an explicit fresh, valid book quote for this symbol;
                # never fall back to cached `last_observed_price` / `last_checked_at`.
                q = quotes.get(ep.symbol)
                if (
                    q is None
                    or not q.is_valid_book
                    or not q.last.is_finite()
                    or q.last <= Decimal("0")
                    or not q.is_fresh_at(
                        ref_now,
                        max_age_seconds=max_quote_age_seconds,
                        max_future_seconds=5.0,
                    )
                ):
                    continue
                obs_at = (q.book_observed_at or q.exchange_observed_at or q.observed_at).astimezone(UTC)
                if obs_at < ep.published_at or ep.signal_price <= Decimal("0"):
                    continue
                if ep.last_gate_audit_observed_at is not None and obs_at <= ep.last_gate_audit_observed_at:
                    # Same quote observation already audited -> never count twice!
                    continue
                obs_px = q.last

                cur_ret = directional_return_pct(
                    direction=ep.direction,
                    reference_price=ep.signal_price,
                    price=obs_px,
                )

                if (
                    status == "hard_gate_failed"
                    and not ep.breakout_touched
                    and cur_ret <= underwater_threshold_pct
                ):
                    next_streak = ep.scan_gate_fail_streak + 1
                    reasons = [str(r) for r in (verdict.get("reasons") or ()) if r]
                    if next_streak >= max(1, min_consecutive_failures):
                        reason_suffix = ",".join(reasons[:2]) if reasons else "structural"
                        inv_reason = f"watchlist_scan_gate_failed:{reason_suffix}"
                        failed_titles = {
                            _SCAN_GATE_TO_CHECKLIST_TITLE[r]
                            for r in reasons
                            if r in _SCAN_GATE_TO_CHECKLIST_TITLE
                        }
                        updated_chk = tuple(
                            (
                                {
                                    **item,
                                    "passed": False,
                                    "status": "failed",
                                    "detail": (
                                        f"Failed Core scan structural gate ({reason_suffix}) "
                                        f"for {next_streak} consecutive scans while underwater — Watchlist invalidated"
                                    ),
                                }
                                if item.get("title") in failed_titles
                                else item
                            )
                            for item in ep.checklist
                        )
                        updated = replace(
                            ep,
                            status=AutoWatchStatus.HARD_INVALIDATED,
                            radar_status_label="HARD INVALIDATED",
                            eviction_reason=inv_reason,
                            checklist=updated_chk,
                            last_price=obs_px,
                            last_observed_price=obs_px,
                            last_checked_at=ref_now,
                            current_return_pct=cur_ret,
                            has_observations=True,
                            endpoint_observed_at=obs_at,
                            measurement_status="invalidation_mark",
                            resolved_at=ref_now,
                            resolved_price=obs_px,
                            resolved_return_pct=cur_ret,
                            resolution_reason=inv_reason,
                            scan_gate_fail_streak=next_streak,
                            last_gate_audit_scan_id=scan_id,
                            last_gate_audit_observed_at=obs_at,
                        )
                        self._upsert_episode_locked(conn, updated)
                        evicted += 1
                    else:
                        self._upsert_episode_locked(
                            conn,
                            replace(
                                ep,
                                scan_gate_fail_streak=next_streak,
                                last_gate_audit_scan_id=scan_id,
                                last_gate_audit_observed_at=obs_at,
                            ),
                        )
                elif ep.scan_gate_fail_streak != 0 or (scan_id and ep.last_gate_audit_scan_id != scan_id):
                    self._upsert_episode_locked(
                        conn,
                        replace(
                            ep,
                            scan_gate_fail_streak=0,
                            last_gate_audit_scan_id=scan_id,
                            last_gate_audit_observed_at=obs_at,
                        ),
                    )
        return evicted

    def refresh_due(
        self,
        *,
        now: datetime | None = None,
        cooldown_seconds: float = 30.0,
    ) -> bool:
        """Return True when the 30s singleflight refresh cooldown has elapsed."""
        if self._last_refresh_at is None:
            return True
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        return (ref_now - self._last_refresh_at).total_seconds() >= cooldown_seconds

    def list_episodes(
        self,
        *,
        days: int = 14,
        now: datetime | None = None,
    ) -> list[AutoWatchEpisode]:
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        cutoff = (ref_now - timedelta(days=max(1, days))).isoformat()
        with self._lock, self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM radar_auto_watchlist
                WHERE status IN ('ON_RADAR', 'WATCHLIST') OR published_at >= ?
                ORDER BY published_at DESC
                """,
                (cutoff,),
            ).fetchall()
        return [self._row_to_episode(r) for r in rows]

    async def refresh_and_evaluate(
        self,
        market_data: MarketDataPort,
        instruments: Sequence[Instrument],
        *,
        force_refresh: bool = False,
        internal_scheduler: bool = False,
        now: datetime | None = None,
        preloaded_quotes: Mapping[str, Quote] | None = None,
        preloaded_candles_1h: Mapping[str, Sequence[Candle]] | None = None,
        preloaded_candles_4h: Mapping[str, Sequence[Candle]] | None = None,
    ) -> list[AutoWatchEpisode]:
        """Evaluate all ON_RADAR and WATCHLIST episodes against live Binance quotes & 1h/4h klines.

        Respects the 30s singleflight cooldown for external/operator force refreshes;
        only `internal_scheduler=True` (post-scan hook) may bypass cooldown.
        """
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        if not internal_scheduler and not self.refresh_due(now=ref_now):
            return self.list_episodes(now=ref_now)

        async with self._refresh_lock:
            ref_now = (now or datetime.now(UTC)).astimezone(UTC)
            if not internal_scheduler and not self.refresh_due(now=ref_now):
                return self.list_episodes(now=ref_now)

            all_eps = self.list_episodes(now=ref_now)
            live_eps = [e for e in all_eps if e.is_live_tracked]
            pending_evidence = sorted(
                (e for e in all_eps if _needs_terminal_evidence(e, ref_now)),
                key=lambda e: (e.last_checked_at or e.published_at, e.episode_id),
            )[:WATCHLIST_MINUTE_REQUEST_CAP]
            pending_ids = {e.episode_id for e in pending_evidence}
            post_t1_eps = [
                e
                for e in all_eps
                if e.status is AutoWatchStatus.TARGET_REACHED
                and e.resolved_at is not None
                and e.expires_at + timedelta(hours=1) >= ref_now
            ]
            if not live_eps and not post_t1_eps and not pending_evidence:
                self._last_refresh_at = ref_now
                return all_eps

            inst_map = {inst.id.symbol: inst for inst in instruments}
            active_symbols = sorted({e.symbol for e in (*live_eps, *post_t1_eps)})
            candle_symbols = sorted(set(active_symbols) | {e.symbol for e in pending_evidence})

            # 1. Reuse fresh Stage-0 quotes when available (ALFA v3.7 P0-4 saves 55 weight);
            # fall back to live bulk quotes ONLY for symbols missing from preloaded_quotes.
            live_quotes: dict[str, tuple[Decimal, datetime]] = {}
            watchlist_books: dict[str, Quote] = {}
            missing_quote_insts: list[Instrument] = []
            for s in active_symbols:
                inst = inst_map.get(s)
                if inst is None:
                    continue
                pq = preloaded_quotes.get(s) if preloaded_quotes else None
                if pq is not None and pq.is_valid_book and pq.is_fresh_at(ref_now, max_age_seconds=300.0):
                    obs_dt = pq.exchange_observed_at or pq.observed_at
                    live_quotes[s] = (pq.mid, obs_dt)
                    watchlist_books[s] = pq
                else:
                    missing_quote_insts.append(inst)
            if missing_quote_insts:
                with contextlib.suppress(Exception):
                    quotes = await asyncio.wait_for(market_data.quotes(missing_quote_insts), timeout=6.0)
                    for q in quotes:
                        if q.is_valid_book and q.is_fresh_at(ref_now, max_age_seconds=300.0):
                            obs_dt = q.exchange_observed_at or q.observed_at
                            live_quotes[q.instrument_id.symbol] = (q.mid, obs_dt)
                            watchlist_books[q.instrument_id.symbol] = q
            self._watchlist_books = {ep.episode_id: watchlist_books[ep.symbol] for ep in live_eps
                                     if ep.symbol in watchlist_books}

            # 2. Fetch 1h candles covering each symbol's earliest active published_at + true 200-bar 4h candles
            #    ONLY for active WATCHLIST long non-recovery episodes (ALFA v3.7 P0-4 + P1-2: reuse Stage-1 candles first,
            #    eliminating 55-bar EMA50 warmup bias while keeping ON_RADAR refresh to 1 candle call/symbol).
            earliest_by_symbol: dict[str, datetime] = {}
            needs_4h_ema_symbols: set[str] = set()
            for ep in (*live_eps, *post_t1_eps, *pending_evidence):
                anchor_dt = ep.resolved_at if (ep.episode_id not in pending_ids
                    and ep.status is AutoWatchStatus.TARGET_REACHED and ep.resolved_at is not None) else ep.published_at
                prev = earliest_by_symbol.get(ep.symbol)
                if prev is None or anchor_dt < prev:
                    earliest_by_symbol[ep.symbol] = anchor_dt
                if (
                    ep.status is AutoWatchStatus.WATCHLIST
                    and ep.direction.lower() != "short"
                    and ep.setup_label != "RECOVERY_RECLAIM_LONG"
                ):
                    needs_4h_ema_symbols.add(ep.symbol)

            sem = asyncio.Semaphore(8)
            candles_by_symbol: dict[str, Sequence[Candle]] = {}
            candles_4h_by_symbol: dict[str, Sequence[Candle]] = {}

            async def _fetch_candles(sym: str) -> None:
                inst = inst_map.get(sym)
                if inst is None:
                    return
                earliest_pub = earliest_by_symbol.get(sym, ref_now - timedelta(hours=72))
                age_hours = max(0, int((ref_now - earliest_pub).total_seconds() // 3600))
                pre_1h = preloaded_candles_1h.get(sym) if preloaded_candles_1h else None
                pre_4h = preloaded_candles_4h.get(sym) if preloaded_candles_4h else None
                if pre_1h and len(pre_1h) >= age_hours + 2:
                    candles_by_symbol[sym] = pre_1h
                else:
                    # Keep 1h fetch compact (<= 96 bars = weight 1) when 4h EMA50 uses true 4h candles
                    needed_1h = min(500, max(72, age_hours + 6))
                    async with sem:
                        with contextlib.suppress(Exception):
                            bars = await asyncio.wait_for(
                                market_data.candles(inst, "1h", needed_1h),
                                timeout=6.0,
                            )
                            candles_by_symbol[sym] = bars
                if pre_4h and len(pre_4h) >= 50:
                    candles_4h_by_symbol[sym] = pre_4h
                elif sym in needs_4h_ema_symbols:
                    async with sem:
                        with contextlib.suppress(Exception):
                            bars_4h = await asyncio.wait_for(
                                market_data.candles(inst, "4h", 200),
                                timeout=6.0,
                            )
                            candles_4h_by_symbol[sym] = bars_4h

            await asyncio.gather(*(_fetch_candles(s) for s in candle_symbols))

            subhour_by_ep: dict[str, list[Candle]] = {}
            requests: dict[tuple[str, datetime], list[str]] = {}
            for ep in (*pending_evidence, *live_eps):
                pub = ep.published_at.astimezone(UTC)
                boundary = min(ep.resolved_at or ref_now, ep.expires_at, ref_now)
                pub_hour = pub.replace(minute=0, second=0, microsecond=0)
                end_hour = boundary.replace(minute=0, second=0, microsecond=0)
                hours: set[datetime] = set()
                if pub_hour < pub:
                    hours.add(pub_hour)
                if end_hour < boundary and (ep.is_resolved or boundary == ep.expires_at):
                    hours.add(end_hour)
                for start in sorted(hours):
                    if start + timedelta(minutes=1) > ref_now:
                        continue
                    key = (ep.symbol, start)
                    cached = self._hour_1m_cache.get(key)
                    if cached is not None:
                        subhour_by_ep.setdefault(ep.episode_id, []).extend(cached)
                        continue
                    if start == pub_hour and start != end_hour:
                        hourly = closed_watchlist_candle_grid(
                            candles_by_symbol.get(ep.symbol, ()), timedelta(hours=1), ref_now,
                        ).get(start)
                        if hourly is not None:
                            is_short = ep.direction.lower() == "short"
                            low, high = sorted((ep.stop_price, ep.target_1))
                            retest_possible = ep.execution_mode not in BREAKOUT_ONLY_MODES and (
                                hourly.high >= ep.entry_price if is_short else hourly.low <= ep.entry_price
                            )
                            trigger_possible = ep.trigger_price is not None and (
                                hourly.low <= ep.trigger_price if is_short else hourly.high >= ep.trigger_price
                            )
                            if low < hourly.low <= hourly.high < high and not (retest_possible or trigger_possible):
                                continue
                    if ep.symbol in inst_map:
                        requests.setdefault(key, []).append(ep.episode_id)

            ranged_minutes = getattr(market_data, "minute_candles_between", None)

            async def fetch_minutes(key: tuple[str, datetime]) -> None:
                symbol, start = key
                if not callable(ranged_minutes):
                    return
                end = min(start + timedelta(hours=1), ref_now.replace(second=0, microsecond=0))
                async with sem:
                    with contextlib.suppress(Exception):
                        raw = await asyncio.wait_for(ranged_minutes(inst_map[symbol], start, end), timeout=6.0)
                        grid = closed_watchlist_candle_grid(raw, timedelta(minutes=1), end)
                        bars = tuple(c for opened, c in grid.items() if start <= opened < end)
                        for eid in requests[key]:
                            subhour_by_ep.setdefault(eid, []).extend(bars)
                        opens = {c.opened_at for c in bars}
                        if len(bars) == 60 and opens == {start + timedelta(minutes=i) for i in range(60)}:
                            if len(self._hour_1m_cache) >= 256:
                                self._hour_1m_cache.pop(next(iter(self._hour_1m_cache)))
                            self._hour_1m_cache[key] = bars

            keys = sorted(requests)
            if keys and callable(ranged_minutes):
                cursor = self._minute_request_cursor
                after = [k for k in keys if cursor is not None and k > cursor]
                before = [k for k in keys if cursor is None or k <= cursor]
                scheduled = (after + before)[:WATCHLIST_MINUTE_REQUEST_CAP]
                self._minute_request_cursor = scheduled[-1]
                await asyncio.gather(*(fetch_minutes(k) for k in scheduled))

            # 3. Validate the rows used to plan the fetch before applying its results.
            with self._lock, self._get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                for snapshot in {
                    ep.episode_id: ep for ep in (*live_eps, *post_t1_eps, *pending_evidence)
                }.values():
                    row = conn.execute(
                        "SELECT * FROM radar_auto_watchlist WHERE episode_id = ?",
                        (snapshot.episode_id,),
                    ).fetchone()
                    if row is None:
                        continue
                    ep = self._row_to_episode(row)
                    # A different row may need different candle coverage, or already
                    # hold newer continuation data. Let the next refresh evaluate it.
                    if ep != snapshot or (ep.last_checked_at is not None and ep.last_checked_at > ref_now):
                        continue

                    q_pair = live_quotes.get(ep.symbol)
                    if ep.is_live_tracked:
                        updated = evaluate_auto_watch_episode(
                            ep,
                            candles=candles_by_symbol.get(ep.symbol, ()),
                            candles_4h=candles_4h_by_symbol.get(ep.symbol, ()),
                            emerging_monitoring=self._emerging_monitoring,
                            live_price=q_pair[0] if q_pair else None,
                            live_observed_at=q_pair[1] if q_pair else None,
                            now=ref_now,
                            subhour_candles=subhour_by_ep.get(ep.episode_id, ()),
                        )
                        self._upsert_episode_locked(conn, updated)
                        continue

                    if ep.episode_id in pending_ids:
                        updated = _repair_terminal_evidence(
                            ep, candles_by_symbol.get(ep.symbol, ()),
                            subhour_by_ep.get(ep.episode_id, ()), ref_now,
                        )
                        self._upsert_episode_locked(conn, updated)
                        if updated.status is not AutoWatchStatus.TARGET_REACHED or updated.is_measured_outcome:
                            continue
                        ep = updated

                    cont_px = q_pair[0] if q_pair is not None else None
                    cont_obs_at = q_pair[1] if q_pair is not None else None
                    cont_bars = (
                        candles_by_symbol.get(ep.symbol)
                        or (preloaded_candles_1h.get(ep.symbol) if preloaded_candles_1h else None)
                        or ()
                    )
                    cont_updated = update_post_t1_continuation(
                        ep,
                        candles=cont_bars,
                        live_price=cont_px,
                        live_observed_at=cont_obs_at,
                        now=ref_now,
                    )
                    if cont_updated.post_t1_continuation != ep.post_t1_continuation:
                        self._upsert_episode_locked(conn, cont_updated)

            self._last_refresh_at = ref_now
            return self.list_episodes(now=ref_now)

    def record_invalidation_followthrough(
        self, episode_id: str, symbol: str, candles: Sequence[Candle], *, now: datetime | None = None,
    ) -> bool:
        """Grade an explicit episode from saved candles, outside all scan and request paths."""
        def read_episode(conn: sqlite3.Connection) -> sqlite3.Row | None:
            row = conn.execute(
                "SELECT * FROM radar_auto_watchlist WHERE episode_id = ? AND symbol = ?",
                (episode_id, symbol),
            ).fetchone()
            return cast(sqlite3.Row | None, row)

        with self._lock, self._get_connection() as conn:
            snapshot = read_episode(conn)
        if snapshot is None:
            return False
        episode = self._row_to_episode(snapshot)
        if episode.invalidation_followthrough is not None:
            return False
        result = grade_invalidation_followthrough(episode, candles, now=now or datetime.now(UTC))
        if result is None:
            return False
        with self._lock, self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if read_episode(conn) != snapshot:
                return False
            metadata = replace(episode, invalidation_followthrough=result).measurement_dict()
            if episode.measurement_status != "legacy_unverified":
                metadata = {**json.loads(snapshot["measurement_json"]), **metadata}
            conn.execute(
                "UPDATE radar_auto_watchlist SET measurement_json = ? WHERE episode_id = ?",
                (json.dumps(metadata, allow_nan=False), episode_id),
            )
        return True

    def build_response(
        self,
        *,
        days: int = 14,
        live_radar_symbols: Sequence[str] = (),
        now: datetime | None = None,
        early_recovery_enabled: bool = True,
        g2_supported_families: frozenset[str] = DEFAULT_G2_WATCH_FAMILIES,
        scout_quotes: Mapping[str, Quote] | None = None,
    ) -> dict[str, Any]:
        """Serialize disjoint 48h Potential Watchlist, On-Radar cohort, Resolved Outcomes, and Summary."""
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        episodes = self.list_episodes(days=days, now=ref_now)
        if not early_recovery_enabled:
            episodes = [e for e in episodes if e.setup_label != "RECOVERY_RECLAIM_LONG"]
        live_set = {s.upper().strip() for s in live_radar_symbols if s}

        # Strict disjointness + 1-active-card-per-(symbol, direction) deduplication
        watchlist: list[AutoWatchEpisode] = []
        seen_watchlist_pairs: set[tuple[str, str]] = set()
        for e in episodes:
            if e.status is AutoWatchStatus.WATCHLIST and e.symbol not in live_set:
                pair = (e.symbol.upper().strip(), e.direction.lower().strip())
                if pair not in seen_watchlist_pairs:
                    seen_watchlist_pairs.add(pair)
                    watchlist.append(e)
        on_radar = [
            e
            for e in episodes
            if e.status is AutoWatchStatus.ON_RADAR or (e.is_live_tracked and e.symbol in live_set)
        ]
        resolved = [e for e in episodes if e.is_resolved]
        resolved.sort(key=lambda e: e.resolved_at or e.published_at, reverse=True)
        summary = compute_performance_summary(episodes)
        watchlist_dicts = []
        for episode in watchlist:
            card = episode.as_dict(now=ref_now, g2_supported_families=g2_supported_families)
            scout_quote = scout_quotes.get(episode.episode_id) if scout_quotes is not None else None
            watchlist_quote = self._watchlist_books.get(episode.episode_id)
            quote = max(
                (
                    q
                    for q in (scout_quote, watchlist_quote)
                    if q is not None
                    and q.is_valid_book
                    and q.is_fresh_at(
                        ref_now,
                        max_age_seconds=WATCHLIST_DISPLAY_QUOTE_MAX_AGE_SECONDS,
                        max_future_seconds=0,
                    )
                ),
                key=lambda q: q.book_observed_at or q.observed_at,
                default=None,
            )
            attention = watchlist_quote_attention(
                episode,
                quote,
                ref_now,
                max_quote_age_seconds=WATCHLIST_DISPLAY_QUOTE_MAX_AGE_SECONDS,
            )
            card["watchlist_readiness"]["attention"] = attention
            trigger = episode.trigger_price
            if quote is not None and trigger is not None and trigger > 0:
                card["watchlist_readiness"]["ask_dist_to_trigger_pct"] = round(
                    float((trigger - quote.ask) / trigger * 100), 2
                )
            watchlist_dicts.append(card)

        from algotrader.domain.leadership_flow import (
            extract_leadership_flow_score,
            is_leadership_flow_fresh,
        )

        def _fresh_lf_score(item: dict[str, Any]) -> float | None:
            if not self._leadership_flow_ranking_enabled:
                return None
            lf = item.get("leadership_flow")
            if not is_leadership_flow_fresh(lf, ref_now, max_age_hours=6.0):
                return None
            return extract_leadership_flow_score(lf)

        def _is_active_lf_laggard(item: dict[str, Any]) -> bool:
            lf = item.get("leadership_flow")
            if not isinstance(lf, Mapping):
                return False
            # Enforce the same strict 6.0h freshness window as `_fresh_lf_score` and the
            # frontend Focus classifier so stale enrollment flow scores never demote cards.
            if not is_leadership_flow_fresh(lf, ref_now, max_age_hours=6.0):
                return False
            tier = str(lf.get("tier") or "").upper().strip()
            if tier == "LAGGARD":
                return True
            score_val = extract_leadership_flow_score(lf)
            return score_val is not None and score_val < 45.0

        def _watchlist_card_sort_key(
            item: dict[str, Any],
        ) -> tuple[int, int, int, int, float, float, float, str]:
            readiness = item["watchlist_readiness"]
            stage_rank = 0 if readiness.get("watch_stage") in ("ARMED_G2_CONFIRMATION", "ON_RADAR") else 1
            att = str(readiness.get("attention") or "AWAITING_FRESH_BOOK")
            att_rank = ATTENTION_RANK.get(att, 9)
            # Sort low-flow LAGGARD (<45) cards below LEADER/STRONG/NEUTRAL within the same attention tier
            # without hiding or removing them from Watchlist or Scout eligibility.
            lf_laggard_rank = 1 if _is_active_lf_laggard(item) else 0
            lf_score = _fresh_lf_score(item)
            has_lf = 0 if lf_score is not None else 1
            neg_lf = -lf_score if lf_score is not None else 0.0
            use_ask_dist = att in ("NEAR_VIABLE_TRIGGER", "AWAITING_PULLBACK")
            distance = readiness.get("ask_dist_to_trigger_pct") if use_ask_dist else item.get("dist_to_trigger_pct")
            magnitude = abs(float(distance)) if isinstance(distance, (float, int)) else float("inf")
            return stage_rank, att_rank, lf_laggard_rank, has_lf, neg_lf, magnitude, -float(item.get("score") or 0), item["symbol"]

        watchlist_dicts.sort(key=_watchlist_card_sort_key)
        on_radar_dicts = [
            e.as_dict(now=ref_now, g2_supported_families=g2_supported_families)
            for e in on_radar
        ]
        if self._leadership_flow_ranking_enabled:
            on_radar_dicts.sort(
                key=lambda item: (
                    0 if _fresh_lf_score(item) is not None else 1,
                    -(_fresh_lf_score(item) or 0.0),
                    -float(item.get("score") or 0.0),
                    str(item.get("symbol") or ""),
                )
            )
        armed_g2_count = sum(
            1
            for item in watchlist_dicts
            if (item.get("watchlist_readiness") or {}).get("watch_stage") == "ARMED_G2_CONFIRMATION"
        )
        near_viable_trigger_count = sum(
            1
            for item in watchlist_dicts
            if (item.get("watchlist_readiness") or {}).get("watch_stage") == "ARMED_G2_CONFIRMATION"
            and (item.get("watchlist_readiness") or {}).get("attention") == "NEAR_VIABLE_TRIGGER"
        )
        building_base_count = sum(
            1
            for item in watchlist_dicts
            if (item.get("watchlist_readiness") or {}).get("watch_stage") == "ARMED_G2_CONFIRMATION"
            and (item.get("watchlist_readiness") or {}).get("attention") == "BUILDING_BASE"
        )
        monitoring_only_count = len(watchlist_dicts) - armed_g2_count
        low_payoff_count = sum(
            1
            for item in watchlist_dicts
            if (item.get("watchlist_readiness") or {}).get("low_post_trigger_payoff") is True
        )
        return {
            "window_hours": self._window_hours,
            "lookback_days": days,
            "generated_at": ref_now.isoformat(),
            "watchlist": watchlist_dicts,
            "active": watchlist_dicts,
            "on_radar": on_radar_dicts,
            "resolved": [
                e.as_dict(now=ref_now, g2_supported_families=g2_supported_families)
                for e in resolved
            ],
            "watchlist_readiness_summary": {
                "armed_g2_count": armed_g2_count,
                "near_viable_trigger_count": near_viable_trigger_count,
                "building_base_count": building_base_count,
                "monitoring_only_count": monitoring_only_count,
                "low_post_trigger_payoff_count": low_payoff_count,
                "g2_supported_families": sorted(g2_supported_families),
            },
            "summary": summary["overall"],
            "on_radar_cohort": summary["on_radar_cohort"],
            "evicted_from_radar_cohort": summary["evicted_from_radar_cohort"],
            "daily_breakdown": summary["daily_breakdown"],
            "archetype_breakdown": summary["archetype_breakdown"],
            "semantics": summary["semantics"],
        }
