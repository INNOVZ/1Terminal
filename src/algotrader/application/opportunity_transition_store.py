"""Bounded latest-observation state; separate from immutable signal/risk episodes."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Any

from algotrader.domain.opportunity_transitions import compare_snapshots

_PATH_LOCKS_GUARD = Lock()
_PATH_LOCKS: dict[Path, Lock] = {}


def _lock_for_path(path: Path) -> Lock:
    resolved = path.resolve()
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(resolved)
        if lock is None:
            lock = Lock()
            _PATH_LOCKS[resolved] = lock
        return lock


class OpportunityTransitionStore:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def observe(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        at = datetime.fromisoformat(str(snapshot["observed_at"]))
        if at.tzinfo is None:
            raise ValueError("timezone-aware observation required")
        key = json.dumps(
            [snapshot.get(k) for k in ("symbol", "direction", "family", "policy")],
            separators=(",", ":"),
        )
        encoded = json.dumps(snapshot, allow_nan=False, sort_keys=True)
        if len(encoded) > 8192 or len(key) > 512:
            raise ValueError("transition snapshot too large")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _lock_for_path(self.path), closing(sqlite3.connect(self.path, timeout=5.0)) as conn, conn:
            with contextlib.suppress(sqlite3.OperationalError):
                conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS opportunity_transition_latest (identity TEXT PRIMARY KEY, observed_at TEXT NOT NULL, payload TEXT NOT NULL)"
            )
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT payload FROM opportunity_transition_latest WHERE identity=?", (key,)
            ).fetchone()
            previous = json.loads(row[0]) if row else None
            evidence = compare_snapshots(snapshot, previous)
            if previous is not None and datetime.fromisoformat(previous["observed_at"]) >= at:
                return evidence
            conn.execute(
                "INSERT OR REPLACE INTO opportunity_transition_latest VALUES (?,?,?)",
                (key, at.astimezone(UTC).isoformat(), encoded),
            )
            conn.execute(
                "DELETE FROM opportunity_transition_latest WHERE observed_at < ?",
                ((at - timedelta(hours=48)).astimezone(UTC).isoformat(),),
            )
            conn.execute(
                "DELETE FROM opportunity_transition_latest WHERE identity IN (SELECT identity FROM opportunity_transition_latest ORDER BY observed_at DESC,identity LIMIT -1 OFFSET 2048)"
            )
            return evidence


def attach_transition_evidence(
    candidates: list[dict[str, Any]], path: Path | str | None, policy: str
) -> None:
    for candidate in candidates:
        snapshot = candidate.get("transition_snapshot")
        if not isinstance(snapshot, dict):
            candidate["transition_evidence"] = {
                "status": "unavailable",
                "reason": "no_current_feature_snapshot",
            }
            continue
        try:
            if not isinstance(path, (Path, str)):
                raise ValueError("transition database unconfigured")
            candidate["transition_evidence"] = OpportunityTransitionStore(path).observe(
                {**snapshot, "policy": policy}
            )
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            # Telemetry failure is visible but cannot change qualified signal admission.
            candidate["transition_evidence"] = {
                "status": "unavailable",
                "reason": "transition_state_unavailable",
            }
