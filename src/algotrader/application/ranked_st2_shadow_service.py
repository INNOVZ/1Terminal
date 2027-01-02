"""Durable, archive-only, read-only paired shadow service for `ranked-st2-observer-v2`.

Architectural invariants:
- Zero exchange/network calls: reads ONLY completed checksummed `ScanRecord` archives.
- Zero live admission impact: `publication_enabled=False`, never writes to Radar or Watchlist.
- Zero scan-lock delay: MUST only be invoked strictly AFTER `_scan_execution_lock` is released
  inside an off-thread worker (`asyncio.to_thread`) with short SQLite lock timeouts
  (`timeout=0.5`, `PRAGMA busy_timeout = 500`).
- Restart-safe: persists `RankedST2Observer` state (`last_decision_at`, `used_slot`, per-arm
  48h `seen` dedup map) and every scan observation (including archived bid/ask quotes and the
  canonical `$5M / +10%` hourly Top-10 board) atomically in SQLite.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Lock
from typing import Any

from algotrader.application.ranked_st2_observer import (
    ALL_ARMS,
    ARMS,
    BASE_V3_ARMS,
    BASE_V3_POLICY,
    CHALLENGER_ARM,
    HORIZON_HOURS,
    POLICY_VERSION,
    RankedST2Observer,
    _is_non_crypto_pegged,
)
from algotrader.application.st2_entry_shadow import summarize_entry_shadow, update_entry_grades
from algotrader.domain.models import AssetClass, Candle, Instrument, Quote, Venue
from algotrader.domain.scan_observations import ScanRecord
from algotrader.domain.st2_entry import BAR, LEGACY_POLICY, MAX_DELAY, first_check
from algotrader.domain.st2_entry import POLICY as ENTRY_POLICY
from algotrader.domain.st2_outcomes import PathKind, grade_st2_path
from algotrader.infrastructure.scan_archive import LocalScanArchive

ST2_SHADOW_SCHEMA_VERSION = "atlas-st2-shadow-v1"
ST2_MOMENTUM_SCHEMA_VERSION = "atlas-st2-momentum-v1"
ST2_SHADOW_SQLITE_TIMEOUT_SECONDS = 0.5
ST2_SHADOW_RETENTION_DAYS = 30
ST2_SHADOW_MAX_ROWS = 2000
ST2_EPISODE_MAX_ROWS = 500
ST2_ROUND_TRIP_COST_RATE = 0.0024
CANONICAL_BOARD_MIN_VOLUME = Decimal("5000000")
CANONICAL_BOARD_MIN_RETURN_PCT = Decimal("10")


def _extract_archive_quotes(
    record: ScanRecord,
    *,
    max_age_seconds: int = 60,
) -> dict[str, Quote]:
    """Extract the latest valid, non-future USD-M quote per symbol from an archived `ScanRecord`."""
    decision = record.completed_at.astimezone(UTC)
    allowed = {
        inst.id.symbol
        for inst in record.cohort
        if inst.trading and inst.id.venue is Venue.BINANCE_USDM and inst.quote_asset == "USDT"
    }
    quotes: dict[str, Quote] = {}
    for call in record.inputs:
        if call.error or call.method != "quotes" or not isinstance(call.result, (list, tuple)):
            continue
        for q in call.result:
            if not isinstance(q, Quote) or q.instrument_id.venue is not Venue.BINANCE_USDM:
                continue
            sym = q.instrument_id.symbol
            if allowed and sym not in allowed:
                continue
            if (
                not q.is_valid_book
                or q.observed_at.tzinfo is None
                or not q.is_fresh_at(
                    decision,
                    max_age_seconds=max_age_seconds,
                    max_future_seconds=0,
                )
            ):
                continue
            prev = quotes.get(sym)
            if prev is None or prev.observed_at <= q.observed_at:
                quotes[sym] = q
    return quotes


def _canonical_5m_board(quotes: dict[str, Quote]) -> tuple[list[str], int]:
    """Compute canonical `$5M / +10%` hourly Top-10 board (excluding BTC, BTCDOM, and pegs)."""
    eligible: list[tuple[Decimal, str]] = []
    for sym, q in quotes.items():
        if sym in {"BTCUSDT", "BTCDOMUSDT"} or _is_non_crypto_pegged(sym):
            continue
        if (
            q.price_change_pct_24h is None
            or not q.price_change_pct_24h.is_finite()
            or q.quote_volume_24h < CANONICAL_BOARD_MIN_VOLUME
        ):
            continue
        eligible.append((q.price_change_pct_24h, sym))
    eligible.sort(key=lambda item: (item[0], item[1]), reverse=True)
    top10 = [sym for ret, sym in eligible[:10] if ret >= CANONICAL_BOARD_MIN_RETURN_PCT]
    return top10, len(eligible)


def _quote_book_snapshot(quote: Quote | None) -> dict[str, Any] | None:
    if quote is None:
        return None
    return {
        "bid": str(quote.bid),
        "ask": str(quote.ask),
        "last": str(quote.last),
        "spread_bps": str(quote.spread_bps.quantize(Decimal("0.01"))),
        "quote_volume_24h": str(quote.quote_volume_24h),
        "price_change_pct_24h": (
            str(quote.price_change_pct_24h) if quote.price_change_pct_24h is not None else None
        ),
        "observed_at": quote.observed_at.astimezone(UTC).isoformat(),
        "book_observed_at": (quote.book_observed_at or quote.observed_at).astimezone(UTC).isoformat(),
    }


def _extract_archived_closed_1h_candles(record: ScanRecord) -> dict[str, list[Candle]]:
    """Extract sorted closed 1h USD-M candles already archived in `ScanRecord` (0 network calls)."""
    decision = record.completed_at.astimezone(UTC)
    by_symbol: dict[str, list[Candle]] = {}
    for call in record.inputs:
        if call.error or call.method != "candles" or not isinstance(call.result, (list, tuple)):
            continue
        if str(call.arguments.get("interval")) != "1h":
            continue
        inst = call.arguments.get("instrument")
        if not isinstance(inst, Instrument) or inst.id.venue is not Venue.BINANCE_USDM:
            continue
        closed = [
            c
            for c in call.result
            if isinstance(c, Candle)
            and c.closed
            and c.opened_at.tzinfo is not None
            and c.closed_at.tzinfo is not None
            and c.closed_at <= decision
            and all(p.is_finite() and p > 0 for p in (c.open, c.high, c.low, c.close))
            and c.low <= min(c.open, c.close) <= max(c.open, c.close) <= c.high
        ]
        if not closed:
            continue
        sym = inst.id.symbol
        prev = by_symbol.get(sym)
        if prev is None or len(closed) > len(prev):
            by_symbol[sym] = sorted(closed, key=lambda bar: bar.opened_at)
    return by_symbol


def _safe_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if num == num and abs(num) != float("inf") else None


def _compute_net_r(entry_price: float, stop_price: float, exit_price: float) -> float | None:
    risk = entry_price - stop_price
    if entry_price <= 0.0 or risk <= 0.0 or exit_price <= 0.0:
        return None
    cost_r = (ST2_ROUND_TRIP_COST_RATE * entry_price) / risk
    return round(((exit_price - entry_price) / risk) - cost_r, 4)


def _compute_ret_pct(entry_price: float, price: float) -> float:
    if entry_price <= 0.0 or price <= 0.0:
        return 0.0
    return round(((price - entry_price) / entry_price) * 100.0, 2)


class RankedST2ShadowService:
    """Thread-safe, restart-durable SQLite service for archive-only ST2 v2 paired observation."""

    def __init__(
        self, db_path: Path | str, *, base_v3_enabled: bool = False, entry_shadow_enabled: bool = False,
    ) -> None:
        self._base_v3_enabled = base_v3_enabled
        self._entry_shadow_enabled = base_v3_enabled and entry_shadow_enabled
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            str(self._db_path),
            timeout=ST2_SHADOW_SQLITE_TIMEOUT_SECONDS,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute(f"PRAGMA busy_timeout = {int(ST2_SHADOW_SQLITE_TIMEOUT_SECONDS * 1000)};")
            yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS atlas_st2_shadow_state (
                    policy_version TEXT PRIMARY KEY,
                    last_decision_at TEXT,
                    used_slot INTEGER,
                    seen_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS atlas_st2_shadow_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    policy_version TEXT NOT NULL,
                    scan_id TEXT NOT NULL UNIQUE,
                    decision_at TEXT NOT NULL,
                    slot INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    selected_count INTEGER NOT NULL DEFAULT 0,
                    eligible_count INTEGER NOT NULL DEFAULT 0,
                    paired_alert INTEGER NOT NULL DEFAULT 0,
                    divergent_slot INTEGER NOT NULL DEFAULT 0,
                    rs6_symbol TEXT,
                    rotation_symbol TEXT,
                    payload_json TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_st2_shadow_obs_decision
                ON atlas_st2_shadow_observations (decision_at DESC)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS atlas_st2_episodes (
                    episode_id TEXT PRIMARY KEY,
                    policy_version TEXT NOT NULL,
                    arm TEXT NOT NULL,
                    scan_id TEXT NOT NULL,
                    slot INTEGER NOT NULL,
                    symbol TEXT NOT NULL,
                    decision_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    entry_price REAL NOT NULL,
                    stop_price REAL NOT NULL,
                    target_price REAL NOT NULL,
                    stop_distance_pct REAL NOT NULL,
                    rs6_pp REAL NOT NULL,
                    delta_rs6_3h_pp REAL,
                    return_6h_pct REAL NOT NULL,
                    turnover_acceleration REAL,
                    pool_size INTEGER NOT NULL DEFAULT 1,
                    core_lane_in_scan TEXT,
                    status TEXT NOT NULL DEFAULT 'ACTIVE',
                    last_price REAL NOT NULL,
                    last_observed_at TEXT NOT NULL,
                    current_return_pct REAL NOT NULL DEFAULT 0.0,
                    peak_mfe_pct REAL NOT NULL DEFAULT 0.0,
                    worst_mae_pct REAL NOT NULL DEFAULT 0.0,
                    resolved_at TEXT,
                    resolved_price REAL,
                    resolved_return_pct REAL,
                    realized_net_r REAL,
                    resolution_reason TEXT,
                    coverage_note TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_st2_episodes_arm_decision
                ON atlas_st2_episodes (arm, decision_at DESC)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS atlas_st2_research_paths (
                    policy_version TEXT NOT NULL,
                    arm TEXT NOT NULL,
                    slot INTEGER NOT NULL,
                    scan_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    decision_at TEXT NOT NULL,
                    entry TEXT NOT NULL,
                    stop TEXT NOT NULL,
                    pending INTEGER NOT NULL DEFAULT 1,
                    evidence_json TEXT NOT NULL,
                    PRIMARY KEY (policy_version, arm, slot)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_st2_research_paths_pending "
                "ON atlas_st2_research_paths (pending, decision_at)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS atlas_st2_receipt_coverage (
                    scan_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS atlas_st2_entry_shadow (
                    scan_id TEXT PRIMARY KEY, slot INTEGER NOT NULL, symbol TEXT NOT NULL,
                    decision_at TEXT NOT NULL, entry TEXT NOT NULL, stop TEXT NOT NULL, target TEXT NOT NULL,
                    next_check_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'waiting',
                    pending INTEGER NOT NULL DEFAULT 1, evidence_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            self._backfill_episodes_from_observations(conn)
            conn.commit()

    def _enroll_episode(
        self,
        conn: sqlite3.Connection,
        *,
        arm: str,
        scan_id: str,
        slot: int,
        decision_at_iso: str,
        alert: dict[str, Any],
        now_iso: str,
    ) -> None:
        sym = str(alert.get("symbol") or "").strip().upper()
        entry = _safe_float(alert.get("ask_at_observation"))
        stop = _safe_float(alert.get("structural_stop"))
        target = _safe_float(alert.get("target_1_5r"))
        if not sym or entry is None or stop is None or target is None or entry <= 0.0 or stop >= entry:
            return
        dec_dt = datetime.fromisoformat(decision_at_iso).astimezone(UTC)
        exp_iso = (dec_dt + timedelta(hours=HORIZON_HOURS)).isoformat()
        episode_id = f"{POLICY_VERSION}:{arm}:{slot}:{sym}"
        stop_dist_pct = _safe_float(alert.get("stop_distance_pct"))
        if stop_dist_pct is None:
            stop_dist_pct = round(((entry - stop) / entry) * 100.0, 2)
        rs6_pp = _safe_float(alert.get("rs6_pp")) or 0.0
        delta_rs6 = _safe_float(alert.get("delta_rs6_3h_pp"))
        ret6 = _safe_float(alert.get("return_6h_pct")) or 0.0
        va = _safe_float(alert.get("turnover_acceleration"))
        pool_size = int(alert.get("pool_size") or 1)
        core_lane = str(alert["core_lane_in_scan"]) if alert.get("core_lane_in_scan") else None
        conn.execute(
            """
            INSERT OR IGNORE INTO atlas_st2_episodes (
                episode_id, policy_version, arm, scan_id, slot, symbol,
                decision_at, expires_at, entry_price, stop_price, target_price,
                stop_distance_pct, rs6_pp, delta_rs6_3h_pp, return_6h_pct,
                turnover_acceleration, pool_size, core_lane_in_scan,
                status, last_price, last_observed_at, current_return_pct,
                peak_mfe_pct, worst_mae_pct, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, 0.0, 0.0, 0.0, ?)
            """,
            (
                episode_id,
                POLICY_VERSION,
                arm,
                scan_id,
                slot,
                sym,
                dec_dt.isoformat(),
                exp_iso,
                entry,
                stop,
                target,
                stop_dist_pct,
                round(rs6_pp, 2),
                round(delta_rs6, 2) if delta_rs6 is not None else None,
                round(ret6, 2),
                round(va, 2) if va is not None else None,
                pool_size,
                core_lane,
                entry,
                dec_dt.isoformat(),
                now_iso,
            ),
        )

    def _backfill_episodes_from_observations(self, conn: sqlite3.Connection) -> None:
        """Seed `atlas_st2_episodes` from existing observations once so deploy preserves recent history."""
        obs_rows = conn.execute(
            """
            SELECT scan_id, decision_at, slot, payload_json, recorded_at
            FROM atlas_st2_shadow_observations
            WHERE rs6_symbol IS NOT NULL OR rotation_symbol IS NOT NULL
            ORDER BY decision_at ASC
            """
        ).fetchall()
        for row in obs_rows:
            payload = json.loads(str(row["payload_json"]))
            alerts = payload.get("alerts") or {}
            if not isinstance(alerts, dict):
                continue
            for arm in ARMS:
                alert = alerts.get(arm)
                if isinstance(alert, dict):
                    self._enroll_episode(
                        conn,
                        arm=arm,
                        scan_id=str(row["scan_id"]),
                        slot=int(row["slot"]),
                        decision_at_iso=str(row["decision_at"]),
                        alert=alert,
                        now_iso=str(row["recorded_at"]),
                    )

    def _update_active_episodes_from_record(
        self,
        conn: sqlite3.Connection,
        archived_1h: dict[str, list[Candle]],
        board_quotes: dict[str, Quote],
        decision_dt: datetime,
        now_utc: datetime,
    ) -> None:
        """Update active ST2 24h brackets strictly from archived candles/quotes (0 network calls)."""
        active_rows = conn.execute(
            """
            SELECT episode_id, symbol, decision_at, expires_at, entry_price, stop_price,
                   target_price, last_price, last_observed_at, peak_mfe_pct, worst_mae_pct
            FROM atlas_st2_episodes
            WHERE status = 'ACTIVE'
            ORDER BY decision_at ASC
            """
        ).fetchall()
        if not active_rows:
            return
        now_iso = now_utc.isoformat()

        for row in active_rows:
            sym = str(row["symbol"])
            dec_dt = datetime.fromisoformat(str(row["decision_at"])).astimezone(UTC)
            exp_dt = datetime.fromisoformat(str(row["expires_at"])).astimezone(UTC)
            entry = float(row["entry_price"])
            stop = float(row["stop_price"])
            target = float(row["target_price"])
            last_px = float(row["last_price"])
            last_obs_dt = datetime.fromisoformat(str(row["last_observed_at"])).astimezone(UTC)
            peak_mfe = float(row["peak_mfe_pct"])
            worst_mae = float(row["worst_mae_pct"])

            status = "ACTIVE"
            resolved_at: str | None = None
            resolved_px: float | None = None
            resolution_reason: str | None = None
            coverage_note: str | None = None
            expiry_bar_close: float | None = None
            expiry_bar_at: datetime | None = None

            bars = archived_1h.get(sym, [])
            eligible_bars = [
                b for b in bars if b.opened_at >= dec_dt and b.opened_at < exp_dt
            ]
            for bar in eligible_bars:
                o = float(bar.open)
                h = float(bar.high)
                lo = float(bar.low)
                cl = float(bar.close)
                peak_mfe = max(peak_mfe, _compute_ret_pct(entry, h))
                worst_mae = min(worst_mae, _compute_ret_pct(entry, lo))
                last_px = cl
                if bar.closed_at > last_obs_dt:
                    last_obs_dt = bar.closed_at
                if bar.closed_at <= exp_dt + timedelta(seconds=60):
                    expiry_bar_close = cl
                    expiry_bar_at = bar.closed_at

                if o <= stop:
                    status = "STOP_BREACHED"
                    resolved_px = o
                    resolved_at = bar.opened_at.isoformat()
                    resolution_reason = "stop_gap_1h_open"
                    break
                if lo <= stop:
                    status = "STOP_BREACHED"
                    resolved_px = stop
                    resolved_at = bar.closed_at.isoformat()
                    resolution_reason = "stop_breached_1h_bar"
                    break
                if h >= target:
                    status = "TARGET_REACHED"
                    resolved_px = target
                    resolved_at = bar.closed_at.isoformat()
                    resolution_reason = "target_1_5r_reached_1h_bar"
                    break

            quote = board_quotes.get(sym)
            if (
                status == "ACTIVE"
                and quote is not None
                and quote.is_valid_book
                and quote.observed_at.tzinfo is not None
            ):
                q_obs = quote.observed_at.astimezone(UTC)
                q_px = float(quote.last)
                if q_px > 0.0 and dec_dt < q_obs <= exp_dt:
                    peak_mfe = max(peak_mfe, _compute_ret_pct(entry, q_px))
                    worst_mae = min(worst_mae, _compute_ret_pct(entry, q_px))
                    if q_obs >= last_obs_dt:
                        last_px = q_px
                        last_obs_dt = q_obs
                    if q_px <= stop:
                        status = "STOP_BREACHED"
                        resolved_px = q_px
                        resolved_at = q_obs.isoformat()
                        resolution_reason = "stop_breached_live_quote"
                    elif q_px >= target:
                        status = "TARGET_REACHED"
                        resolved_px = q_px
                        resolved_at = q_obs.isoformat()
                        resolution_reason = "target_1_5r_reached_live_quote"

            if status == "ACTIVE" and decision_dt >= exp_dt:
                status = "EXPIRED_24H"
                resolved_at = exp_dt.isoformat()
                if expiry_bar_close is not None and expiry_bar_at is not None:
                    resolved_px = expiry_bar_close
                    resolution_reason = "horizon_24h_closed_1h"
                elif last_obs_dt > dec_dt:
                    resolved_px = last_px
                    resolution_reason = "horizon_24h_last_observed"
                    coverage_note = "no_1h_bar_at_expiry_used_last_observed"
                else:
                    resolved_px = None
                    resolution_reason = "horizon_24h_unobserved"
                    coverage_note = "unobserved_pre_lifecycle_or_outside_selection"

            cur_ret = _compute_ret_pct(entry, resolved_px if resolved_px is not None else last_px)
            res_ret = _compute_ret_pct(entry, resolved_px) if resolved_px is not None else None
            net_r = (
                _compute_net_r(entry, stop, resolved_px)
                if resolved_px is not None and status != "ACTIVE"
                else None
            )
            conn.execute(
                """
                UPDATE atlas_st2_episodes
                SET status = ?,
                    last_price = ?,
                    last_observed_at = ?,
                    current_return_pct = ?,
                    peak_mfe_pct = ?,
                    worst_mae_pct = ?,
                    resolved_at = ?,
                    resolved_price = ?,
                    resolved_return_pct = ?,
                    realized_net_r = ?,
                    resolution_reason = ?,
                    coverage_note = ?,
                    updated_at = ?
                WHERE episode_id = ?
                """,
                (
                    status,
                    last_px,
                    last_obs_dt.isoformat(),
                    cur_ret,
                    round(peak_mfe, 2),
                    round(worst_mae, 2),
                    resolved_at,
                    resolved_px,
                    res_ret,
                    net_r,
                    resolution_reason,
                    coverage_note,
                    now_iso,
                    str(row["episode_id"]),
                ),
            )

    def _restore_observer(self, conn: sqlite3.Connection) -> RankedST2Observer:
        observer = RankedST2Observer(base_v3_enabled=self._base_v3_enabled)
        row = conn.execute(
            """
            SELECT last_decision_at, used_slot, seen_json
            FROM atlas_st2_shadow_state
            WHERE policy_version = ?
            """,
            (POLICY_VERSION,),
        ).fetchone()
        if row is None:
            return observer
        if row["last_decision_at"]:
            observer._last_decision = datetime.fromisoformat(str(row["last_decision_at"])).astimezone(UTC)
        if row["used_slot"] is not None:
            observer._used_slot = int(row["used_slot"])
        raw_seen = json.loads(str(row["seen_json"])) if row["seen_json"] else {}
        observer._seen = {
            arm: {
                sym: datetime.fromisoformat(str(ts)).astimezone(UTC)
                for sym, ts in (raw_seen.get(arm) or {}).items()
            }
            for arm in ARMS
        }
        observer._seen_bw055 = {
            sym: datetime.fromisoformat(str(ts)).astimezone(UTC)
            for sym, ts in (raw_seen.get(CHALLENGER_ARM) or {}).items()
        }
        raw_bw_slot = raw_seen.get("_bw055_used_slot")
        observer._used_slot_bw055 = int(raw_bw_slot) if raw_bw_slot is not None else None
        observer._used_slot_v3 = raw_seen.get("_base_v3_used_slot")
        observer._seen_v3 = {
            arm: {sym: datetime.fromisoformat(at) for sym, at in (raw_seen.get(arm) or {}).items()}
            for arm in BASE_V3_ARMS
        }
        return observer

    def observe_record(
        self,
        record: ScanRecord,
        *,
        recorded_at: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Observe one completed `ScanRecord`, persisting updated state and receipt atomically."""
        now_utc = (recorded_at or datetime.now(UTC)).astimezone(UTC)
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT 1 FROM atlas_st2_shadow_observations WHERE scan_id = ?",
                (record.scan_id,),
            ).fetchone()
            if existing is not None:
                return None

            observer = self._restore_observer(conn)
            if (
                observer._last_decision is not None
                and record.completed_at.astimezone(UTC) <= observer._last_decision
            ):
                return None

            report = observer.observe(record)
            alerts_raw = report.get("alerts")
            alerts: dict[str, Any] = alerts_raw if isinstance(alerts_raw, dict) else {}
            challenger_raw = report.get("challenger_alerts")
            challenger_alerts: dict[str, Any] = challenger_raw if isinstance(challenger_raw, dict) else {}
            rs6_alert = alerts.get("rs6") if isinstance(alerts.get("rs6"), dict) else None
            rot_alert = alerts.get("rotation") if isinstance(alerts.get("rotation"), dict) else None
            bw055_alert = (
                challenger_alerts.get(CHALLENGER_ARM)
                if isinstance(challenger_alerts.get(CHALLENGER_ARM), dict)
                else None
            )
            rs6_sym = str(rs6_alert["symbol"]) if rs6_alert and rs6_alert.get("symbol") else None
            rot_sym = str(rot_alert["symbol"]) if rot_alert and rot_alert.get("symbol") else None
            bw055_sym = str(bw055_alert["symbol"]) if bw055_alert and bw055_alert.get("symbol") else None
            paired = int(rs6_sym is not None and rot_sym is not None)
            divergent = int(bool(paired and rs6_sym != rot_sym))
            bw055_divergent = bool(bw055_sym is not None and bw055_sym != rs6_sym)

            # Enrich receipt strictly from already-archived quotes (0 extra network calls).
            # Alert quote books enforce the exact 60s observer freshness rule; the hourly $5M/+10%
            # market board allows Stage-0 bulk quotes captured within this scan's [started_at-60s, completed_at]
            # window (still strictly max_future_seconds=0) so scans taking >60s keep full-universe board coverage.
            archive_quotes_60s = _extract_archive_quotes(record, max_age_seconds=60)
            scan_span_s = max(
                0,
                int((record.completed_at.astimezone(UTC) - record.started_at.astimezone(UTC)).total_seconds()),
            )
            board_quotes = _extract_archive_quotes(
                record,
                max_age_seconds=min(540, scan_span_s + 60),
            )
            board_5m_top10, board_5m_eligible = _canonical_5m_board(board_quotes)
            quote_book_by_arm: dict[str, Any] = {}
            if rs6_sym:
                quote_book_by_arm["rs6"] = _quote_book_snapshot(archive_quotes_60s.get(rs6_sym))
            if rot_sym:
                quote_book_by_arm["rotation"] = _quote_book_snapshot(archive_quotes_60s.get(rot_sym))
            if bw055_sym:
                quote_book_by_arm[CHALLENGER_ARM] = _quote_book_snapshot(archive_quotes_60s.get(bw055_sym))

            base_v3 = report.get("base_v3")
            v3_alerts = base_v3.get("alerts", {}) if isinstance(base_v3, dict) else {}
            for arm, pick in v3_alerts.items():
                quote_book_by_arm[arm] = _quote_book_snapshot(archive_quotes_60s.get(pick["symbol"]))
            coverage = _decision_coverage(record, report, board_quotes)
            archived_1h = _extract_archived_closed_1h_candles(record)
            # Detailed symbol evidence stays in the per-scan receipt.
            payload: dict[str, Any] = {
                "schema_version": ST2_SHADOW_SCHEMA_VERSION,
                "policy": POLICY_VERSION,
                "scan_id": record.scan_id,
                "decision_at": str(report["decision_at"]),
                "slot": int(report["slot"]),  # type: ignore[call-overload]
                "status": str(report.get("status") or "unknown"),
                "publication_enabled": False,
                "network_requests": 0,
                "performance_claims_permitted": False,
                "btc_cascade_active": bool(report.get("btc_cascade_active", False)),
                "btc_ret_1h_pct": report.get("btc_ret_1h_pct"),
                "btc_ret_6h_pct": report.get("btc_ret_6h_pct"),
                "market_breadth": coverage["market_breadth"],
                "market_plus30": coverage["market_plus30"],
                "base_v3": (
                    {key: value for key, value in base_v3.items() if key != "symbol_overrides"}
                    if isinstance(base_v3, dict) else None
                ),
                "selected_count": int(report.get("selected_count") or 0),  # type: ignore[call-overload]
                "eligible_count": int(report.get("eligible_count") or 0),  # type: ignore[call-overload]
                "bw055_eligible_count": int(report.get("bw055_eligible_count") or 0),  # type: ignore[call-overload]
                "eligibility_counts": report.get("eligibility_counts") or {},
                "observed_top10_500k": report.get("observed_top10") or [],
                "board_5m_top10": board_5m_top10,
                "board_5m_eligible_count": board_5m_eligible,
                "alerts": alerts,
                "challenger_alerts": challenger_alerts,
                "quote_book_by_arm": quote_book_by_arm,
                "paired_alert": bool(paired),
                "divergent_slot": bool(divergent),
                "bw055_divergent_slot": bw055_divergent,
            }

            seen_serialized: dict[str, Any] = {
                arm: {sym: ts.astimezone(UTC).isoformat() for sym, ts in values.items()}
                for arm, values in observer._seen.items()
            }
            seen_serialized[CHALLENGER_ARM] = {
                sym: ts.astimezone(UTC).isoformat() for sym, ts in observer._seen_bw055.items()
            }
            if observer._used_slot_bw055 is not None:
                seen_serialized["_bw055_used_slot"] = observer._used_slot_bw055
            seen_serialized.update({
                arm: {sym: at.isoformat() for sym, at in seen.items()}
                for arm, seen in observer._seen_v3.items()
            })
            if observer._used_slot_v3 is not None:
                seen_serialized["_base_v3_used_slot"] = observer._used_slot_v3
            conn.execute(
                """
                INSERT INTO atlas_st2_shadow_state (
                    policy_version, last_decision_at, used_slot, seen_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(policy_version) DO UPDATE SET
                    last_decision_at = excluded.last_decision_at,
                    used_slot = excluded.used_slot,
                    seen_json = excluded.seen_json,
                    updated_at = excluded.updated_at
                """,
                (
                    POLICY_VERSION,
                    observer._last_decision.astimezone(UTC).isoformat()
                    if observer._last_decision is not None
                    else None,
                    observer._used_slot,
                    json.dumps(seen_serialized, sort_keys=True),
                    now_utc.isoformat(),
                ),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO atlas_st2_shadow_observations (
                    policy_version, scan_id, decision_at, slot, status,
                    selected_count, eligible_count, paired_alert, divergent_slot,
                    rs6_symbol, rotation_symbol, payload_json, recorded_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    POLICY_VERSION,
                    record.scan_id,
                    payload["decision_at"],
                    payload["slot"],
                    payload["status"],
                    payload["selected_count"],
                    payload["eligible_count"],
                    paired,
                    divergent,
                    rs6_sym,
                    rot_sym,
                    json.dumps(payload, sort_keys=True),
                    now_utc.isoformat(),
                ),
            )
            conn.execute(
                "INSERT INTO atlas_st2_receipt_coverage (scan_id, payload_json) VALUES (?, ?)",
                (record.scan_id, json.dumps({
                    "symbol_coverage": coverage["symbols"],
                    "base_v3_symbol_overrides": base_v3.get("symbol_overrides", {})
                    if isinstance(base_v3, dict) else {},
                }, separators=(",", ":"), sort_keys=True)),
            )
            for arm_name, arm_alert in (
                ("rs6", rs6_alert),
                ("rotation", rot_alert),
                (CHALLENGER_ARM, bw055_alert),
            ):
                if isinstance(arm_alert, dict):
                    self._enroll_episode(
                        conn,
                        arm=arm_name,
                        scan_id=record.scan_id,
                        slot=int(payload["slot"]),
                        decision_at_iso=str(payload["decision_at"]),
                        alert=arm_alert,
                        now_iso=now_utc.isoformat(),
                    )
            self._update_active_episodes_from_record(
                conn,
                archived_1h,
                board_quotes,
                record.completed_at.astimezone(UTC),
                now_utc,
            )
            if record.status == "complete":
                for arm, pick in {**alerts, **challenger_alerts, **v3_alerts}.items():
                    if arm in (*ALL_ARMS, *BASE_V3_ARMS) and isinstance(pick, dict):
                        enrolled = _enroll_research_path(conn, payload, arm, pick)
                        if enrolled and self._entry_shadow_enabled and arm == BASE_V3_ARMS[0]:
                            decision = datetime.fromisoformat(payload["decision_at"])
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO atlas_st2_entry_shadow
                                    (scan_id, slot, symbol, decision_at, entry, stop, target, next_check_at, evidence_json)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (record.scan_id, payload["slot"], pick["symbol"], decision.isoformat(),
                                 pick["ask_at_observation"], pick["structural_stop"], pick["target_1_5r"],
                                 first_check(decision).isoformat(), json.dumps({"policy": ENTRY_POLICY})),
                            )
                _update_research_paths(conn, archived_1h, payload["market_plus30"], record.completed_at)
                update_entry_grades(conn, archived_1h, record.completed_at)
            cutoff = (now_utc - timedelta(days=ST2_SHADOW_RETENTION_DAYS)).isoformat()
            conn.execute("DELETE FROM atlas_st2_research_paths WHERE decision_at < ?", (cutoff,))
            conn.execute("DELETE FROM atlas_st2_entry_shadow WHERE decision_at < ?", (cutoff,))
            conn.execute(
                "DELETE FROM atlas_st2_shadow_observations WHERE recorded_at < ?",
                (cutoff,),
            )
            conn.execute(
                "DELETE FROM atlas_st2_episodes WHERE decision_at < ?",
                (cutoff,),
            )
            conn.execute(
                """
                DELETE FROM atlas_st2_shadow_observations
                WHERE id NOT IN (
                    SELECT id FROM atlas_st2_shadow_observations
                    ORDER BY decision_at DESC
                    LIMIT ?
                )
                """,
                (ST2_SHADOW_MAX_ROWS,),
            )
            conn.execute(
                """
                DELETE FROM atlas_st2_episodes
                WHERE episode_id NOT IN (
                    SELECT episode_id FROM atlas_st2_episodes
                    ORDER BY decision_at DESC
                    LIMIT ?
                )
                """,
                (ST2_EPISODE_MAX_ROWS,),
            )
            conn.execute(
                "DELETE FROM atlas_st2_receipt_coverage "
                "WHERE scan_id NOT IN (SELECT scan_id FROM atlas_st2_shadow_observations)"
            )
            conn.commit()
            return payload

    def observe_archived_scan(
        self,
        archive_dir: Path | str,
        scan_id: str,
        *,
        recorded_at: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Read one completed checksummed scan from `LocalScanArchive` and record ST2 shadow state."""
        archive = LocalScanArchive(Path(archive_dir))
        record = archive.read_scan(scan_id)
        return self.observe_record(record, recorded_at=recorded_at)

    def claim_entry_check(self, now: datetime) -> dict[str, Any] | None:
        if not self._entry_shadow_enabled:
            return None
        ready = (now - timedelta(seconds=25)).isoformat()
        expired = (now - MAX_DELAY).isoformat()
        with self._lock, self._connect() as conn:
            due = conn.execute(
                """
                SELECT 1 FROM atlas_st2_entry_shadow
                WHERE (status = 'waiting' AND next_check_at <= ?)
                   OR (status = 'checking' AND next_check_at < ?)
                LIMIT 1
                """,
                (ready, expired),
            ).fetchone()
            if due is None:
                return None
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE atlas_st2_entry_shadow SET status = 'unknown_missed_check', pending = 0
                WHERE status IN ('checking', 'waiting') AND next_check_at < ?
                """,
                (expired,),
            )
            row = conn.execute(
                """
                SELECT * FROM atlas_st2_entry_shadow WHERE status = 'waiting' AND next_check_at <= ?
                ORDER BY next_check_at LIMIT 1
                """,
                (ready,),
            ).fetchone()
            if row is not None:
                conn.execute("UPDATE atlas_st2_entry_shadow SET status = 'checking' WHERE scan_id = ?",
                             (row["scan_id"],))
            conn.commit()
        return dict(row) if row is not None else None

    def save_entry_check(self, candidate: dict[str, Any], result: dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            due = datetime.fromisoformat(candidate["next_check_at"])
            status = result["status"]
            previous = json.loads(candidate["evidence_json"])
            checks = previous.get("checks", [])
            evidence = {**result, "policy": previous.get("policy", LEGACY_POLICY), "checks": [*checks, {
                k: v for k, v in result.items() if k not in {"grades", "entered_at"}
            }]}
            conn.execute(
                """
                UPDATE atlas_st2_entry_shadow SET status = ?, next_check_at = ?, pending = ?, evidence_json = ?
                WHERE scan_id = ? AND next_check_at = ? AND status = 'checking'
                """,
                (status, (due + BAR if status == "waiting" else due).isoformat(),
                 int(status in {"waiting", "filled"}), json.dumps(evidence, separators=(",", ":")),
                 candidate["scan_id"], candidate["next_check_at"]),
            )
            conn.commit()

    def read_receipt(self, scan_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT obs.payload_json, coverage.payload_json AS coverage_json
                FROM atlas_st2_shadow_observations AS obs
                LEFT JOIN atlas_st2_receipt_coverage AS coverage ON coverage.scan_id = obs.scan_id
                WHERE obs.scan_id = ?
                """,
                (scan_id,),
            ).fetchone()
        if row is None:
            return None
        payload: dict[str, Any] = json.loads(row["payload_json"])
        payload["receipt_coverage"] = json.loads(row["coverage_json"]) if row["coverage_json"] else None
        return payload

    def build_summary(
        self,
        *,
        days: int = 14,
        limit: int = 50,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Return read-only summary, paired slot counts, and recent alerts/observations."""
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        cutoff = (ref_now - timedelta(days=max(1, min(30, days)))).isoformat()
        with self._lock, self._connect() as conn:
            state_row = conn.execute(
                """
                SELECT last_decision_at, used_slot, seen_json, updated_at
                FROM atlas_st2_shadow_state
                WHERE policy_version = ?
                """,
                (POLICY_VERSION,),
            ).fetchone()
            rows = conn.execute(
                """
                SELECT scan_id, decision_at, slot, status, selected_count, eligible_count,
                       paired_alert, divergent_slot, rs6_symbol, rotation_symbol,
                       payload_json, recorded_at
                FROM atlas_st2_shadow_observations
                WHERE decision_at >= ?
                ORDER BY decision_at DESC
                """,
                (cutoff,),
            ).fetchall()
            ep_rows = conn.execute(
                """
                SELECT arm, status, realized_net_r
                FROM atlas_st2_episodes
                WHERE decision_at >= ?
                """,
                (cutoff,),
            ).fetchall()

            research_rows = conn.execute(
                "SELECT * FROM atlas_st2_research_paths WHERE decision_at >= ? ORDER BY decision_at DESC, arm",
                (cutoff,),
            ).fetchall()
            entry_rows = conn.execute(
                """
                SELECT *, COALESCE(json_extract(evidence_json, '$.policy'), ?) AS entry_policy
                FROM atlas_st2_entry_shadow WHERE decision_at >= ? ORDER BY decision_at DESC
                """,
                (LEGACY_POLICY, cutoff),
            ).fetchall()

        status_counts: Counter[str] = Counter()
        board_hours: set[int] = set()
        paired_slots = 0
        divergent_slots = 0
        bw055_divergent_slots = 0
        rs6_alerts = 0
        rotation_alerts = 0
        bw055_alerts = 0
        recent_alerts: list[dict[str, Any]] = []
        recent_observations: list[dict[str, Any]] = []
        base_v3_pairs = base_v3_divergent = 0

        for row in rows:
            status = str(row["status"])
            status_counts[status] += 1
            payload = json.loads(str(row["payload_json"]))
            dec_iso = str(row["decision_at"])
            v3 = payload.get("base_v3") or {}
            if v3.get("status") == "paired":
                base_v3_pairs += 1
                picks = v3["alerts"]
                base_v3_divergent += picks[BASE_V3_ARMS[0]]["symbol"] != picks[BASE_V3_ARMS[1]]["symbol"]
            if int(payload.get("board_5m_eligible_count") or 0) >= 100 and status.startswith("observed"):
                dec_dt = datetime.fromisoformat(dec_iso).astimezone(UTC)
                board_hours.add(int(dec_dt.timestamp()) // 3600)
            if int(row["paired_alert"]):
                paired_slots += 1
            if int(row["divergent_slot"]):
                divergent_slots += 1
            if bool(payload.get("bw055_divergent_slot", False)):
                bw055_divergent_slots += 1
            if row["rs6_symbol"]:
                rs6_alerts += 1
            if row["rotation_symbol"]:
                rotation_alerts += 1
            bw055_alert = (payload.get("challenger_alerts") or {}).get(CHALLENGER_ARM)
            bw055_sym = str(bw055_alert["symbol"]) if isinstance(bw055_alert, dict) and bw055_alert.get("symbol") else None
            if bw055_sym:
                bw055_alerts += 1
            if (row["rs6_symbol"] or row["rotation_symbol"] or bw055_sym) and len(recent_alerts) < limit:
                recent_alerts.append(
                    {
                        "scan_id": str(row["scan_id"]),
                        "decision_at": dec_iso,
                        "slot": int(row["slot"]),
                        "paired": bool(row["paired_alert"]),
                        "divergent": bool(row["divergent_slot"]),
                        "bw055_divergent": bool(payload.get("bw055_divergent_slot", False)),
                        "rs6": (payload.get("alerts") or {}).get("rs6"),
                        "rotation": (payload.get("alerts") or {}).get("rotation"),
                        CHALLENGER_ARM: bw055_alert,
                        "quote_book_by_arm": payload.get("quote_book_by_arm") or {},
                        "board_5m_top10": payload.get("board_5m_top10") or [],
                    }
                )
            if len(recent_observations) < limit:
                recent_observations.append(
                    {
                        "scan_id": str(row["scan_id"]),
                        "decision_at": dec_iso,
                        "slot": int(row["slot"]),
                        "status": status,
                        "selected_count": int(row["selected_count"]),
                        "eligible_count": int(row["eligible_count"]),
                        "bw055_eligible_count": int(payload.get("bw055_eligible_count") or 0),
                        "btc_cascade_active": bool(payload.get("btc_cascade_active", False)),
                        "btc_ret_6h_pct": payload.get("btc_ret_6h_pct"),
                        "market_breadth": payload.get("market_breadth"),
                        "market_plus30": payload.get("market_plus30"),
                        "base_v3_status": v3.get("status"),
                        "base_v3_eligible_count": v3.get("eligible_count"),
                        "rs6_symbol": row["rs6_symbol"],
                        "rotation_symbol": row["rotation_symbol"],
                        "rs6_bw055_symbol": bw055_sym,
                        "divergent": bool(row["divergent_slot"]),
                        "bw055_divergent": bool(payload.get("bw055_divergent_slot", False)),
                        "board_5m_top10": payload.get("board_5m_top10") or [],
                        "board_5m_eligible_count": int(payload.get("board_5m_eligible_count") or 0),
                    }
                )

        seen_active: dict[str, int] = {}
        if state_row is not None and state_row["seen_json"]:
            raw_seen = json.loads(str(state_row["seen_json"]))
            for arm in ALL_ARMS:
                seen_active[arm] = sum(
                    1
                    for ts in (raw_seen.get(arm) or {}).values()
                    if ref_now - datetime.fromisoformat(str(ts)).astimezone(UTC) < timedelta(hours=48)
                )

        arm_performance: dict[str, dict[str, Any]] = {}
        for arm in ALL_ARMS:
            sub = [r for r in ep_rows if str(r["arm"]) == arm]
            meas_r = [float(r["realized_net_r"]) for r in sub if r["realized_net_r"] is not None]
            rs_desc = sorted(meas_r, reverse=True)
            t1_n = sum(1 for r in sub if str(r["status"]) == "TARGET_REACHED")
            sl_n = sum(1 for r in sub if str(r["status"]) == "STOP_BREACHED")
            exp_n = sum(1 for r in sub if str(r["status"]) == "EXPIRED_24H")
            act_n = sum(1 for r in sub if str(r["status"]) == "ACTIVE")
            pos_n = sum(1 for x in meas_r if x > 0.0)
            arm_performance[arm] = {
                "total": len(sub),
                "active": act_n,
                "measured": len(meas_r),
                "positive": pos_n,
                "positive_rate_pct": round((pos_n / len(meas_r)) * 100.0, 1) if meas_r else None,
                "target_reached": t1_n,
                "stop_breached": sl_n,
                "expired_24h": exp_n,
                "net_r": round(sum(meas_r), 3),
                "ex_top1_net_r": round(sum(rs_desc[1:]), 3) if len(rs_desc) > 1 else None,
            }

        entry_summary = summarize_entry_shadow(entry_rows, research_rows, limit, self._entry_shadow_enabled)
        if any(row["entry_policy"] == LEGACY_POLICY for row in entry_rows):
            entry_summary["legacy"] = summarize_entry_shadow(
                entry_rows, research_rows, limit, False, policy=LEGACY_POLICY,
            )

        return {
            "schema_version": ST2_SHADOW_SCHEMA_VERSION,
            "policy": POLICY_VERSION,
            "generated_at": ref_now.isoformat(),
            "lookback_days": days,
            "publication_enabled": False,
            "zero_live_admission_impact": True,
            "network_requests": 0,
            "performance_claims_permitted": False,
            "total_scans_observed": len(rows),
            "status_counts": dict(status_counts),
            "observed_board_hours_5m": len(board_hours),
            "paired_slots": paired_slots,
            "divergent_slots": divergent_slots,
            "bw055_divergent_slots": bw055_divergent_slots,
            "alerts_by_arm": {
                "rs6": rs6_alerts,
                "rotation": rotation_alerts,
                CHALLENGER_ARM: bw055_alerts,
            },
            "arm_performance": arm_performance,
            "base_v3": {
                "policy": BASE_V3_POLICY,
                "enabled": self._base_v3_enabled,
                "paired_slots": base_v3_pairs,
                "divergent_slots": base_v3_divergent,
            },
            "research_paths": _summarize_research_paths(research_rows, limit),
            "entry_shadow": entry_summary,
            "state": {
                "last_decision_at": str(state_row["last_decision_at"]) if state_row and state_row["last_decision_at"] else None,
                "used_slot": int(state_row["used_slot"]) if state_row and state_row["used_slot"] is not None else None,
                "active_cooldown_counts": seen_active,
                "updated_at": str(state_row["updated_at"]) if state_row and state_row["updated_at"] else None,
            },
            "recent_alerts": recent_alerts,
            "recent_observations": recent_observations,
        }

    def build_momentum_feed(
        self,
        *,
        days: int = 14,
        limit: int = 50,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Return public-safe read-only ST2 Momentum (Beta) lane feed (RS6 arm, 24h lifecycle)."""
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        cutoff = (ref_now - timedelta(days=max(1, min(30, days)))).isoformat()
        with self._lock, self._connect() as conn:
            latest_obs = conn.execute(
                """
                SELECT scan_id, decision_at, slot, status, selected_count, eligible_count, payload_json
                FROM atlas_st2_shadow_observations
                ORDER BY decision_at DESC
                LIMIT 1
                """
            ).fetchone()
            veto_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM atlas_st2_shadow_observations
                WHERE decision_at >= ? AND status = 'observed_btc_cascade_withheld'
                """,
                (cutoff,),
            ).fetchone()
            ep_rows = conn.execute(
                """
                SELECT episode_id, scan_id, slot, symbol, decision_at, expires_at,
                       entry_price, stop_price, target_price, stop_distance_pct,
                       rs6_pp, delta_rs6_3h_pp, return_6h_pct, turnover_acceleration,
                       pool_size, core_lane_in_scan, status, last_price, last_observed_at,
                       current_return_pct, peak_mfe_pct, worst_mae_pct,
                       resolved_at, resolved_price, resolved_return_pct, realized_net_r,
                       resolution_reason, coverage_note
                FROM atlas_st2_episodes
                WHERE arm = 'rs6' AND decision_at >= ?
                ORDER BY decision_at DESC
                """,
                (cutoff,),
            ).fetchall()

        active: list[dict[str, Any]] = []
        resolved: list[dict[str, Any]] = []
        t1_hits = 0
        stop_hits = 0
        expired_hits = 0
        measured_count = 0
        positive_count = 0
        cum_net_r = 0.0

        for row in ep_rows:
            dec_dt = datetime.fromisoformat(str(row["decision_at"])).astimezone(UTC)
            exp_dt = datetime.fromisoformat(str(row["expires_at"])).astimezone(UTC)
            rem_sec = max(0, int((exp_dt - ref_now).total_seconds()))
            raw_status = str(row["status"])
            display_status = (
                "EXPIRED_PENDING_SCAN"
                if raw_status == "ACTIVE" and ref_now >= exp_dt
                else raw_status
            )
            item = {
                "episode_id": str(row["episode_id"]),
                "scan_id": str(row["scan_id"]),
                "slot": int(row["slot"]),
                "symbol": str(row["symbol"]),
                "direction": "long",
                "decision_at": dec_dt.isoformat(),
                "expires_at": exp_dt.isoformat(),
                "remaining_seconds": rem_sec,
                "entry_price": float(row["entry_price"]),
                "stop_price": float(row["stop_price"]),
                "target_price": float(row["target_price"]),
                "stop_distance_pct": float(row["stop_distance_pct"]),
                "target_r_multiple": 1.5,
                "rs6_pp": float(row["rs6_pp"]),
                "delta_rs6_3h_pp": (
                    float(row["delta_rs6_3h_pp"]) if row["delta_rs6_3h_pp"] is not None else None
                ),
                "return_6h_pct": float(row["return_6h_pct"]),
                "turnover_acceleration": (
                    float(row["turnover_acceleration"])
                    if row["turnover_acceleration"] is not None
                    else None
                ),
                "pool_size": int(row["pool_size"]),
                "core_lane_in_scan": row["core_lane_in_scan"],
                "status": display_status,
                "last_price": float(row["last_price"]),
                "last_observed_at": str(row["last_observed_at"]),
                "current_return_pct": float(row["current_return_pct"]),
                "peak_mfe_pct": float(row["peak_mfe_pct"]),
                "worst_mae_pct": float(row["worst_mae_pct"]),
                "resolved_at": row["resolved_at"],
                "resolved_price": (
                    float(row["resolved_price"]) if row["resolved_price"] is not None else None
                ),
                "resolved_return_pct": (
                    float(row["resolved_return_pct"])
                    if row["resolved_return_pct"] is not None
                    else None
                ),
                "realized_net_r": (
                    float(row["realized_net_r"]) if row["realized_net_r"] is not None else None
                ),
                "resolution_reason": row["resolution_reason"],
                "coverage_note": row["coverage_note"],
            }
            if raw_status == "ACTIVE" and ref_now < exp_dt:
                active.append(item)
            else:
                if raw_status == "TARGET_REACHED":
                    t1_hits += 1
                elif raw_status == "STOP_BREACHED":
                    stop_hits += 1
                elif raw_status == "EXPIRED_24H":
                    expired_hits += 1
                if item["realized_net_r"] is not None:
                    measured_count += 1
                    net_r_val = float(item["realized_net_r"])
                    cum_net_r += net_r_val
                    if net_r_val > 0.0:
                        positive_count += 1
                if len(resolved) < limit:
                    resolved.append(item)

        latest_scan: dict[str, Any] | None = None
        if latest_obs is not None:
            latest_payload = json.loads(str(latest_obs["payload_json"]))
            cur_slot = int(latest_obs["slot"])
            next_slot_dt = datetime.fromtimestamp((cur_slot + 1) * 8 * 3600, tz=UTC)
            latest_scan = {
                "scan_id": str(latest_obs["scan_id"]),
                "decision_at": str(latest_obs["decision_at"]),
                "slot": cur_slot,
                "status": str(latest_obs["status"]),
                "btc_cascade_active": bool(latest_payload.get("btc_cascade_active", False)),
                "btc_ret_1h_pct": latest_payload.get("btc_ret_1h_pct"),
                "selected_count": int(latest_obs["selected_count"]),
                "eligible_count": int(latest_obs["eligible_count"]),
                "next_slot_at": next_slot_dt.isoformat(),
            }

        decisive_total = t1_hits + stop_hits
        return {
            "schema_version": ST2_MOMENTUM_SCHEMA_VERSION,
            "policy": POLICY_VERSION,
            "generated_at": ref_now.isoformat(),
            "lookback_days": days,
            "beta": True,
            "separate_from_core_radar": True,
            "network_requests": 0,
            "max_picks_per_8h": 1,
            "horizon_hours": HORIZON_HOURS,
            "cost_bps_modeled": 24,
            "semantics": (
                "ST2 Relative-Strength Momentum (Beta) — separate from Core 5/5 Radar. "
                "Selects at most 1 #1 RS6 leader per 8h slot with 2.5x 1H ATR (4%-8%) stop, "
                "1.5R target, 24h horizon, and automatic 1h BTC cascade veto."
            ),
            "latest_scan": latest_scan,
            "summary": {
                "active_count": len(active),
                "resolved_count": t1_hits + stop_hits + expired_hits,
                "measured_count": measured_count,
                "target_reached": t1_hits,
                "stop_breached": stop_hits,
                "expired_24h": expired_hits,
                "positive_count": positive_count,
                "positive_rate_pct": (
                    round((positive_count / measured_count) * 100.0, 1)
                    if measured_count > 0
                    else None
                ),
                "decisive_win_rate_pct": (
                    round((t1_hits / decisive_total) * 100.0, 1) if decisive_total > 0 else None
                ),
                "cumulative_net_r": round(cum_net_r, 2),
                "avg_net_r": round(cum_net_r / measured_count, 2) if measured_count > 0 else None,
                "btc_cascade_vetoes": int(veto_row["cnt"]) if veto_row is not None else 0,
            },
            "active": active,
            "resolved": resolved,
        }


def _decision_coverage(
    record: ScanRecord, report: dict[str, object], quotes: dict[str, Quote],
) -> dict[str, Any]:
    """Record both rejected and unselected names, including quiet candidates."""
    symbols: dict[str, dict[str, str]] = {}
    for inst in record.cohort:
        if inst.id.venue is Venue.BINANCE_USDM and inst.quote_asset == "USDT":
            symbols[inst.id.symbol] = {}
    for note in record.decisions:
        stage, symbol, reason = note.get("stage"), note.get("symbol"), note.get("reason")
        if symbol and reason and stage in {"universe", "liquidity", "selection", "stage2", "st2_probe_allocation"}:
            symbols.setdefault(str(symbol), {})[str(stage)] = str(reason)
    decisions = report.get("symbol_decisions")
    if isinstance(decisions, dict):
        for symbol, reason in decisions.items():
            symbols.setdefault(symbol, {})["v2"] = reason
    excluded = {inst.id.symbol for inst in record.cohort if not inst.trading or inst.asset_class is not AssetClass.CRYPTO}
    movers = {
        symbol: quote for symbol, quote in quotes.items()
        if symbol not in excluded and not _is_non_crypto_pegged(symbol)
        and quote.price_change_pct_24h is not None and quote.price_change_pct_24h.is_finite()
    }
    return {
        "symbols": symbols,
        "market_breadth": {
            "positive_24h": sum((quote.price_change_pct_24h or 0) > 0 for quote in movers.values()),
            "measured": len(movers),
        },
        "market_plus30": {
            symbol: {
                "ticker_at": (quote.ticker_observed_at or quote.observed_at).astimezone(UTC).isoformat(),
                "return_24h_pct": str(quote.price_change_pct_24h),
                "quote_volume_24h": str(quote.quote_volume_24h),
            }
            for symbol, quote in movers.items()
            if (quote.price_change_pct_24h or 0) >= 30 and quote.quote_volume_24h >= CANONICAL_BOARD_MIN_VOLUME
        },
    }


def _enroll_research_path(
    conn: sqlite3.Connection, payload: dict[str, Any], arm: str, pick: dict[str, Any],
) -> bool:
    symbol = pick["symbol"]
    book = payload["quote_book_by_arm"].get(arm)
    if book is None:
        return False
    is_v3 = arm in BASE_V3_ARMS
    # Freeze the archived ask and its timestamp as a modeled reference at decision time.
    entry, stop = Decimal(pick["ask_at_observation"]), Decimal(pick["structural_stop"])
    if entry != Decimal(book["ask"]) or not Decimal(0) < stop < entry:
        return False
    ret_24h = book["price_change_pct_24h"]
    qv_24h = Decimal(book["quote_volume_24h"])
    evidence = {
        "entry_source": "archived_ask_at_decision",
        "book_at": book["book_observed_at"],
        "btc_ret_6h_pct": payload["btc_ret_6h_pct"],
        "market_breadth": payload["market_breadth"],
        "market_plus30": {
            "status": "already_qualified" if ret_24h is not None
            and Decimal(ret_24h) >= 30 and qv_24h >= CANONICAL_BOARD_MIN_VOLUME else "pending",
        },
        "grades": {
            kind: {"status": "pending"}
            for kind in (("plus30", "fixed_15r", "split_trail12") if is_v3 else ("plus30",))
        },
    }
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO atlas_st2_research_paths
            (policy_version, arm, slot, scan_id, symbol, decision_at, entry, stop, evidence_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            BASE_V3_POLICY if is_v3 else POLICY_VERSION,
            arm, payload["slot"], payload["scan_id"], symbol, payload["decision_at"],
            str(entry), str(stop), json.dumps(evidence, separators=(",", ":")),
        ),
    )

    return cursor.rowcount == 1

def _update_research_paths(
    conn: sqlite3.Connection, archived_1h: dict[str, list[Candle]],
    market_plus30: dict[str, dict[str, str]], at: datetime,
) -> None:
    rows = conn.execute("SELECT * FROM atlas_st2_research_paths WHERE pending = 1").fetchall()
    for row in rows:
        decision = datetime.fromisoformat(row["decision_at"])
        evidence = json.loads(row["evidence_json"])
        market = evidence["market_plus30"]
        if market["status"] == "pending":
            event = market_plus30.get(row["symbol"])
            if event is not None:
                ticker_at = datetime.fromisoformat(event["ticker_at"])
                if decision < ticker_at <= min(at, decision + timedelta(hours=24)):
                    market.update(status="observed_after_signal", **event)
            if market["status"] == "pending" and at >= decision + timedelta(hours=24):
                market["status"] = "not_observed_in_archives"
        grades = evidence["grades"]
        for kind in ("plus30", "fixed_15r", "split_trail12"):
            path: PathKind = kind
            if kind not in grades or grades[kind]["status"] != "pending":
                continue
            grade = grade_st2_path(
                archived_1h.get(row["symbol"], []), entered_at=decision, as_of=at,
                entry=Decimal(row["entry"]), stop=Decimal(row["stop"]), kind=path,
            )
            grades[kind] = {
                "status": grade.status,
                "observed_at": grade.observed_at.isoformat() if grade.observed_at else None,
                "net_r_24bps": float(grade.net_r_24bps) if grade.net_r_24bps is not None else None,
                "net_r_50bps": float(grade.net_r_50bps) if grade.net_r_50bps is not None else None,
            }
        pending = market["status"] == "pending" or any(g["status"] == "pending" for g in grades.values())
        serialized = json.dumps(evidence, separators=(",", ":"))
        if serialized != row["evidence_json"]:
            conn.execute(
                """
                UPDATE atlas_st2_research_paths SET pending = ?, evidence_json = ?
                WHERE policy_version = ? AND arm = ? AND slot = ?
                """,
                (int(pending), serialized, row["policy_version"], row["arm"], row["slot"]),
            )


def _summarize_research_paths(rows: list[sqlite3.Row], limit: int) -> dict[str, Any]:
    cohorts: dict[str, list[dict[str, Any]]] = {}
    recent: list[dict[str, Any]] = []
    v3_pairs: dict[int, dict[str, Any]] = {}
    for row in rows:
        evidence = json.loads(row["evidence_json"])
        cohorts.setdefault(row["arm"], []).append(evidence)
        if row["arm"] in BASE_V3_ARMS:
            v3_pairs.setdefault(row["slot"], {})[row["arm"]] = evidence["grades"]
        if len(recent) < limit:
            recent.append({
                **{key: row[key] for key in ("policy_version", "arm", "slot", "scan_id", "symbol",
                                            "decision_at", "entry", "stop")},
                **evidence,
            })
    metrics = {}
    for arm, episodes in cohorts.items():
        exits = {}
        for kind in ("fixed_15r", "split_trail12"):
            grades = [ep["grades"][kind] for ep in episodes if kind in ep["grades"]]
            if grades:
                totals = {}
                for cost in ("24bps", "50bps"):
                    values = [g[f"net_r_{cost}"] for g in grades if g.get(f"net_r_{cost}") is not None]
                    totals[cost] = {
                        "measured": len(values),
                        "net_r": round(sum(values), 4) if values else None,
                        "ex_top1_net_r": round(sum(values) - max(values), 4) if len(values) > 1 else None,
                    }
                exits[kind] = {"statuses": dict(Counter(g["status"] for g in grades)), "costs": totals}
        metrics[arm] = {
            "signals": len(episodes),
            "market_plus30": dict(Counter(ep["market_plus30"]["status"] for ep in episodes)),
            "plus30_before_stop": dict(Counter(ep["grades"]["plus30"]["status"] for ep in episodes)),
            "exits": exits,
        }
    paired_exits = {}
    ranked, rotation = BASE_V3_ARMS
    for kind in ("fixed_15r", "split_trail12"):
        costs = {}
        for cost in ("24bps", "50bps"):
            field = f"net_r_{cost}"
            observations = [
                (pair[ranked][kind].get(field), pair[rotation][kind].get(field))
                for pair in v3_pairs.values() if ranked in pair and rotation in pair
            ]
            deltas = [rank - control for rank, control in observations if rank is not None and control is not None]
            costs[cost] = {"measured_pairs": len(deltas), "ranked_minus_rotation_r": round(sum(deltas), 4) if deltas else None}
        paired_exits[kind] = costs
    return {"by_arm": metrics, "base_v3_paired_exits": paired_exits, "recent": recent}
