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
    ARMS,
    POLICY_VERSION,
    RankedST2Observer,
    _is_non_crypto_pegged,
)
from algotrader.domain.models import Quote, Venue
from algotrader.domain.scan_observations import ScanRecord
from algotrader.infrastructure.scan_archive import LocalScanArchive

ST2_SHADOW_SCHEMA_VERSION = "atlas-st2-shadow-v1"
ST2_SHADOW_SQLITE_TIMEOUT_SECONDS = 0.5
ST2_SHADOW_RETENTION_DAYS = 30
ST2_SHADOW_MAX_ROWS = 2000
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
    }


class RankedST2ShadowService:
    """Thread-safe, restart-durable SQLite service for archive-only ST2 v2 paired observation."""

    def __init__(self, db_path: Path | str) -> None:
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
            conn.commit()

    def _restore_observer(self, conn: sqlite3.Connection) -> RankedST2Observer:
        observer = RankedST2Observer()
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
            rs6_alert = alerts.get("rs6") if isinstance(alerts.get("rs6"), dict) else None
            rot_alert = alerts.get("rotation") if isinstance(alerts.get("rotation"), dict) else None
            rs6_sym = str(rs6_alert["symbol"]) if rs6_alert and rs6_alert.get("symbol") else None
            rot_sym = str(rot_alert["symbol"]) if rot_alert and rot_alert.get("symbol") else None
            paired = int(rs6_sym is not None and rot_sym is not None)
            divergent = int(bool(paired and rs6_sym != rot_sym))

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

            # Store compact durable receipt (omit bulky per-symbol decision map to keep SQLite small).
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
                "selected_count": int(report.get("selected_count") or 0),  # type: ignore[call-overload]
                "eligible_count": int(report.get("eligible_count") or 0),  # type: ignore[call-overload]
                "eligibility_counts": report.get("eligibility_counts") or {},
                "observed_top10_500k": report.get("observed_top10") or [],
                "board_5m_top10": board_5m_top10,
                "board_5m_eligible_count": board_5m_eligible,
                "alerts": alerts,
                "quote_book_by_arm": quote_book_by_arm,
                "paired_alert": bool(paired),
                "divergent_slot": bool(divergent),
            }

            seen_serialized = {
                arm: {sym: ts.astimezone(UTC).isoformat() for sym, ts in values.items()}
                for arm, values in observer._seen.items()
            }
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
            cutoff = (now_utc - timedelta(days=ST2_SHADOW_RETENTION_DAYS)).isoformat()
            conn.execute(
                "DELETE FROM atlas_st2_shadow_observations WHERE recorded_at < ?",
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

        status_counts: Counter[str] = Counter()
        board_hours: set[int] = set()
        paired_slots = 0
        divergent_slots = 0
        rs6_alerts = 0
        rotation_alerts = 0
        recent_alerts: list[dict[str, Any]] = []
        recent_observations: list[dict[str, Any]] = []

        for row in rows:
            status = str(row["status"])
            status_counts[status] += 1
            payload = json.loads(str(row["payload_json"]))
            dec_iso = str(row["decision_at"])
            if int(payload.get("board_5m_eligible_count") or 0) >= 100 and status.startswith("observed"):
                dec_dt = datetime.fromisoformat(dec_iso).astimezone(UTC)
                board_hours.add(int(dec_dt.timestamp()) // 3600)
            if int(row["paired_alert"]):
                paired_slots += 1
            if int(row["divergent_slot"]):
                divergent_slots += 1
            if row["rs6_symbol"]:
                rs6_alerts += 1
            if row["rotation_symbol"]:
                rotation_alerts += 1
            if (row["rs6_symbol"] or row["rotation_symbol"]) and len(recent_alerts) < limit:
                recent_alerts.append(
                    {
                        "scan_id": str(row["scan_id"]),
                        "decision_at": dec_iso,
                        "slot": int(row["slot"]),
                        "paired": bool(row["paired_alert"]),
                        "divergent": bool(row["divergent_slot"]),
                        "rs6": (payload.get("alerts") or {}).get("rs6"),
                        "rotation": (payload.get("alerts") or {}).get("rotation"),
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
                        "btc_cascade_active": bool(payload.get("btc_cascade_active", False)),
                        "rs6_symbol": row["rs6_symbol"],
                        "rotation_symbol": row["rotation_symbol"],
                        "divergent": bool(row["divergent_slot"]),
                        "board_5m_top10": payload.get("board_5m_top10") or [],
                        "board_5m_eligible_count": int(payload.get("board_5m_eligible_count") or 0),
                    }
                )

        seen_active: dict[str, int] = {}
        if state_row is not None and state_row["seen_json"]:
            raw_seen = json.loads(str(state_row["seen_json"]))
            for arm in ARMS:
                seen_active[arm] = sum(
                    1
                    for ts in (raw_seen.get(arm) or {}).values()
                    if ref_now - datetime.fromisoformat(str(ts)).astimezone(UTC) < timedelta(hours=48)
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
            "alerts_by_arm": {"rs6": rs6_alerts, "rotation": rotation_alerts},
            "state": {
                "last_decision_at": str(state_row["last_decision_at"]) if state_row and state_row["last_decision_at"] else None,
                "used_slot": int(state_row["used_slot"]) if state_row and state_row["used_slot"] is not None else None,
                "active_cooldown_counts": seen_active,
                "updated_at": str(state_row["updated_at"]) if state_row and state_row["updated_at"] else None,
            },
            "recent_alerts": recent_alerts,
            "recent_observations": recent_observations,
        }
