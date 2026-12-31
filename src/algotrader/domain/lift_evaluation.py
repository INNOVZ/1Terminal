"""Deterministic domain evaluators for Test 1 (Discovery Lift) and Test 2 (Entry Lift).

Strictly read-only research measurement:
- Test 1 (Discovery Lift): compares pre-Stage-2 leadership-aware discretionary allocation
  against the displaced tail and rotation controls at identical 75-slot budgets. Tracks
  distinct pre-board early Top-10 catches, lead times, and displaced candidates, keeping
  un-enriched candidates explicitly marked `unknown` (never assumed failed).
- Test 2 (Entry Lift): compares leadership-flow ordering against legacy ordering on the
  exact same qualified finalists and slot caps from the first eligible ask, computing
  after-cost Net R at 24 bps and 50 bps, win rate by route (`DIRECT_CORE`, `G2_FUTURES_HOLD`,
  `WATCHLIST_COIL`), and early Top-10 catches with >= 1.25R net T1 room.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from algotrader.domain.models import Candle

D = Decimal
ZERO = D("0")
FRICTION_24_BPS = D("0.0024")
FRICTION_50_BPS = D("0.0050")
MIN_EARLY_CATCH_NET_RR = D("1.25")


def compute_ask_net_rr_t1(
    *,
    ask: Decimal | None,
    stop: Decimal | None,
    target_1: Decimal | None,
    direction: str = "long",
    friction_rate: Decimal = FRICTION_24_BPS,
) -> Decimal | None:
    """Compute after-cost net reward-to-risk to T1 from the first eligible ask."""
    if (
        ask is None
        or stop is None
        or target_1 is None
        or not (ask.is_finite() and stop.is_finite() and target_1.is_finite())
        or ask <= ZERO
        or stop <= ZERO
        or target_1 <= ZERO
    ):
        return None
    is_short = direction.lower().strip() == "short"
    if is_short:
        if not (target_1 < ask < stop):
            return None
        gross_reward = (ask - target_1) / ask
        gross_risk = (stop - ask) / ask
    else:
        if not (stop < ask < target_1):
            return None
        gross_reward = (target_1 - ask) / ask
        gross_risk = (ask - stop) / ask
    net_risk = gross_risk + friction_rate
    if net_risk <= ZERO:
        return None
    net_reward = gross_reward - friction_rate
    return (net_reward / net_risk).quantize(D("0.01"))


def _parse_dt(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw.astimezone(UTC) if raw.tzinfo is not None else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(UTC) if dt.tzinfo is not None else None


def _parse_dec(raw: Any) -> Decimal | None:
    if raw is None or raw == "":
        return None
    try:
        val = D(str(raw))
        return val if val.is_finite() else None
    except Exception:
        return None


def _find_pre_board_top10_arrival(
    symbol: str,
    evaluated_at: datetime,
    top10_boards: Sequence[Mapping[str, Any]],
    *,
    horizon_hours: float = 48.0,
) -> dict[str, Any] | None:
    """Return first Top-10 arrival strictly after `evaluated_at` if symbol was NOT already ranked."""
    sym = symbol.upper().strip()
    if not sym or not top10_boards:
        return None
    horizon_end = evaluated_at + timedelta(hours=horizon_hours)
    pre_window_start = evaluated_at - timedelta(minutes=30)
    pre_window_end = evaluated_at + timedelta(minutes=5)
    already_ranked = False
    first_arrival: datetime | None = None
    for board in top10_boards:
        b_at = _parse_dt(board.get("at") or board.get("observed_at"))
        if b_at is None:
            continue
        raw_top10 = board.get("top10") or board.get("top_10") or ()
        top_syms = {str(s).upper().strip() for s in raw_top10 if s}
        if pre_window_start <= b_at <= pre_window_end and sym in top_syms:
            already_ranked = True
        if pre_window_end < b_at <= horizon_end and sym in top_syms:
            if first_arrival is None or b_at < first_arrival:
                first_arrival = b_at
    if already_ranked or first_arrival is None:
        return None
    return {
        "first_top10_at": first_arrival.isoformat(),
        "lead_time_hours": round((first_arrival - evaluated_at).total_seconds() / 3600.0, 2),
    }


def evaluate_discovery_lift(
    tail_receipts: Sequence[Mapping[str, Any]],
    top10_boards: Sequence[Mapping[str, Any]],
    *,
    horizon_hours: float = 48.0,
    arms: Sequence[str] = (
        "discretionary_tail",
        "regime_challenger_cap6",
        "leadership_challenger_cap6",
        "rotation_control_cap6",
    ),
) -> dict[str, Any]:
    """Evaluate Test 1 (Discovery Lift) across Stage-2 tail allocation shadow arms.

    Explicitly separates `qualified`, `not_qualified`, and `unknown` (un-enriched) states
    so an un-enriched displaced candidate is never miscounted as a qualification failure.
    """
    arm_stats: dict[str, dict[str, Any]] = {}
    displaced_log: list[dict[str, Any]] = []

    for arm in arms:
        nominations = 0
        qualified = 0
        not_qualified = 0
        unknown = 0
        distinct_early: dict[str, dict[str, Any]] = {}
        lead_times: list[float] = []

        for row in tail_receipts:
            payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else row
            if not isinstance(payload, Mapping) or payload.get("saturated") is not True:
                continue
            eval_at = _parse_dt(payload.get("evaluated_at") or row.get("recorded_at"))
            if eval_at is None:
                continue
            cand = payload.get(arm)
            if not isinstance(cand, Mapping):
                continue
            sym = str(cand.get("symbol") or "").upper().strip()
            if not sym:
                continue
            nominations += 1

            q_status = str(cand.get("qualification_status") or "").strip().lower()
            if q_status not in ("qualified", "not_qualified", "unknown"):
                # Legacy payload fallback: only trust boolean when arm was actually enriched!
                was_promoted = (
                    arm == "regime_challenger_cap6" and payload.get("cap6_promoted_live") is True
                )
                was_live_tail = (
                    arm == "discretionary_tail" and payload.get("cap6_promoted_live") is not True
                )
                if was_promoted:
                    q_status = "qualified" if payload.get("cap6_qualified_live") is True else "not_qualified"
                elif was_live_tail:
                    q_status = "qualified" if cand.get("qualified_live") is True else "not_qualified"
                else:
                    q_status = "unknown"

            if q_status == "qualified":
                qualified += 1
            elif q_status == "not_qualified":
                not_qualified += 1
            else:
                unknown += 1

            arrival = _find_pre_board_top10_arrival(
                sym, eval_at, top10_boards, horizon_hours=horizon_hours
            )
            if arrival is not None:
                key = f"{sym}:{arrival['first_top10_at'][:13]}"
                prev = distinct_early.get(key)
                if prev is None or arrival["lead_time_hours"] > prev["lead_time_hours"]:
                    distinct_early[key] = {
                        "symbol": sym,
                        "evaluated_at": eval_at.isoformat(),
                        "qualification_status": q_status,
                        **arrival,
                    }

        lead_times = [item["lead_time_hours"] for item in distinct_early.values()]
        arm_stats[arm] = {
            "nominations": nominations,
            "qualified": qualified,
            "not_qualified": not_qualified,
            "unknown_not_enriched": unknown,
            "distinct_early_top10_catches": len(distinct_early),
            "median_lead_time_hours": round(statistics.median(lead_times), 2) if lead_times else None,
            "mean_lead_time_hours": round(statistics.mean(lead_times), 2) if lead_times else None,
            "early_catches": sorted(distinct_early.values(), key=lambda x: x["evaluated_at"]),
        }

    # Audit every displaced tail candidate explicitly (preserving unknown status if un-enriched)
    for row in tail_receipts:
        payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else row
        if not isinstance(payload, Mapping) or payload.get("saturated") is not True:
            continue
        eval_at = _parse_dt(payload.get("evaluated_at") or row.get("recorded_at"))
        tail = payload.get("discretionary_tail")
        if eval_at is None or not isinstance(tail, Mapping) or not tail.get("symbol"):
            continue
        tail_sym = str(tail["symbol"]).upper().strip()
        displaced_q = str(
            tail.get("qualification_status")
            or (
                "unknown"
                if payload.get("cap6_promoted_live") is True
                else ("qualified" if tail.get("qualified_live") is True else "not_qualified")
            )
        )
        arrival = _find_pre_board_top10_arrival(
            tail_sym, eval_at, top10_boards, horizon_hours=horizon_hours
        )
        displaced_log.append(
            {
                "evaluated_at": eval_at.isoformat(),
                "displaced_symbol": tail_sym,
                "displaced_qualification_status": displaced_q,
                "cap6_promoted_live": bool(payload.get("cap6_promoted_live") is True),
                "promoted_symbol": payload.get("cap6_promoted_symbol"),
                "leadership_challenger_symbol": (
                    (payload.get("leadership_challenger_cap6") or {}).get("symbol")
                    if isinstance(payload.get("leadership_challenger_cap6"), Mapping)
                    else None
                ),
                "displaced_early_top10": arrival,
            }
        )

    return {
        "arms": arm_stats,
        "displaced_audit": displaced_log,
        "displaced_qualified_count": sum(
            1 for d in displaced_log if d["displaced_qualification_status"] == "qualified"
        ),
        "displaced_unknown_count": sum(
            1 for d in displaced_log if d["displaced_qualification_status"] == "unknown"
        ),
    }


def grade_trade_from_first_ask(
    *,
    ask: Decimal,
    stop: Decimal,
    target_1: Decimal,
    direction: str,
    candles: Sequence[Candle],
    entered_at: datetime,
    horizon_hours: float = 48.0,
) -> dict[str, Any]:
    """Grade one entry from its first eligible ask on closed bars with stop-first priority."""
    is_short = direction.lower().strip() == "short"
    if not (ask > ZERO and stop > ZERO and target_1 > ZERO):
        return {"status": "invalid"}
    if (is_short and not (target_1 < ask < stop)) or (not is_short and not (stop < ask < target_1)):
        return {"status": "invalid"}

    gross_risk = ((stop - ask) / ask) if is_short else ((ask - stop) / ask)
    if gross_risk <= ZERO:
        return {"status": "invalid"}

    end_at = entered_at + timedelta(hours=horizon_hours)
    post = sorted(
        (c for c in candles if c.closed and c.opened_at >= entered_at and c.closed_at <= end_at),
        key=lambda c: c.opened_at,
    )
    if not post:
        return {"status": "immature"}

    exit_px: Decimal | None = None
    outcome = "time_exit"
    for bar in post:
        stop_hit = bar.high >= stop if is_short else bar.low <= stop
        target_hit = bar.low <= target_1 if is_short else bar.high >= target_1
        if stop_hit:
            exit_px = stop
            outcome = "stop"
            break
        if target_hit:
            exit_px = target_1
            outcome = "target_1"
            break
    if exit_px is None:
        if post[-1].closed_at < end_at - timedelta(hours=1):
            return {"status": "immature"}
        exit_px = post[-1].close
        outcome = "time_exit"

    gross_ret = ((ask - exit_px) / ask) if is_short else ((exit_px - ask) / ask)

    def _net_r(friction: Decimal) -> float:
        return float(((gross_ret - friction) / (gross_risk + friction)).quantize(D("0.0001")))

    net_r_24 = _net_r(FRICTION_24_BPS)
    net_r_50 = _net_r(FRICTION_50_BPS)
    return {
        "status": "measured",
        "outcome": outcome,
        "net_r_24bps": net_r_24,
        "net_r_50bps": net_r_50,
        "win_24bps": net_r_24 > 0.0,
        "win_50bps": net_r_50 > 0.0,
    }


def evaluate_entry_lift(
    finalist_comparisons: Sequence[Mapping[str, Any]],
    candles_by_symbol: Mapping[str, Sequence[Candle]],
    *,
    top10_boards: Sequence[Mapping[str, Any]] = (),
    slot_cap: int = 16,
    horizon_hours: float = 48.0,
    lane_filter: str | None = None,
) -> dict[str, Any]:
    """Evaluate Test 2 (Entry Lift): Flow ordering vs Legacy ordering on identical finalists & caps.

    Reports after-cost Net R at 24 bps and 50 bps, win rate broken out by route
    (`DIRECT_CORE`, `G2_FUTURES_HOLD`, `WATCHLIST_COIL`), and distinct early Top-10
    catches with >= 1.25R net T1 room at the first eligible ask.
    """
    norm_lane_filter = lane_filter.upper().strip() if lane_filter else None
    arms: dict[str, dict[str, Any]] = {}
    for arm_name, rank_key in (("legacy", "legacy_rank"), ("flow", "flow_rank")):
        by_route: dict[str, list[dict[str, Any]]] = defaultdict(list)
        all_measured: list[dict[str, Any]] = []
        early_125r_keys: set[str] = set()
        selected_count = 0

        for comp in finalist_comparisons:
            payload = comp.get("payload") if isinstance(comp.get("payload"), Mapping) else comp
            if not isinstance(payload, Mapping):
                continue
            eval_at = _parse_dt(payload.get("evaluated_at") or comp.get("recorded_at"))
            if eval_at is None:
                continue
            cands = payload.get("candidates")
            if not isinstance(cands, Sequence):
                continue

            # Group by lane so per-lane ranks (ON_RADAR vs WATCHLIST_COIL) never collide.
            by_lane: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
            for c in cands:
                if not isinstance(c, Mapping):
                    continue
                if not isinstance(c.get(rank_key), int) or int(c[rank_key]) <= 0:
                    continue
                raw_route = str(c.get("route") or c.get("lane") or "DIRECT_CORE").upper().strip()
                c_lane = str(
                    c.get("lane")
                    or ("WATCHLIST_COIL" if raw_route == "WATCHLIST_COIL" else "ON_RADAR")
                ).upper().strip()
                if norm_lane_filter is not None and c_lane != norm_lane_filter:
                    continue
                by_lane[c_lane].append(c)

            chosen: list[Mapping[str, Any]] = []
            for lane_cands in by_lane.values():
                lane_cands.sort(key=lambda c: int(c[rank_key]))
                chosen.extend(lane_cands[: max(1, slot_cap)])

            for c in chosen:
                selected_count += 1
                sym = str(c.get("symbol") or "").upper().strip()
                route = str(c.get("route") or c.get("lane") or "DIRECT_CORE").upper().strip()
                direction = str(c.get("direction") or "long").lower().strip()
                ask = _parse_dec(c.get("ask")) or _parse_dec(c.get("entry"))
                stop = _parse_dec(c.get("stop"))
                t1 = _parse_dec(c.get("target_1"))
                if ask is None or stop is None or t1 is None:
                    continue
                net_rr_24 = compute_ask_net_rr_t1(
                    ask=ask, stop=stop, target_1=t1, direction=direction, friction_rate=FRICTION_24_BPS
                )
                grade = grade_trade_from_first_ask(
                    ask=ask,
                    stop=stop,
                    target_1=t1,
                    direction=direction,
                    candles=candles_by_symbol.get(sym) or (),
                    entered_at=eval_at,
                    horizon_hours=horizon_hours,
                )
                if grade.get("status") == "measured":
                    rec = {
                        "symbol": sym,
                        "route": route,
                        "net_rr_t1_24bps": float(net_rr_24) if net_rr_24 is not None else None,
                        **grade,
                    }
                    all_measured.append(rec)
                    by_route[route].append(rec)

                if net_rr_24 is not None and net_rr_24 >= MIN_EARLY_CATCH_NET_RR and top10_boards:
                    arrival = _find_pre_board_top10_arrival(
                        sym, eval_at, top10_boards, horizon_hours=horizon_hours
                    )
                    if arrival is not None:
                        early_125r_keys.add(f"{sym}:{arrival['first_top10_at'][:13]}")

        def _agg(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
            n = len(rows)
            if n == 0:
                return {
                    "measured": 0,
                    "win_rate_24bps_pct": None,
                    "win_rate_50bps_pct": None,
                    "net_r_24bps": 0.0,
                    "net_r_50bps": 0.0,
                }
            w24 = sum(1 for r in rows if r["win_24bps"])
            w50 = sum(1 for r in rows if r["win_50bps"])
            return {
                "measured": n,
                "win_rate_24bps_pct": round(100.0 * w24 / n, 1),
                "win_rate_50bps_pct": round(100.0 * w50 / n, 1),
                "net_r_24bps": round(sum(float(r["net_r_24bps"]) for r in rows), 4),
                "net_r_50bps": round(sum(float(r["net_r_50bps"]) for r in rows), 4),
            }

        arms[arm_name] = {
            "selected": selected_count,
            **_agg(all_measured),
            "by_route": {rt: _agg(rows) for rt, rows in sorted(by_route.items())},
            "early_top10_catches_with_1_25r_room": len(early_125r_keys),
        }

    return {
        "slot_cap": slot_cap,
        "arms": arms,
        "delta_net_r_24bps": round(
            float(arms["flow"]["net_r_24bps"]) - float(arms["legacy"]["net_r_24bps"]), 4
        ),
        "delta_net_r_50bps": round(
            float(arms["flow"]["net_r_50bps"]) - float(arms["legacy"]["net_r_50bps"]), 4
        ),
        "delta_early_top10_1_25r": (
            int(arms["flow"]["early_top10_catches_with_1_25r_room"])
            - int(arms["legacy"]["early_top10_catches_with_1_25r_room"])
        ),
    }
