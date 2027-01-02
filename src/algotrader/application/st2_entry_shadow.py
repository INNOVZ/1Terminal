"""Bounded public-data collection and paired reporting for the Base-v3 entry experiment."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol

from algotrader.domain.models import Candle
from algotrader.domain.st2_entry import (
    BAR,
    FLOORS_50BPS,
    LEGACY_POLICY,
    MAX_DELAY,
    POLICY,
    EntryBook,
    confirmation,
    entry_status,
    remaining_rr_50bps,
)
from algotrader.domain.st2_outcomes import PathKind, grade_st2_path

EXITS: tuple[PathKind, ...] = ("fixed_15r", "split_trail12")
PATHS: tuple[PathKind, ...] = ("plus30", *EXITS)


class EntryMarket(Protocol):
    async def st2_entry_candles(self, symbol: str) -> Sequence[Candle]: ...
    async def st2_entry_book(self, symbol: str) -> EntryBook | None: ...


async def check_entry(
    candidate: dict[str, Any], market: EntryMarket, clock: Callable[[], datetime],
    can_request: Callable[[], bool],
) -> dict[str, Any] | None:
    """A due check consumes at most one candle request and one book request."""
    signal_at = datetime.fromisoformat(candidate["decision_at"])
    due = datetime.fromisoformat(candidate["next_check_at"])
    deadline = due + MAX_DELAY
    if clock() > deadline:
        return {"status": "unknown_missed_check", "checked_at": clock().isoformat()}
    if not can_request():
        return None
    level, stop, target = (Decimal(candidate[key]) for key in ("entry", "stop", "target"))
    policy = json.loads(candidate["evidence_json"]).get("policy", LEGACY_POLICY)
    evidence: dict[str, Any] = {
        "candle_boundary": due.isoformat(), "remaining_rr_floor_50bps": str(FLOORS_50BPS[policy]),
    }
    try:
        async with asyncio.timeout(4):
            bars = await market.st2_entry_candles(candidate["symbol"])
            status = confirmation(bars, signal_at=signal_at, boundary=due, level=level, stop=stop, target=target)
            if status == "confirmed":
                evidence["confirmation_close"] = str(next(b.close for b in bars if b.opened_at == due - BAR))
                if not can_request():
                    return {**evidence, "status": "unknown_book_budget", "checked_at": clock().isoformat()}
                book = await market.st2_entry_book(candidate["symbol"])
                received_at = clock()
                status = entry_status(book, after=due, received_at=received_at, deadline=deadline,
                                      stop=stop, target=target, policy=policy)
                if book is not None:
                    evidence.update(book_at=book.observed_at.isoformat(), bid=str(book.bid), ask=str(book.ask))
                    if book.ask.is_finite() and stop < book.ask < target:
                        evidence["remaining_rr_50bps"] = str(remaining_rr_50bps(book.ask, stop, target))
                if status == "filled":
                    evidence.update(entered_at=received_at.isoformat(), grades={kind: {"status": "pending"} for kind in PATHS})
    except Exception as exc:
        return {**evidence, "status": "unknown_market_data", "error_type": type(exc).__name__,
                "checked_at": clock().isoformat()}
    if clock() > deadline:
        status = "unknown_missed_check"
    return {**evidence, "status": status, "checked_at": clock().isoformat()}


def update_entry_grades(
    conn: sqlite3.Connection, archived: dict[str, list[Candle]], as_of: datetime,
) -> None:
    for row in conn.execute(
        "SELECT * FROM atlas_st2_entry_shadow WHERE status = 'filled' AND pending = 1",
    ).fetchall():
        evidence = json.loads(row["evidence_json"])
        grades = evidence["grades"]
        for kind in PATHS:
            if grades[kind]["status"] != "pending":
                continue
            grade = grade_st2_path(
                archived.get(row["symbol"], []), entered_at=datetime.fromisoformat(evidence["entered_at"]),
                as_of=as_of, entry=Decimal(evidence["ask"]), stop=Decimal(row["stop"]), kind=kind,
                frozen_target=Decimal(row["target"]), horizon_from=datetime.fromisoformat(row["decision_at"]),
            )
            grades[kind] = {
                "status": grade.status,
                "observed_at": grade.observed_at.isoformat() if grade.observed_at else None,
                "net_r_24bps": float(grade.net_r_24bps) if grade.net_r_24bps is not None else None,
                "net_r_50bps": float(grade.net_r_50bps) if grade.net_r_50bps is not None else None,
            }
        serialized = json.dumps(evidence, separators=(",", ":"))
        if serialized != row["evidence_json"]:
            conn.execute(
                "UPDATE atlas_st2_entry_shadow SET evidence_json = ?, pending = ? WHERE scan_id = ?",
                (serialized, int(any(g["status"] == "pending" for g in grades.values())), row["scan_id"]),
            )


def summarize_entry_shadow(
    rows: list[sqlite3.Row], controls: list[sqlite3.Row], limit: int, enabled: bool, *, policy: str = POLICY,
) -> dict[str, Any]:
    by_scan = {r["scan_id"]: json.loads(r["evidence_json"]) for r in controls if r["arm"] == "base_v3_ranked"}
    receipts = [
        {**dict(row), "evidence": json.loads(row["evidence_json"]), "control": by_scan.get(row["scan_id"])}
        for row in rows if row["entry_policy"] == policy
    ]
    results = {}
    for kind in PATHS:
        paired: dict[str, Any] = {}
        for fee in ("24bps", "50bps") if kind != "plus30" else ("before_stop",):
            pairs: list[tuple[float, float, bool]] = []
            for row in receipts:
                control = ((row["control"] or {}).get("grades") or {}).get(kind) or {}
                delayed = (row["evidence"].get("grades") or {}).get(kind) or {}
                no_fill = row["status"].startswith("no_fill_")
                if kind == "plus30":
                    known = {"target_first", "stop_first", "expired"}
                    if control.get("status") in known and (no_fill or delayed.get("status") in known):
                        pairs.append((float(control["status"] == "target_first"),
                                      float(delayed.get("status") == "target_first"), no_fill))
                else:
                    first, second = control.get(f"net_r_{fee}"), delayed.get(f"net_r_{fee}")
                    if first is not None and (no_fill or second is not None):
                        pairs.append((float(first), 0.0 if second is None or no_fill else float(second), bool(no_fill)))
            n = len(pairs)
            if kind == "plus30":
                paired[fee] = {
                    "comparable_alerts": n, "control_hits": sum(a > 0 for a, _, _ in pairs),
                    "confirmation_hits": sum(b > 0 for _, b, _ in pairs),
                    "control_hits_missed": sum(a > 0 and b == 0 for a, b, _ in pairs),
                }
            else:
                control_total = sum(a for a, _, _ in pairs)
                delayed_total = sum(b for _, b, _ in pairs)
                paired[fee] = {
                    "comparable_alerts": n,
                    "control_positive": sum(a > 0 for a, _, _ in pairs),
                    "confirmation_measured_entries": sum(not skipped for _, _, skipped in pairs),
                    "confirmation_positive": sum(b > 0 for _, b, _ in pairs),
                    "control_net_r_per_alert": round(control_total / n, 4) if n else None,
                    "confirmation_net_r_per_alert": round(delayed_total / n, 4) if n else None,
                    "delta_net_r_per_alert": round((delayed_total - control_total) / n, 4) if n else None,
                }
        if kind == "fixed_15r":
            paired["initial_stop_first"] = {
                "control": sum(
                    ((row["control"] or {}).get("grades") or {}).get(kind, {}).get("status") == "stop_first"
                    for row in receipts
                ),
                "confirmation": sum(
                    row["evidence"].get("grades", {}).get(kind, {}).get("status") == "stop_first"
                    for row in receipts
                ),
            }
        results[kind] = paired
    for r in receipts:
        del r["evidence_json"]
    return {
        "enabled": enabled, "policy": policy, "remaining_rr_floor_50bps": str(FLOORS_50BPS[policy]),
        "original_alerts": len(receipts),
        "statuses": dict(Counter(r["status"] for r in receipts)),
        "paired": results, "recent": receipts[:limit],
    }
