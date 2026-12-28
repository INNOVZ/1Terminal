"""Durable destination-scoped SQLite outbox and baseline store for Telegram alerts."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class PendingTelegramMessage:
    feed: str
    event_type: str
    dedupe_key: str
    html_text: str
    silent: bool = False
    reply_markup: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class OutboxMessage:
    id: int
    destination_key: str
    feed: str
    event_type: str
    dedupe_key: str
    html_text: str
    status: str
    attempts: int
    next_attempt_at: datetime
    telegram_message_id: int | None
    last_error_code: str | None
    created_at: datetime
    sent_at: datetime | None
    silent: bool = False
    reply_markup: dict[str, Any] | None = None


def _utc_now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(UTC)).astimezone(UTC)


def _parse_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


class TelegramAlertStore:
    """Thread-safe SQLite outbox, baseline, and rate-limit store scoped per destination."""

    def __init__(self, db_path: Path | str) -> None:
        self._path = Path(db_path)
        self._lock = threading.Lock()
        self._ensure_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA synchronous=FULL")
            self._restrict_permissions()
            yield conn
        finally:
            conn.close()

    def _restrict_permissions(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            path = Path(f"{self._path}{suffix}")
            if path.exists():
                with suppress(OSError):
                    os.chmod(path, 0o600)

    def _ensure_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telegram_alert_state (
                        destination_key TEXT NOT NULL,
                        feed TEXT NOT NULL,
                        baseline_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (destination_key, feed)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telegram_alert_outbox (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        destination_key TEXT NOT NULL,
                        feed TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        dedupe_key TEXT NOT NULL,
                        html_text TEXT NOT NULL,
                        status TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        next_attempt_at TEXT NOT NULL,
                        telegram_message_id INTEGER,
                        last_error_code TEXT,
                        created_at TEXT NOT NULL,
                        sent_at TEXT,
                        silent INTEGER NOT NULL DEFAULT 0,
                        reply_markup_json TEXT
                    )
                    """
                )
                cols = {
                    str(row["name"])
                    for row in conn.execute("PRAGMA table_info(telegram_alert_outbox)").fetchall()
                }
                if "silent" not in cols:
                    conn.execute(
                        "ALTER TABLE telegram_alert_outbox ADD COLUMN silent INTEGER NOT NULL DEFAULT 0"
                    )
                if "reply_markup_json" not in cols:
                    conn.execute(
                        "ALTER TABLE telegram_alert_outbox ADD COLUMN reply_markup_json TEXT"
                    )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_telegram_outbox_pending
                    ON telegram_alert_outbox (destination_key, status, next_attempt_at, id)
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telegram_alert_rate_limit (
                        destination_key TEXT PRIMARY KEY,
                        next_eligible_send_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.commit()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def commit_feed_snapshot(
        self,
        destination_key: str,
        feed: str,
        next_baseline: dict[str, Any],
        build_messages: Callable[[dict[str, Any], dict[str, Any]], list[PendingTelegramMessage]],
        *,
        now: datetime | None = None,
    ) -> tuple[bool, int]:
        """Atomically update baseline and enqueue pending outbox rows in one transaction.

        Returns ``(seeded_silently, enqueued_count)``.
        """
        ref_now = _utc_now(now)
        now_iso = ref_now.isoformat()
        next_json = json.dumps(next_baseline, sort_keys=True, separators=(",", ":"))

        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    """
                    SELECT baseline_json FROM telegram_alert_state
                    WHERE destination_key = ? AND feed = ?
                    """,
                    (destination_key, feed),
                ).fetchone()

                if row is None:
                    conn.execute(
                        """
                        INSERT INTO telegram_alert_state (destination_key, feed, baseline_json, updated_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (destination_key, feed, next_json, now_iso),
                    )
                    conn.commit()
                    return True, 0

                try:
                    prev_baseline = json.loads(str(row["baseline_json"]))
                    if not isinstance(prev_baseline, dict):
                        prev_baseline = {}
                except json.JSONDecodeError:
                    prev_baseline = {}

                messages = build_messages(prev_baseline, next_baseline)
                conn.execute(
                    """
                    UPDATE telegram_alert_state
                    SET baseline_json = ?, updated_at = ?
                    WHERE destination_key = ? AND feed = ?
                    """,
                    (next_json, now_iso, destination_key, feed),
                )
                for msg in messages:
                    conn.execute(
                        """
                        INSERT INTO telegram_alert_outbox (
                            destination_key,
                            feed,
                            event_type,
                            dedupe_key,
                            html_text,
                            status,
                            attempts,
                            next_attempt_at,
                            created_at,
                            silent,
                            reply_markup_json
                        )
                        VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)
                        """,
                        (
                            destination_key,
                            msg.feed,
                            msg.event_type,
                            msg.dedupe_key,
                            msg.html_text,
                            now_iso,
                            now_iso,
                            1 if msg.silent else 0,
                            json.dumps(msg.reply_markup, separators=(",", ":"))
                            if msg.reply_markup is not None
                            else None,
                        ),
                    )
                conn.commit()
                return False, len(messages)
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def commit_status_digest_if_due(
        self,
        destination_key: str,
        bucket_id: str,
        build_message: Callable[[], PendingTelegramMessage],
        *,
        now: datetime | None = None,
    ) -> bool:
        """Atomically record ``bucket_id`` and enqueue one status digest if not yet sent for this bucket."""
        ref_now = _utc_now(now)
        now_iso = ref_now.isoformat()
        next_json = json.dumps({"last_bucket": bucket_id}, sort_keys=True, separators=(",", ":"))

        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    """
                    SELECT baseline_json FROM telegram_alert_state
                    WHERE destination_key = ? AND feed = 'status_digest'
                    """,
                    (destination_key,),
                ).fetchone()
                if row is not None:
                    try:
                        parsed = json.loads(str(row["baseline_json"]))
                        if isinstance(parsed, dict) and parsed.get("last_bucket") == bucket_id:
                            conn.commit()
                            return False
                    except json.JSONDecodeError:
                        pass

                msg = build_message()
                conn.execute(
                    """
                    INSERT INTO telegram_alert_state (destination_key, feed, baseline_json, updated_at)
                    VALUES (?, 'status_digest', ?, ?)
                    ON CONFLICT(destination_key, feed) DO UPDATE SET
                        baseline_json = excluded.baseline_json,
                        updated_at = excluded.updated_at
                    """,
                    (destination_key, next_json, now_iso),
                )
                conn.execute(
                    """
                    INSERT INTO telegram_alert_outbox (
                        destination_key,
                        feed,
                        event_type,
                        dedupe_key,
                        html_text,
                        status,
                        attempts,
                        next_attempt_at,
                        created_at,
                        silent,
                        reply_markup_json
                    )
                    VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)
                    """,
                    (
                        destination_key,
                        msg.feed,
                        msg.event_type,
                        msg.dedupe_key,
                        msg.html_text,
                        now_iso,
                        now_iso,
                        1 if msg.silent else 0,
                        json.dumps(msg.reply_markup, separators=(",", ":"))
                        if msg.reply_markup is not None
                        else None,
                    ),
                )
                conn.commit()
                return True
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def get_baseline(self, destination_key: str, feed: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT baseline_json FROM telegram_alert_state
                WHERE destination_key = ? AND feed = ?
                """,
                (destination_key, feed),
            ).fetchone()
        if row is None:
            return None
        try:
            parsed = json.loads(str(row["baseline_json"]))
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None

    def clear_feed_baseline(self, destination_key: str, feed: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    DELETE FROM telegram_alert_state
                    WHERE destination_key = ? AND feed = ?
                    """,
                    (destination_key, feed),
                )
                conn.commit()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def peek_oldest_pending_message(self, destination_key: str) -> OutboxMessage | None:
        """Return the oldest pending message in strict per-destination FIFO order."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM telegram_alert_outbox
                WHERE destination_key = ? AND status = 'pending'
                ORDER BY id ASC
                LIMIT 1
                """,
                (destination_key,),
            ).fetchone()
        return self._row_to_outbox(row) if row is not None else None

    def next_pending_message(
        self, destination_key: str, *, now: datetime | None = None
    ) -> OutboxMessage | None:
        """Return the FIFO head pending message only if it is due at ``now``."""
        oldest = self.peek_oldest_pending_message(destination_key)
        if oldest is None or oldest.next_attempt_at > _utc_now(now):
            return None
        return oldest

    def next_pending_wake_at(self, destination_key: str) -> datetime | None:
        oldest = self.peek_oldest_pending_message(destination_key)
        return oldest.next_attempt_at if oldest is not None else None

    def list_outbox(
        self, destination_key: str, *, status: str | None = None, limit: int = 100
    ) -> list[OutboxMessage]:
        with self._lock, self._connect() as conn:
            if status is None:
                rows = conn.execute(
                    """
                    SELECT * FROM telegram_alert_outbox
                    WHERE destination_key = ?
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (destination_key, max(1, limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM telegram_alert_outbox
                    WHERE destination_key = ? AND status = ?
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (destination_key, status, max(1, limit)),
                ).fetchall()
        return [self._row_to_outbox(row) for row in rows]

    def mark_sent(
        self, outbox_id: int, telegram_message_id: int | None, *, now: datetime | None = None
    ) -> None:
        now_iso = _utc_now(now).isoformat()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE telegram_alert_outbox
                    SET status = 'sent',
                        attempts = attempts + 1,
                        telegram_message_id = ?,
                        last_error_code = NULL,
                        sent_at = ?
                    WHERE id = ?
                    """,
                    (telegram_message_id, now_iso, outbox_id),
                )
                conn.commit()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def mark_retry(
        self,
        outbox_id: int,
        error_code: str,
        next_attempt_at: datetime,
        *,
        max_attempts: int = 8,
        count_attempt: bool = True,
    ) -> str:
        next_iso = _utc_now(next_attempt_at).isoformat()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT attempts FROM telegram_alert_outbox WHERE id = ?",
                    (outbox_id,),
                ).fetchone()
                if row is None:
                    conn.commit()
                    return "missing"
                next_attempts = int(row["attempts"]) + (1 if count_attempt else 0)
                next_status = "failed_expired" if next_attempts >= max_attempts else "pending"
                conn.execute(
                    """
                    UPDATE telegram_alert_outbox
                    SET status = ?,
                        attempts = ?,
                        next_attempt_at = ?,
                        last_error_code = ?
                    WHERE id = ?
                    """,
                    (next_status, next_attempts, next_iso, error_code, outbox_id),
                )
                conn.commit()
                return next_status
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def mark_permanent_failure(self, outbox_id: int, error_code: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE telegram_alert_outbox
                    SET status = 'failed_permanent',
                        attempts = attempts + 1,
                        last_error_code = ?
                    WHERE id = ?
                    """,
                    (error_code, outbox_id),
                )
                conn.commit()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def get_next_eligible_send_at(self, destination_key: str) -> datetime | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT next_eligible_send_at FROM telegram_alert_rate_limit
                WHERE destination_key = ?
                """,
                (destination_key,),
            ).fetchone()
        if row is None:
            return None
        return _parse_utc(str(row["next_eligible_send_at"]))

    def set_next_eligible_send_at(
        self, destination_key: str, when: datetime, *, now: datetime | None = None
    ) -> datetime:
        """Advance destination's next eligible send timestamp monotonically."""
        target = _utc_now(when)
        now_iso = _utc_now(now).isoformat()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    """
                    SELECT next_eligible_send_at FROM telegram_alert_rate_limit
                    WHERE destination_key = ?
                    """,
                    (destination_key,),
                ).fetchone()
                effective = target
                if row is not None:
                    existing = _parse_utc(str(row["next_eligible_send_at"]))
                    if existing is not None and existing > effective:
                        effective = existing
                conn.execute(
                    """
                    INSERT INTO telegram_alert_rate_limit (
                        destination_key, next_eligible_send_at, updated_at
                    )
                    VALUES (?, ?, ?)
                    ON CONFLICT(destination_key) DO UPDATE SET
                        next_eligible_send_at = excluded.next_eligible_send_at,
                        updated_at = excluded.updated_at
                    """,
                    (destination_key, effective.isoformat(), now_iso),
                )
                conn.commit()
                return effective
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def prune_history(self, *, now: datetime | None = None, retention_days: int = 14) -> int:
        cutoff_iso = (_utc_now(now) - timedelta(days=max(1, retention_days))).isoformat()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    """
                    DELETE FROM telegram_alert_outbox
                    WHERE status IN ('sent', 'failed_permanent', 'failed_expired')
                      AND created_at < ?
                    """,
                    (cutoff_iso,),
                )
                conn.commit()
                return max(0, int(cursor.rowcount or 0))
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise

    @staticmethod
    def _row_to_outbox(row: sqlite3.Row) -> OutboxMessage:
        created = _parse_utc(str(row["created_at"])) or datetime.now(UTC)
        next_at = _parse_utc(str(row["next_attempt_at"])) or created
        sent_at = _parse_utc(str(row["sent_at"])) if row["sent_at"] is not None else None
        msg_id = int(row["telegram_message_id"]) if row["telegram_message_id"] is not None else None
        err = str(row["last_error_code"]) if row["last_error_code"] is not None else None
        silent_val = bool(row["silent"]) if row["silent"] is not None else False
        raw_markup = row["reply_markup_json"]
        reply_markup: dict[str, Any] | None = None
        if isinstance(raw_markup, str) and raw_markup:
            with suppress(json.JSONDecodeError):
                parsed = json.loads(raw_markup)
                if isinstance(parsed, dict):
                    reply_markup = parsed
        return OutboxMessage(
            id=int(row["id"]),
            destination_key=str(row["destination_key"]),
            feed=str(row["feed"]),
            event_type=str(row["event_type"]),
            dedupe_key=str(row["dedupe_key"]),
            html_text=str(row["html_text"]),
            status=str(row["status"]),
            attempts=int(row["attempts"]),
            next_attempt_at=next_at,
            telegram_message_id=msg_id,
            last_error_code=err,
            created_at=created,
            sent_at=sent_at,
            silent=silent_val,
            reply_markup=reply_markup,
        )
