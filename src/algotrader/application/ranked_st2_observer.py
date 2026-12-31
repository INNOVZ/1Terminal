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
    BASE_COMPRESSION_CAP,
    BASE_RETURN_24H_CAP,
    BASE_RS6_FLOOR,
    BW055_UPTREND_MAX_BANDWIDTH,
    EXCLUDED_INDEX_SYMBOLS,
    HOUR,
    btc_closed_history,
    closed_window,
    evaluate_st2_ohlcv_prequal,
    is_non_crypto_pegged,
    observed_top10_symbols,
)
from algotrader.domain.st2_prequal import (
    EXCLUDED_INDEX_BASES as EXCLUDED_INDEX_BASES,
)
from algotrader.domain.st2_prequal import (
    NON_CRYPTO_PEGGED_BASES as NON_CRYPTO_PEGGED_BASES,
)

D = Decimal
POLICY_VERSION = "ranked-st2-observer-v2"
ARMS = ("rotation", "rs6")
CHALLENGER_ARM = "rs6_bw055"
BASE_V3_POLICY = "ranked-st2-base-v3"
BASE_V3_ARMS = ("base_v3_ranked", "base_v3_rotation")
ALL_ARMS = ("rotation", "rs6", "rs6_bw055")
STOP_ATR_MULT = D("2.5")
STOP_MIN_PCT = D("0.04")
STOP_MAX_PCT = D("0.08")
TARGET_R_MULTIPLE = D("1.5")
HORIZON_HOURS = 24
ROUND_TRIP_COST_RATE = D("0.0024")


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
    quote: Quote | None,
    derivatives: DerivativesSnapshot | None,
    decision: datetime,
    core_lane: str | None,
    *,
    allow_macro_uptrend_bw_cap: Decimal | None = None,
    base_v3: bool = False,
    rising_btc: bool = False,
) -> tuple[Leader | None, str]:
    prequal, prequal_reason = evaluate_st2_ohlcv_prequal(
        hourly,
        four_hour,
        btc,
        check_turnover=False,
        return_24h_cap=D("0.095") if base_v3 else BASE_RETURN_24H_CAP,
        rs6_floor=D("1") if base_v3 and rising_btc else BASE_RS6_FLOOR,
        compression_cap=D("0.25") if base_v3 else BASE_COMPRESSION_CAP,
        allow_macro_uptrend_bw_cap=allow_macro_uptrend_bw_cap,
        quote_volume_24h=quote.quote_volume_24h if quote is not None else None,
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
    if (
        quote is None
        or not quote.is_valid_book
        or quote.price_change_pct_24h is None
        or not quote.price_change_pct_24h.is_finite()
        or not quote.is_fresh_at(decision, max_age_seconds=60, max_future_seconds=0)
    ):
        return None, "quote_missing_or_stale"
    if quote.quote_volume_24h < 500_000 or quote.spread_bps > 25:
        return None, "liquidity_or_spread"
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
    ), ("eligible_bw055_uptrend" if prequal_reason == "ohlcv_eligible_bw055_uptrend" else "eligible")


def _format_alert(pick: Leader, *, pool_size: int) -> dict[str, object]:
    risk = pick.ask_at_observation - pick.structural_stop
    modeled_net_rr = (
        ((pick.target_1_5r - pick.ask_at_observation - (ROUND_TRIP_COST_RATE * pick.ask_at_observation)) / risk)
        .quantize(D("0.01"))
        if risk > 0 and pick.ask_at_observation > 0
        else D("0.00")
    )
    return {
        "symbol": pick.symbol,
        "core_lane_in_scan": pick.core_lane,
        "pool_size": pool_size,
        "rs6_pp": str(pick.rs6),
        "delta_rs6_3h_pp": str(pick.delta_rs6),
        "return_6h_pct": str(pick.return_6h),
        "turnover_acceleration": str(pick.turnover_acceleration),
        "absolute_momentum": "positive" if pick.return_6h > 0 else "relative_only",
        "frozen_24h_ceiling": str(pick.trigger),
        "ask_at_observation": str(pick.ask_at_observation),
        "atr_1h": str(pick.atr_1h),
        "stop_distance_pct": str((pick.stop_distance_pct * D("100")).quantize(D("0.01"))),
        "structural_stop": str(pick.structural_stop),
        "target_1_5r": str(pick.target_1_5r),
        "modeled_net_rr_at_ask": str(modeled_net_rr),
        "horizon_hours": HORIZON_HOURS,
        "state": "observed_24h_momentum_bracket",
    }


class RankedST2Observer:
    """Sequential batch state. Each UTC 8h slot shares one selection instant across baseline arms,
    plus an isolated shadow challenger arm (`rs6_bw055`) over fresh archived asks."""

    def __init__(self, *, base_v3_enabled: bool = False) -> None:
        self.base_v3_enabled = base_v3_enabled
        self._used_slot_v3: int | None = None
        self._seen_v3: dict[str, dict[str, datetime]] = {arm: {} for arm in BASE_V3_ARMS}
        self._last_decision: datetime | None = None
        self._used_slot: int | None = None
        self._used_slot_bw055: int | None = None
        self._seen: dict[str, dict[str, datetime]] = {arm: {} for arm in ARMS}
        self._seen_bw055: dict[str, datetime] = {}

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
            "network_requests": 0, "performance_claims_permitted": False,
            "alerts": {}, "challenger_alerts": {},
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
        btc_ret_6h = btc[-1].close / btc[-7].close - 1
        rising_btc = btc_ret_6h >= D("0.01")
        report["btc_ret_6h_pct"] = str(btc_ret_6h * 100)
        top10 = observed_top10_symbols(list(quotes.values()), excluded_symbols=non_crypto_symbols)
        core = {str(o["symbol"]): str(o.get("publication_lane", "ON_RADAR")) for o in record.opportunities
                if o.get("direction") == "long" and o.get("symbol")}
        reasons: Counter[str] = Counter()
        decisions: dict[str, str] = {}
        pool: list[Leader] = []
        wide_pool: list[Leader] = []
        v3_pool: list[Leader] = []
        v3_decisions: dict[str, str] = {}
        for sym in sorted(selected - EXCLUDED_INDEX_SYMBOLS):
            if sym in non_crypto_symbols or _is_non_crypto_pegged(sym):
                decisions[sym] = "non_crypto_pegged_asset"
                continue
            q = quotes.get(sym)
            if sym in top10:
                decisions[sym] = "already_top10"
                continue
            if not sym.endswith("USDT"):
                decisions[sym] = "liquidity_or_spread"
                continue
            h1_win = _closed_window(history.get((sym, "1h"), ()), at, HOUR, required=169, limit=169)
            h4_win = _closed_window(history.get((sym, "4h"), ()), at, 4 * HOUR, required=50, limit=240)
            leader, reason = _leader(
                sym, h1_win, h4_win, btc, q, derivatives.get(sym), decision, core.get(sym),
            )
            decisions[sym] = reason
            if leader is not None:
                pool.append(leader)
                wide_pool.append(leader)
            elif reason == "compression_missing":
                wide_leader, _ = _leader(
                    sym, h1_win, h4_win, btc, q, derivatives.get(sym), decision, core.get(sym),
                    allow_macro_uptrend_bw_cap=BW055_UPTREND_MAX_BANDWIDTH,
                )
                if wide_leader is not None:
                    wide_pool.append(wide_leader)
            if self.base_v3_enabled:
                # The Base-v3 OHLCV changes only relax these gates. A v2 pass
                # already has the same bracket and derivatives verification.
                if leader is not None:
                    v3_pool.append(leader)
                elif reason in {"outside_return_band", "compression_missing"} or (
                    rising_btc and reason == "rs6_or_ema20_not_persistent"
                ):
                    v3_leader, v3_reason = _leader(
                        sym, h1_win, h4_win, btc, q, derivatives.get(sym), decision, core.get(sym),
                        base_v3=True, rising_btc=rising_btc,
                    )
                    v3_decisions[sym] = v3_reason
                    if v3_leader is not None:
                        v3_pool.append(v3_leader)
        base_v3_report: dict[str, object] = {}
        if self.base_v3_enabled:
            base_v3_report = {
                "policy": BASE_V3_POLICY,
                "eligible_count": len(v3_pool),
                "symbol_overrides": {
                    sym: reason for sym, reason in v3_decisions.items() if decisions[sym] != reason
                },
                "status": "btc_cascade" if is_btc_cascade else "no_eligible_candidates",
                "alerts": {},
            }
            report["base_v3"] = base_v3_report
        reasons.update(decisions.values())
        report.update(
            status="observed",
            selected_count=len(selected),
            eligible_count=len(pool),
            bw055_eligible_count=len(wide_pool),
            eligibility_counts=dict(reasons),
            symbol_decisions=decisions,
            observed_top10=sorted(top10),
        )
        if is_btc_cascade:
            return {**report, "status": "observed_btc_cascade_withheld"}

        alerts: dict[str, object] = {}
        if pool and self._used_slot != slot:
            self._used_slot = slot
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
                alerts[arm] = _format_alert(pick, pool_size=len(available))

        challenger_alerts: dict[str, object] = {}
        if wide_pool and self._used_slot_bw055 != slot:
            self._used_slot_bw055 = slot
            self._seen_bw055 = {
                sym: prior
                for sym, prior in self._seen_bw055.items()
                if decision - prior < timedelta(hours=48)
            }
            wide_available = [row for row in wide_pool if row.symbol not in self._seen_bw055]
            if wide_available:
                wide_pick = min(wide_available, key=lambda r: (-r.rs6, r.symbol))
                self._seen_bw055[wide_pick.symbol] = decision
                challenger_alerts[CHALLENGER_ARM] = _format_alert(wide_pick, pool_size=len(wide_available))

        if self.base_v3_enabled and v3_pool:
            base_v3_report.update(self._select_base_v3(v3_pool, decision, slot, rising_btc))

        return {**report, "alerts": alerts, "challenger_alerts": challenger_alerts}

    def _select_base_v3(
        self, pool: list[Leader], decision: datetime, slot: int, rising_btc: bool,
    ) -> dict[str, object]:
        if slot == self._used_slot_v3:
            return {"status": "slot_consumed"}
        # Both rankers receive the same candidates after cooldown. A symbol
        # picked by either control is excluded from both pools for 48 hours.
        for arm in BASE_V3_ARMS:
            seen = {
                symbol: at for symbol, at in self._seen_v3[arm].items()
                if decision - at < timedelta(hours=48)
            }
            self._seen_v3[arm] = seen
        unavailable = self._seen_v3[BASE_V3_ARMS[0]].keys() | self._seen_v3[BASE_V3_ARMS[1]].keys()
        available = [row for row in pool if row.symbol not in unavailable]
        if not available:
            return {"status": "cooldown", "available_count": 0}
        ranked, rotation = BASE_V3_ARMS
        picks = {
            ranked: min(available, key=lambda row: (
                -(row.return_6h + 2 * (1 + row.turnover_acceleration).ln() if rising_btc else row.rs6),
                row.symbol,
            )),
            rotation: min(available, key=lambda row: hashlib.sha256(
                f"{slot}:{row.symbol}".encode(),
            ).hexdigest()),
        }
        self._used_slot_v3 = slot
        for arm, pick in picks.items():
            self._seen_v3[arm][pick.symbol] = decision
        return {
            "status": "paired",
            "available_count": len(available),
            "alerts": {arm: _format_alert(pick, pool_size=len(available)) for arm, pick in picks.items()},
        }
