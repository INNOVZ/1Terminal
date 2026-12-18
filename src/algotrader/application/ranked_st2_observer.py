"""Private, offline ST2 ranking over completed scan tapes."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from algotrader.application.crypto_screener import _btc_cascade_context
from algotrader.domain.indicators import atr
from algotrader.domain.models import (
    AssetClass,
    Candle,
    DerivativesSnapshot,
    Instrument,
    Quote,
    Venue,
)
from algotrader.domain.scan_observations import ScanRecord
from algotrader.domain.st2_prequal import (
    EXCLUDED_INDEX_BASES as EXCLUDED_INDEX_BASES,
)
from algotrader.domain.st2_prequal import (
    EXCLUDED_INDEX_SYMBOLS,
    HOUR,
    btc_closed_history,
    closed_window,
    evaluate_st2_ohlcv_prequal,
    is_non_crypto_pegged,
    observed_top10_symbols,
)
from algotrader.domain.st2_prequal import (
    NON_CRYPTO_PEGGED_BASES as NON_CRYPTO_PEGGED_BASES,
)

D = Decimal
POLICY_VERSION = "ranked-st2-observer-v2"
ARMS = ("rotation", "rs6")
STOP_ATR_MULT = D("2.5")
STOP_MIN_PCT = D("0.04")
STOP_MAX_PCT = D("0.08")
TARGET_R_MULTIPLE = D("1.5")
HORIZON_HOURS = 24


@dataclass(frozen=True)
class Leader:
    symbol: str
    rs6: Decimal
    delta_rs6: Decimal
    turnover_acceleration: Decimal
    return_6h: Decimal
    trigger: Decimal
    ask_at_observation: Decimal
    atr_1h: Decimal
    stop_distance_pct: Decimal
    structural_stop: Decimal
    target_1_5r: Decimal
    core_lane: str | None


_is_non_crypto_pegged = is_non_crypto_pegged
_btc_closed_history = btc_closed_history
_closed_window = closed_window


def _leader(
    symbol: str,
    hourly: list[Candle],
    four_hour: list[Candle],
    btc: list[Candle],
    quote: Quote,
    derivatives: DerivativesSnapshot | None,
    decision: datetime,
    core_lane: str | None,
) -> tuple[Leader | None, str]:
    prequal, prequal_reason = evaluate_st2_ohlcv_prequal(
        hourly, four_hour, btc, check_turnover=False,
    )
    if prequal is None:
        return None, prequal_reason
    rs0, delta_rs6, return_6h = prequal
    if derivatives is None or not derivatives.is_fresh_at(decision) or any(
        timestamp is not None and (timestamp.tzinfo is None or timestamp > decision)
        for timestamp in (derivatives.component_observed_at or {}).values()
    ):
        return None, "derivatives_missing_or_stale"
    funding = derivatives.funding_rate
    oi1, oi4 = derivatives.open_interest_change_1h, derivatives.open_interest_change_4h
    if funding is None or oi1 is None or oi4 is None or not all(x.is_finite() for x in (funding, oi1, oi4)):
        return None, "derivatives_components_missing"
    if funding > D("0.0002"):
        return None, "crowded_funding"
    if oi1 < D("-0.02") or oi4 < D("-0.01"):
        return None, "oi_unwinding"
    turnover = [c.quote_volume for c in hourly[-24:]]
    if not all(v.is_finite() and v >= 0 for v in turnover) or sum(turnover[:18]) <= 0:
        return None, "turnover_baseline_unavailable"
    atr_series = atr(hourly[-60:], 14)
    atr_1h = atr_series[-1] if atr_series else D("0")
    entry = quote.ask
    raw_stop_pct = (STOP_ATR_MULT * atr_1h / entry) if entry > 0 and atr_1h > 0 else D("0.05")
    stop_pct = min(STOP_MAX_PCT, max(STOP_MIN_PCT, raw_stop_pct))
    structural_stop = entry * (D("1") - stop_pct)
    target_1_5r = entry * (D("1") + TARGET_R_MULTIPLE * stop_pct)
    return Leader(
        symbol, rs0, delta_rs6, sum(turnover[18:], D("0")) * 3 / sum(turnover[:18], D("0")),
        return_6h,
        max(c.high for c in hourly[-24:]), entry, atr_1h, stop_pct, structural_stop, target_1_5r, core_lane,
    ), "eligible"


class RankedST2Observer:
    """Sequential batch state. Each UTC 8h slot shares one selection instant across arms."""

    def __init__(self) -> None:
        self._last_decision: datetime | None = None
        self._used_slot: int | None = None
        self._seen: dict[str, dict[str, datetime]] = {arm: {} for arm in ARMS}

    def observe(self, record: ScanRecord) -> dict[str, object]:
        at, decision = record.started_at, record.completed_at
        if at.tzinfo is None or decision.tzinfo is None or not at <= decision <= at + timedelta(minutes=8):
            raise ValueError("scan requires ordered timestamps within the observation window")
        if self._last_decision is not None and decision <= self._last_decision:
            raise ValueError("scans must be supplied in strictly increasing completion order")
        self._last_decision = decision
        at, decision = at.astimezone(UTC), decision.astimezone(UTC)
        slot = int(decision.timestamp()) // (8 * 3600)
        report: dict[str, object] = {
            "policy": POLICY_VERSION, "scan_id": record.scan_id,
            "decision_at": decision.isoformat(), "slot": slot, "publication_enabled": False,
            "network_requests": 0, "performance_claims_permitted": False, "alerts": {},
        }
        if record.status != "complete":
            return {**report, "status": "incomplete_capture"}

        selected = {str(e["symbol"]) for e in record.decisions if e.get("stage") == "selection"
                    and e.get("reason") == "selected" and e.get("symbol")}
        quotes: dict[str, Quote] = {}
        history: dict[tuple[str, str], Sequence[Candle]] = {}
        derivatives: dict[str, DerivativesSnapshot] = {}
        non_crypto_symbols: set[str] = set()
        for call in record.inputs:
            if call.error:
                continue
            if call.method == "instruments" and isinstance(call.result, (list, tuple)):
                for item in call.result:
                    if (
                        isinstance(item, Instrument)
                        and item.id.venue is Venue.BINANCE_USDM
                        and (not item.trading or item.asset_class is not AssetClass.CRYPTO)
                    ):
                        non_crypto_symbols.add(item.id.symbol)
            if call.method == "quotes" and isinstance(call.result, (list, tuple)):
                for q in call.result:
                    if isinstance(q, Quote) and q.instrument_id.venue is Venue.BINANCE_USDM:
                        old = quotes.get(q.instrument_id.symbol)
                        if q.observed_at.tzinfo is not None and q.observed_at <= decision and (
                            old is None or old.observed_at <= q.observed_at
                        ):
                            quotes[q.instrument_id.symbol] = q
            inst = call.arguments.get("instrument")
            if not isinstance(inst, Instrument) or inst.id.venue is not Venue.BINANCE_USDM:
                continue
            sym = inst.id.symbol
            if call.method == "candles" and isinstance(call.result, (list, tuple)):
                key = (sym, str(call.arguments.get("interval")))
                if len(call.result) > len(history.get(key, ())):
                    history[key] = call.result
            if call.method == "derivatives_snapshot" and isinstance(call.result, DerivativesSnapshot):
                old_deriv = derivatives.get(sym)
                snapshot = call.result
                if snapshot.observed_at.tzinfo is not None and snapshot.observed_at <= decision and (
                    old_deriv is None or old_deriv.observed_at <= snapshot.observed_at
                ):
                    derivatives[sym] = snapshot

        btc = _btc_closed_history(history.get(("BTCUSDT", "1h"), ()), at)
        if not btc:
            return {**report, "status": "btc_closed_history_unavailable", "selected_count": len(selected)}
        btc_ret_1h, is_btc_cascade = _btc_cascade_context(btc)
        report["btc_cascade_active"] = is_btc_cascade
        report["btc_ret_1h_pct"] = str((btc_ret_1h * D("100")).quantize(D("0.01")))
        top10 = observed_top10_symbols(list(quotes.values()), excluded_symbols=non_crypto_symbols)
        core = {str(o["symbol"]): str(o.get("publication_lane", "ON_RADAR")) for o in record.opportunities
                if o.get("direction") == "long" and o.get("symbol")}
        reasons: Counter[str] = Counter()
        decisions: dict[str, str] = {}
        pool: list[Leader] = []
        for sym in sorted(selected - EXCLUDED_INDEX_SYMBOLS):
            if sym in non_crypto_symbols or _is_non_crypto_pegged(sym):
                decisions[sym] = "non_crypto_pegged_asset"
                continue
            q = quotes.get(sym)
            if sym in top10:
                decisions[sym] = "already_top10"
                continue
            if (
                q is None or not q.is_valid_book or q.price_change_pct_24h is None
                or not q.price_change_pct_24h.is_finite()
                or not q.is_fresh_at(decision, max_age_seconds=60, max_future_seconds=0)
            ):
                decisions[sym] = "quote_missing_or_stale"
                continue
            if not sym.endswith("USDT") or q.quote_volume_24h < 500_000 or q.spread_bps > 25:
                decisions[sym] = "liquidity_or_spread"
                continue
            leader, reason = _leader(
                sym, _closed_window(history.get((sym, "1h"), ()), at, HOUR, required=169, limit=169),
                _closed_window(history.get((sym, "4h"), ()), at, 4 * HOUR, required=50, limit=60),
                btc, q, derivatives.get(sym), decision, core.get(sym),
            )
            decisions[sym] = reason
            if leader is not None:
                pool.append(leader)
        reasons.update(decisions.values())
        report.update(status="observed", selected_count=len(selected), eligible_count=len(pool),
                      eligibility_counts=dict(reasons), symbol_decisions=decisions, observed_top10=sorted(top10))
        if is_btc_cascade:
            return {**report, "status": "observed_btc_cascade_withheld"}
        if not pool or self._used_slot == slot:
            return report
        self._used_slot = slot

        alerts: dict[str, object] = {}
        for arm, seen in self._seen.items():
            seen = {sym: prior for sym, prior in seen.items() if decision - prior < timedelta(hours=48)}
            self._seen[arm] = seen
            available = [row for row in pool if row.symbol not in seen]
            if not available:
                continue
            if arm == "rotation":
                pick = min(available, key=lambda r: hashlib.sha256(f"{slot}:{r.symbol}".encode()).hexdigest())
            else:
                pick = min(available, key=lambda r: (-r.rs6, r.symbol))
            seen[pick.symbol] = decision
            alerts[arm] = {
                "symbol": pick.symbol, "core_lane_in_scan": pick.core_lane, "pool_size": len(available),
                "rs6_pp": str(pick.rs6), "delta_rs6_3h_pp": str(pick.delta_rs6),
                "return_6h_pct": str(pick.return_6h), "turnover_acceleration": str(pick.turnover_acceleration),
                "absolute_momentum": "positive" if pick.return_6h > 0 else "relative_only",
                "frozen_24h_ceiling": str(pick.trigger), "ask_at_observation": str(pick.ask_at_observation),
                "atr_1h": str(pick.atr_1h),
                "stop_distance_pct": str((pick.stop_distance_pct * D("100")).quantize(D("0.01"))),
                "structural_stop": str(pick.structural_stop),
                "target_1_5r": str(pick.target_1_5r),
                "horizon_hours": HORIZON_HOURS,
                "state": "observed_24h_momentum_bracket",
            }
        return {**report, "alerts": alerts}
