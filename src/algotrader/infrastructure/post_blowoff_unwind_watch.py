"""SQLite persistence for Shadow Post-Blow-Off Unwind (PBU) Watch episodes and cycles."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from algotrader.domain.models import Candle
from algotrader.domain.pbu_rebound import PbuReboundEvidence
from algotrader.domain.post_blowoff_unwind_watch import (
    POLICY_VERSION,
    PbuBreakdownObservation,
    PbuBreakdownTrigger,
    PbuEnrollmentDerivatives,
    PbuTrack,
    PbuWatchEpisode,
    PbuWatchState,
)
from algotrader.domain.scan_observations import decode_value, encode_value


class _SaveCancelledError(Exception):
    """Internal sentinel raised when a cancelled cycle aborts before SQLite commit."""


class PostBlowoffUnwindWatchStore:
    """Thread-safe SQLite store for shadow Post-Blow-Off Unwind watch episodes."""

    def __init__(self, path: Path, *, busy_timeout: float = 5.0) -> None:
        if path.is_symlink():
            raise ValueError("pbu watch database symlinks refused")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        resolved = path.parent.resolve() / path.name
        if any(
            Path(str(resolved) + suffix).is_symlink()
            for suffix in ("", "-wal", "-shm", "-journal")
        ):
            raise ValueError("pbu watch database symlinks refused")
        fd = os.open(resolved, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        self.path = resolved
        self._busy_timeout = max(0.1, float(busy_timeout))
        self._lock = threading.Lock()
        self._ensure_tables()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=self._busy_timeout)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _ensure_tables(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pbu_shadow_episodes (
                    episode_id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    base_asset TEXT NOT NULL,
                    state TEXT NOT NULL,
                    enrolled_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_pbu_symbol_state
                    ON pbu_shadow_episodes (symbol, state);
                CREATE INDEX IF NOT EXISTS idx_pbu_enrolled
                    ON pbu_shadow_episodes (enrolled_at DESC);
                CREATE INDEX IF NOT EXISTS idx_pbu_updated
                    ON pbu_shadow_episodes (updated_at DESC);
                UPDATE pbu_shadow_episodes
                SET state = 'invalidated'
                WHERE state = 'watching'
                  AND episode_id NOT IN (
                      SELECT episode_id
                      FROM (
                          SELECT episode_id,
                                 ROW_NUMBER() OVER (
                                     PARTITION BY symbol
                                     ORDER BY updated_at DESC, enrolled_at DESC, rowid DESC
                                 ) AS rn
                          FROM pbu_shadow_episodes
                          WHERE state = 'watching'
                      )
                      WHERE rn = 1
                  );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_pbu_one_active_symbol
                    ON pbu_shadow_episodes (symbol)
                    WHERE state = 'watching';
                CREATE TABLE IF NOT EXISTS pbu_shadow_cycles (
                    cycle_id TEXT PRIMARY KEY,
                    evaluated_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_pbu_cycles_eval
                    ON pbu_shadow_cycles (evaluated_at DESC);
                CREATE TABLE IF NOT EXISTS pbu_shadow_staging (
                    symbol TEXT PRIMARY KEY,
                    stage TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    first_staged_at TEXT NOT NULL,
                    last_staged_at TEXT NOT NULL,
                    cycles_staged INTEGER NOT NULL DEFAULT 1,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_pbu_staging_last
                    ON pbu_shadow_staging (last_staged_at DESC);
                """
            )

    @staticmethod
    def _serialize_episode(ep: PbuWatchEpisode) -> str:
        raw = {
            "episode_id": ep.episode_id,
            "symbol": ep.symbol,
            "base_asset": ep.base_asset,
            "state": ep.state.value,
            "enrolled_at": ep.enrolled_at.isoformat(),
            "expires_at": ep.expires_at.isoformat(),
            "updated_at": ep.updated_at.isoformat(),
            "entry_price": str(ep.entry_price),
            "stop_price": str(ep.stop_price),
            "target_price": str(ep.target_price),
            "atr_1h": str(ep.atr_1h),
            "risk_fraction": str(ep.risk_fraction),
            "range_48h_pct": str(ep.range_48h_pct),
            "drawdown_from_peak_pct": str(ep.drawdown_from_peak_pct),
            "pos_in_range_48h": str(ep.pos_in_range_48h),
            "quote_volume_24h": str(ep.quote_volume_24h),
            "latest_price": str(ep.latest_price),
            "track": ep.track.value,
            "peak_price": str(ep.peak_price),
            "hours_since_peak": ep.hours_since_peak,
            "pre_peak_pump_pct": str(ep.pre_peak_pump_pct),
            "net_pump_vs_72h_open_pct": (
                str(ep.net_pump_vs_72h_open_pct)
                if ep.net_pump_vs_72h_open_pct is not None
                else None
            ),
            "peak_vs_98h_high_ratio": (
                str(ep.peak_vs_98h_high_ratio)
                if ep.peak_vs_98h_high_ratio is not None
                else None
            ),
            "breakdown_rvol_12h": (
                str(ep.breakdown_rvol_12h) if ep.breakdown_rvol_12h is not None else None
            ),
            "volume_decay_ratio": (
                str(ep.volume_decay_ratio) if ep.volume_decay_ratio is not None else None
            ),
            "rsi_1h": str(ep.rsi_1h) if ep.rsi_1h is not None else None,
            "rsi_drop_from_peak_48h": (
                str(ep.rsi_drop_from_peak_48h) if ep.rsi_drop_from_peak_48h is not None else None
            ),
            "macd_hist_1h": str(ep.macd_hist_1h) if ep.macd_hist_1h is not None else None,
            "conviction_tier": ep.conviction_tier,
            "conviction_score_raw": ep.conviction_score_raw,
            "rel_ret_6h_vs_btc": (
                str(ep.rel_ret_6h_vs_btc) if ep.rel_ret_6h_vs_btc is not None else None
            ),
            "below_ema80": ep.below_ema80,
            "dist_below_1h_ema20_pct": (
                str(ep.dist_below_1h_ema20_pct) if ep.dist_below_1h_ema20_pct is not None else None
            ),
            "enrollment_market_breadth_24h_pct": (
                str(ep.enrollment_market_breadth_24h_pct)
                if ep.enrollment_market_breadth_24h_pct is not None
                else None
            ),
            "ema50_4h": str(ep.ema50_4h) if ep.ema50_4h is not None else None,
            "below_closed_4h_ema50": ep.below_closed_4h_ema50,
            "closed_4h_ema50_missing_reason": ep.closed_4h_ema50_missing_reason,
            "btc_ema20_1h": str(ep.btc_ema20_1h) if ep.btc_ema20_1h is not None else None,
            "btc_below_1h_ema20": ep.btc_below_1h_ema20,
            "btc_1h_ema20_missing_reason": ep.btc_1h_ema20_missing_reason,
            "rsi_1w": str(ep.rsi_1w) if ep.rsi_1w is not None else None,
            "rsi_1d": str(ep.rsi_1d) if ep.rsi_1d is not None else None,
            "rsi_1d_peak_7d": (
                str(ep.rsi_1d_peak_7d) if ep.rsi_1d_peak_7d is not None else None
            ),
            "mtf_rsi_gate_passed": ep.mtf_rsi_gate_passed,
            "mtf_rsi_missing_reason": ep.mtf_rsi_missing_reason,
            "entry_bid_price": (
                str(ep.entry_bid_price) if ep.entry_bid_price is not None else None
            ),
            "entry_spread_bps": (
                str(ep.entry_spread_bps) if ep.entry_spread_bps is not None else None
            ),
            "prior_staging_cycles": ep.prior_staging_cycles,
            "be_stop_armed": ep.be_stop_armed,
            "be_simulated_r": (
                str(ep.be_simulated_r) if ep.be_simulated_r is not None else None
            ),
            "partial_t1_armed": ep.partial_t1_armed,
            "partial_t1_be_simulated_r": (
                str(ep.partial_t1_be_simulated_r) if ep.partial_t1_be_simulated_r is not None else None
            ),
            "partial_t1_075r_armed": ep.partial_t1_075r_armed,
            "partial_t1_075r_be_simulated_r": (
                str(ep.partial_t1_075r_be_simulated_r)
                if ep.partial_t1_075r_be_simulated_r is not None
                else None
            ),
            "partial_t1_075r_trail_armed": ep.partial_t1_075r_trail_armed,
            "partial_t1_075r_trail_best_low": (
                str(ep.partial_t1_075r_trail_best_low)
                if ep.partial_t1_075r_trail_best_low is not None
                else None
            ),
            "partial_t1_075r_trail_stop_price": (
                str(ep.partial_t1_075r_trail_stop_price)
                if ep.partial_t1_075r_trail_stop_price is not None
                else None
            ),
            "partial_t1_075r_trail_simulated_r": (
                str(ep.partial_t1_075r_trail_simulated_r)
                if ep.partial_t1_075r_trail_simulated_r is not None
                else None
            ),
            "partial_t1_075r_t2_25r_armed": ep.partial_t1_075r_t2_25r_armed,
            "partial_t1_075r_t2_25r_be_simulated_r": (
                str(ep.partial_t1_075r_t2_25r_be_simulated_r)
                if ep.partial_t1_075r_t2_25r_be_simulated_r is not None
                else None
            ),
            "partial_t1_075r_t2_25r_state": ep.partial_t1_075r_t2_25r_state,
            "partial_t1_075r_t2_25r_resolved_at": (
                ep.partial_t1_075r_t2_25r_resolved_at.isoformat()
                if ep.partial_t1_075r_t2_25r_resolved_at is not None
                else None
            ),
            "current_return_pct": str(ep.current_return_pct),
            "peak_mfe_pct": str(ep.peak_mfe_pct),
            "worst_mae_pct": str(ep.worst_mae_pct),
            "resolved_at": ep.resolved_at.isoformat() if ep.resolved_at else None,
            "resolved_price_as_of": ep.resolved_price_as_of.isoformat() if ep.resolved_price_as_of else None,
            "resolved_price": str(ep.resolved_price) if ep.resolved_price is not None else None,
            "resolved_return_pct": (
                str(ep.resolved_return_pct) if ep.resolved_return_pct is not None else None
            ),
            "realized_r": str(ep.realized_r) if ep.realized_r is not None else None,
            "resolution_reason": ep.resolution_reason,
            "coverage_complete": ep.coverage_complete,
            "coverage_gap_reason": ep.coverage_gap_reason,
            "evaluation_count": ep.evaluation_count,
            "policy_version": ep.policy_version,
            "breakdown_trigger": ep.breakdown_trigger.as_dict() if ep.breakdown_trigger else None,
            "breakdown_observation": ep.breakdown_observation.as_dict() if ep.breakdown_observation else None,
            "entry_minute_bars": encode_value(ep.entry_minute_bars) if ep.entry_minute_bars else None,
            "minute_expiry_pending": ep.minute_expiry_pending,
            "htf_pump_14d_pct": str(ep.htf_pump_14d_pct) if ep.htf_pump_14d_pct is not None else None,
            "htf_dd_14d_pct": str(ep.htf_dd_14d_pct) if ep.htf_dd_14d_pct is not None else None,
            "htf_pos_14d": str(ep.htf_pos_14d) if ep.htf_pos_14d is not None else None,
            "enrollment_derivatives": (
                ep.enrollment_derivatives.as_dict()
                if ep.enrollment_derivatives is not None
                else None
            ),
            "admission_policy_id": ep.admission_policy_id,
        }
        if ep.rebound_evidence is not None:
            evidence = ep.rebound_evidence
            raw["rebound_evidence"] = {
                "version": evidence.version,
                "relative_pp": str(evidence.relative_pp) if evidence.relative_pp is not None else None,
                "taker_buy_sell_ratio": (
                    str(evidence.taker_buy_sell_ratio) if evidence.taker_buy_sell_ratio is not None else None
                ),
                "signal_bar_closed_at": (
                    evidence.signal_bar_closed_at.isoformat() if evidence.signal_bar_closed_at else None
                ),
            }
            raw["outcome_measurement_version"] = ep.outcome_measurement_version
        return json.dumps(raw, sort_keys=True, allow_nan=False)

    @staticmethod
    def _deserialize_episode(payload: str) -> PbuWatchEpisode:
        d = json.loads(payload)
        evidence = d.get("rebound_evidence")
        rebound = (
            PbuReboundEvidence(
                evidence["version"],
                Decimal(evidence["relative_pp"]) if evidence["relative_pp"] is not None else None,
                Decimal(evidence["taker_buy_sell_ratio"]) if evidence["taker_buy_sell_ratio"] is not None else None,
                datetime.fromisoformat(evidence["signal_bar_closed_at"]) if evidence["signal_bar_closed_at"] else None,
            )
            if evidence is not None else None
        )
        return PbuWatchEpisode(
            episode_id=str(d["episode_id"]),
            symbol=str(d["symbol"]),
            base_asset=str(d["base_asset"]),
            state=PbuWatchState(str(d["state"])),
            enrolled_at=datetime.fromisoformat(d["enrolled_at"]).astimezone(UTC),
            expires_at=datetime.fromisoformat(d["expires_at"]).astimezone(UTC),
            updated_at=datetime.fromisoformat(d["updated_at"]).astimezone(UTC),
            entry_price=Decimal(str(d["entry_price"])),
            stop_price=Decimal(str(d["stop_price"])),
            target_price=Decimal(str(d["target_price"])),
            atr_1h=Decimal(str(d["atr_1h"])),
            risk_fraction=Decimal(str(d["risk_fraction"])),
            range_48h_pct=Decimal(str(d["range_48h_pct"])),
            drawdown_from_peak_pct=Decimal(str(d["drawdown_from_peak_pct"])),
            pos_in_range_48h=Decimal(str(d["pos_in_range_48h"])),
            quote_volume_24h=Decimal(str(d["quote_volume_24h"])),
            latest_price=Decimal(str(d["latest_price"])),
            track=PbuTrack(str(d.get("track", PbuTrack.PBU_V6_HIGHVOL40.value))),
            peak_price=Decimal(str(d.get("peak_price", "0"))),
            hours_since_peak=int(d.get("hours_since_peak", 0)),
            pre_peak_pump_pct=Decimal(str(d.get("pre_peak_pump_pct", "0"))),
            net_pump_vs_72h_open_pct=(
                Decimal(str(d["net_pump_vs_72h_open_pct"]))
                if d.get("net_pump_vs_72h_open_pct") is not None
                else None
            ),
            peak_vs_98h_high_ratio=(
                Decimal(str(d["peak_vs_98h_high_ratio"]))
                if d.get("peak_vs_98h_high_ratio") is not None
                else None
            ),
            breakdown_rvol_12h=(
                Decimal(str(d["breakdown_rvol_12h"]))
                if d.get("breakdown_rvol_12h") is not None
                else None
            ),
            volume_decay_ratio=(
                Decimal(str(d["volume_decay_ratio"]))
                if d.get("volume_decay_ratio") is not None
                else None
            ),
            rsi_1h=Decimal(str(d["rsi_1h"])) if d.get("rsi_1h") is not None else None,
            rsi_drop_from_peak_48h=(
                Decimal(str(d["rsi_drop_from_peak_48h"]))
                if d.get("rsi_drop_from_peak_48h") is not None
                else None
            ),
            macd_hist_1h=(
                Decimal(str(d["macd_hist_1h"])) if d.get("macd_hist_1h") is not None else None
            ),
            conviction_tier=str(d.get("conviction_tier", "tier_b")),
            conviction_score_raw=(
                int(d["conviction_score_raw"]) if d.get("conviction_score_raw") is not None else None
            ),
            rel_ret_6h_vs_btc=(
                Decimal(str(d["rel_ret_6h_vs_btc"]))
                if d.get("rel_ret_6h_vs_btc") is not None
                else None
            ),
            below_ema80=bool(d["below_ema80"]) if d.get("below_ema80") is not None else None,
            dist_below_1h_ema20_pct=(
                Decimal(str(d["dist_below_1h_ema20_pct"]))
                if d.get("dist_below_1h_ema20_pct") is not None
                else None
            ),
            enrollment_market_breadth_24h_pct=(
                Decimal(str(d["enrollment_market_breadth_24h_pct"]))
                if d.get("enrollment_market_breadth_24h_pct") is not None
                else None
            ),
            ema50_4h=(Decimal(str(d["ema50_4h"])) if d.get("ema50_4h") is not None else None),
            below_closed_4h_ema50=(
                bool(d["below_closed_4h_ema50"])
                if d.get("below_closed_4h_ema50") is not None
                else None
            ),
            closed_4h_ema50_missing_reason=(
                str(d["closed_4h_ema50_missing_reason"])
                if d.get("closed_4h_ema50_missing_reason") is not None
                else None
            ),
            btc_ema20_1h=(
                Decimal(str(d["btc_ema20_1h"])) if d.get("btc_ema20_1h") is not None else None
            ),
            btc_below_1h_ema20=(
                bool(d["btc_below_1h_ema20"]) if d.get("btc_below_1h_ema20") is not None else None
            ),
            btc_1h_ema20_missing_reason=(
                str(d["btc_1h_ema20_missing_reason"])
                if d.get("btc_1h_ema20_missing_reason") is not None
                else None
            ),
            rsi_1w=Decimal(str(d["rsi_1w"])) if d.get("rsi_1w") is not None else None,
            rsi_1d=Decimal(str(d["rsi_1d"])) if d.get("rsi_1d") is not None else None,
            rsi_1d_peak_7d=(
                Decimal(str(d["rsi_1d_peak_7d"])) if d.get("rsi_1d_peak_7d") is not None else None
            ),
            mtf_rsi_gate_passed=(
                bool(d["mtf_rsi_gate_passed"])
                if d.get("mtf_rsi_gate_passed") is not None
                else None
            ),
            mtf_rsi_missing_reason=(
                str(d["mtf_rsi_missing_reason"])
                if d.get("mtf_rsi_missing_reason") is not None
                else None
            ),
            entry_bid_price=(
                Decimal(str(d["entry_bid_price"])) if d.get("entry_bid_price") is not None else None
            ),
            entry_spread_bps=(
                Decimal(str(d["entry_spread_bps"]))
                if d.get("entry_spread_bps") is not None
                else None
            ),
            prior_staging_cycles=int(d.get("prior_staging_cycles", 0)),
            be_stop_armed=bool(d.get("be_stop_armed", False)),
            be_simulated_r=(
                Decimal(str(d["be_simulated_r"])) if d.get("be_simulated_r") is not None else None
            ),
            partial_t1_armed=bool(d.get("partial_t1_armed", False)),
            partial_t1_be_simulated_r=(
                Decimal(str(d["partial_t1_be_simulated_r"]))
                if d.get("partial_t1_be_simulated_r") is not None
                else None
            ),
            partial_t1_075r_armed=bool(d.get("partial_t1_075r_armed", False)),
            partial_t1_075r_be_simulated_r=(
                Decimal(str(d["partial_t1_075r_be_simulated_r"]))
                if d.get("partial_t1_075r_be_simulated_r") is not None
                else None
            ),
            partial_t1_075r_trail_armed=bool(d.get("partial_t1_075r_trail_armed", False)),
            partial_t1_075r_trail_best_low=(
                Decimal(str(d["partial_t1_075r_trail_best_low"]))
                if d.get("partial_t1_075r_trail_best_low") is not None
                else None
            ),
            partial_t1_075r_trail_stop_price=(
                Decimal(str(d["partial_t1_075r_trail_stop_price"]))
                if d.get("partial_t1_075r_trail_stop_price") is not None
                else None
            ),
            partial_t1_075r_trail_simulated_r=(
                Decimal(str(d["partial_t1_075r_trail_simulated_r"]))
                if d.get("partial_t1_075r_trail_simulated_r") is not None
                else None
            ),
            partial_t1_075r_t2_25r_armed=bool(d.get("partial_t1_075r_t2_25r_armed", False)),
            partial_t1_075r_t2_25r_be_simulated_r=(
                Decimal(str(d["partial_t1_075r_t2_25r_be_simulated_r"]))
                if d.get("partial_t1_075r_t2_25r_be_simulated_r") is not None
                else None
            ),
            partial_t1_075r_t2_25r_state=(
                str(d["partial_t1_075r_t2_25r_state"])
                if d.get("partial_t1_075r_t2_25r_state") is not None
                else None
            ),
            partial_t1_075r_t2_25r_resolved_at=(
                datetime.fromisoformat(d["partial_t1_075r_t2_25r_resolved_at"]).astimezone(UTC)
                if d.get("partial_t1_075r_t2_25r_resolved_at")
                else None
            ),
            current_return_pct=Decimal(str(d.get("current_return_pct", "0"))),
            peak_mfe_pct=Decimal(str(d.get("peak_mfe_pct", "0"))),
            worst_mae_pct=Decimal(str(d.get("worst_mae_pct", "0"))),
            resolved_at=(
                datetime.fromisoformat(d["resolved_at"]).astimezone(UTC)
                if d.get("resolved_at")
                else None
            ),
            resolved_price=(
                Decimal(str(d["resolved_price"])) if d.get("resolved_price") is not None else None
            ),
            resolved_price_as_of=(
                datetime.fromisoformat(d["resolved_price_as_of"]).astimezone(UTC)
                if d.get("resolved_price_as_of") else None
            ),
            resolved_return_pct=(
                Decimal(str(d["resolved_return_pct"]))
                if d.get("resolved_return_pct") is not None
                else None
            ),
            realized_r=Decimal(str(d["realized_r"])) if d.get("realized_r") is not None else None,
            resolution_reason=d.get("resolution_reason"),
            coverage_complete=bool(d.get("coverage_complete", True)),
            coverage_gap_reason=d.get("coverage_gap_reason"),
            evaluation_count=int(d.get("evaluation_count", 1)),
            policy_version=str(d.get("policy_version", POLICY_VERSION)),
            breakdown_trigger=(
                PbuBreakdownTrigger.from_dict(d["breakdown_trigger"])
                if d.get("breakdown_trigger") is not None else None
            ),
            breakdown_observation=(
                PbuBreakdownObservation.from_dict(d["breakdown_observation"])
                if d.get("breakdown_observation") is not None else None
            ),
            entry_minute_bars=tuple(
                bar for bar in (decode_value(d["entry_minute_bars"]) if d.get("entry_minute_bars") else ())
                if isinstance(bar, Candle)
            ),
            minute_expiry_pending=bool(d.get("minute_expiry_pending", False)),
            rebound_evidence=rebound,
            outcome_measurement_version=d.get("outcome_measurement_version"),
            htf_pump_14d_pct=(
                Decimal(str(d["htf_pump_14d_pct"])) if d.get("htf_pump_14d_pct") is not None else None
            ),
            htf_dd_14d_pct=(
                Decimal(str(d["htf_dd_14d_pct"])) if d.get("htf_dd_14d_pct") is not None else None
            ),
            htf_pos_14d=(
                Decimal(str(d["htf_pos_14d"])) if d.get("htf_pos_14d") is not None else None
            ),
            enrollment_derivatives=(
                PbuEnrollmentDerivatives.from_dict(d["enrollment_derivatives"])
                if isinstance(d.get("enrollment_derivatives"), dict)
                else None
            ),
            admission_policy_id=(
                str(d["admission_policy_id"])
                if d.get("admission_policy_id") is not None
                else None
            ),
        )

    @classmethod
    def read_research_window(
        cls, path: Path, *, start: datetime, end: datetime,
    ) -> list[PbuWatchEpisode]:
        """Read a single SQLite snapshot of the retained ledger, without initializing the store."""
        if start.utcoffset() is None or end.utcoffset() is None:
            raise ValueError("research window must use timezone-aware timestamps")
        start, end = start.astimezone(UTC), end.astimezone(UTC)
        if start >= end:
            raise ValueError("research window must have a positive duration")
        # The read limit guards against accidental use of an unrelated or unbounded ledger.
        limit = 4096
        with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as conn:
            rows = conn.execute(
                """
                SELECT payload, state FROM pbu_shadow_episodes
                WHERE enrolled_at >= ? AND enrolled_at < ?
                ORDER BY enrolled_at, episode_id LIMIT ?
                """,
                (start.isoformat(), end.isoformat(), limit + 1),
            ).fetchall()
        if len(rows) > limit:
            raise ValueError("research window exceeds the retained-ledger read limit")
        episodes = []
        for payload, state in rows:
            episode = cls._deserialize_episode(payload)
            if episode.state.value != state:
                raise ValueError(f"inconsistent PBU episode state: {episode.episode_id}")
            episodes.append(episode)
        return episodes

    def _read_active_episodes(self, conn: sqlite3.Connection) -> list[PbuWatchEpisode]:
        rows = conn.execute(
            "SELECT payload FROM pbu_shadow_episodes WHERE state = ? ORDER BY updated_at DESC",
            (PbuWatchState.WATCHING.value,),
        ).fetchall()
        return [self._deserialize_episode(row["payload"]) for row in rows]

    def _read_recent_episodes(self, conn: sqlite3.Connection, limit: int) -> list[PbuWatchEpisode]:
        rows = conn.execute(
            "SELECT payload FROM pbu_shadow_episodes ORDER BY updated_at DESC LIMIT ?",
            (max(1, limit),),
        ).fetchall()
        return [self._deserialize_episode(row["payload"]) for row in rows]

    @staticmethod
    def _read_latest_cycle(conn: sqlite3.Connection) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT payload FROM pbu_shadow_cycles ORDER BY evaluated_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return json.loads(row["payload"])  # type: ignore[no-any-return]

    @staticmethod
    def _read_recent_staging_records(
        conn: sqlite3.Connection,
        *,
        now: datetime | None = None,
        max_age_hours: int = 24,
    ) -> dict[str, dict[str, Any]]:
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        rows = conn.execute(
            """
            SELECT symbol, stage, reason, first_staged_at, last_staged_at, cycles_staged, payload
            FROM pbu_shadow_staging
            ORDER BY last_staged_at DESC
            """
        ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        max_age_s = max(1, max_age_hours) * 3600.0
        for row in rows:
            last_dt = datetime.fromisoformat(str(row["last_staged_at"])).astimezone(UTC)
            age_s = (ref_now - last_dt).total_seconds()
            if 0.0 <= age_s <= max_age_s:
                out[str(row["symbol"])] = {
                    "symbol": str(row["symbol"]),
                    "stage": str(row["stage"]),
                    "reason": str(row["reason"]),
                    "first_staged_at": str(row["first_staged_at"]),
                    "last_staged_at": str(row["last_staged_at"]),
                    "cycles_staged": int(row["cycles_staged"]),
                    "snapshot": json.loads(row["payload"]),
                }
        return out

    def active_episodes(self) -> list[PbuWatchEpisode]:
        with self._lock, self._connect() as conn:
            return self._read_active_episodes(conn)

    def pending_25r_runner_episodes(self, *, limit: int = 8) -> list[PbuWatchEpisode]:
        """Return baseline TARGET_REACHED episodes whose independent 2.5R runner path is still pending."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT payload FROM pbu_shadow_episodes
                WHERE state = ?
                ORDER BY updated_at DESC
                LIMIT 64
                """,
                (PbuWatchState.TARGET_REACHED.value,),
            ).fetchall()
        pending: list[PbuWatchEpisode] = []
        for row in rows:
            ep = self._deserialize_episode(row["payload"])
            if (
                ep.partial_t1_075r_t2_25r_state == "pending"
                and ep.partial_t1_075r_t2_25r_be_simulated_r is None
            ):
                pending.append(ep)
        # Prioritize soonest-expiring pending runners so oldest runners are never starved by newer hits.
        pending.sort(key=lambda ep: (ep.expires_at, ep.enrolled_at, ep.episode_id))
        return pending[:limit]

    def get_episode(self, episode_id: str) -> PbuWatchEpisode | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT payload FROM pbu_shadow_episodes WHERE episode_id = ?",
                (episode_id,),
            ).fetchone()
        return self._deserialize_episode(row["payload"]) if row is not None else None

    def latest_enrolled_by_symbol(self) -> dict[str, datetime]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT symbol, MAX(enrolled_at) AS latest_enrolled
                FROM pbu_shadow_episodes
                GROUP BY symbol
                """
            ).fetchall()
        return {
            str(row["symbol"]): datetime.fromisoformat(str(row["latest_enrolled"])).astimezone(UTC)
            for row in rows
        }

    def latest_cooldown_state_by_symbol(self) -> dict[str, tuple[datetime, PbuWatchState, Decimal]]:
        """Return latest `(enrolled_at, state, peak_price)` per symbol for parabolic cooldown resets."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT e.symbol, e.enrolled_at, e.state, e.payload
                FROM pbu_shadow_episodes e
                INNER JOIN (
                    SELECT symbol, MAX(enrolled_at) AS max_enrolled
                    FROM pbu_shadow_episodes
                    GROUP BY symbol
                ) latest
                ON e.symbol = latest.symbol AND e.enrolled_at = latest.max_enrolled
                """
            ).fetchall()
        out: dict[str, tuple[datetime, PbuWatchState, Decimal]] = {}
        for row in rows:
            sym = str(row["symbol"])
            ep = self._deserialize_episode(row["payload"])
            out[sym] = (ep.enrolled_at, ep.state, ep.peak_price)
        return out

    def list_episodes(self, limit: int = 100) -> list[PbuWatchEpisode]:
        with self._lock, self._connect() as conn:
            return self._read_recent_episodes(conn, limit)

    def latest_cycle(self) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            return self._read_latest_cycle(conn)

    def recent_staging_records(
        self, *, now: datetime | None = None, max_age_hours: int = 24
    ) -> dict[str, dict[str, Any]]:
        """Return persisted Watchlist staging records seen within `max_age_hours`."""
        with self._lock, self._connect() as conn:
            return self._read_recent_staging_records(conn, now=now, max_age_hours=max_age_hours)

    def read_snapshot_state(
        self,
        *,
        limit: int = 100,
        now: datetime | None = None,
        staging_max_age_hours: int = 24,
    ) -> tuple[
        list[PbuWatchEpisode],
        list[PbuWatchEpisode],
        dict[str, Any] | None,
        dict[str, dict[str, Any]],
    ]:
        """Read active/recent episodes, latest cycle, and staging rows in one SQLite snapshot."""
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        with self._lock, self._connect() as conn:
            # Python sqlite3 isolation_level="" skips BEGIN for SELECTs; explicitly start a
            # deferred transaction so WAL pins one read snapshot across all four queries.
            if not conn.in_transaction:
                conn.execute("BEGIN DEFERRED")
            try:
                active = self._read_active_episodes(conn)
                recent = self._read_recent_episodes(conn, limit)
                latest = self._read_latest_cycle(conn)
                staging = self._read_recent_staging_records(
                    conn,
                    now=ref_now,
                    max_age_hours=staging_max_age_hours,
                )
            except BaseException:
                conn.rollback()
                raise
            finally:
                if conn.in_transaction:
                    conn.commit()
        return active, recent, latest, staging

    def save_cycle(
        self,
        cycle_summary: dict[str, Any],
        episodes: Sequence[PbuWatchEpisode],
        *,
        staged_candidates: Sequence[dict[str, Any]] = (),
        enrolled_symbols: Sequence[str] = (),
        evaluated_at: datetime | None = None,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        if cancel_event is not None and cancel_event.is_set():
            return False
        eval_iso = (
            evaluated_at.astimezone(UTC).isoformat()
            if evaluated_at is not None
            else str(cycle_summary["evaluated_at"])
        )
        ref_now = datetime.fromisoformat(eval_iso).astimezone(UTC)
        try:
            with self._lock, self._connect() as conn:
                if cancel_event is not None and cancel_event.is_set():
                    raise _SaveCancelledError
                for ep in episodes:
                    if ep.state is PbuWatchState.WATCHING:
                        existing_active = conn.execute(
                            "SELECT episode_id FROM pbu_shadow_episodes WHERE symbol = ? AND state = ?",
                            (ep.symbol, PbuWatchState.WATCHING.value),
                        ).fetchone()
                        if (
                            existing_active is not None
                            and str(existing_active["episode_id"]) != ep.episode_id
                        ):
                            # Preserve the already-committed active episode for this symbol instead of
                            # creating a duplicate WATCHING row on a late/concurrent cycle write.
                            continue
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO pbu_shadow_episodes
                            (episode_id, symbol, base_asset, state, enrolled_at, updated_at, payload)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ep.episode_id,
                            ep.symbol,
                            ep.base_asset,
                            ep.state.value,
                            ep.enrolled_at.isoformat(),
                            ep.updated_at.isoformat(),
                            self._serialize_episode(ep),
                        ),
                    )
                for sym in enrolled_symbols:
                    conn.execute("DELETE FROM pbu_shadow_staging WHERE symbol = ?", (sym,))
                for cand in staged_candidates:
                    sym = str(cand.get("symbol") or "").strip()
                    if not sym:
                        continue
                    cand_stage = str(cand.get("stage") or "exhaustion_staging")
                    existing = conn.execute(
                        "SELECT stage, first_staged_at, cycles_staged FROM pbu_shadow_staging WHERE symbol = ?",
                        (sym,),
                    ).fetchone()
                    if cand_stage == "early_watch":
                        first_at = (
                            str(existing["first_staged_at"]) if existing is not None else eval_iso
                        )
                        cycles_n = (
                            int(existing["cycles_staged"])
                            if existing is not None and str(existing["stage"]) == "exhaustion_staging"
                            else 0
                        )
                    else:
                        is_continuing_staging = (
                            existing is not None and str(existing["stage"]) == "exhaustion_staging"
                        )
                        first_at = (
                            str(existing["first_staged_at"]) if is_continuing_staging else eval_iso
                        )
                        cycles_n = int(existing["cycles_staged"]) + 1 if is_continuing_staging else 1
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO pbu_shadow_staging
                            (symbol, stage, reason, first_staged_at, last_staged_at, cycles_staged, payload)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            sym,
                            cand_stage,
                            str(cand.get("reason") or ""),
                            first_at,
                            eval_iso,
                            cycles_n,
                            json.dumps(cand, sort_keys=True, allow_nan=False),
                        ),
                    )
                # Prune stale staging rows older than 72 hours.
                stale_rows = conn.execute(
                    "SELECT symbol, last_staged_at FROM pbu_shadow_staging"
                ).fetchall()
                for srow in stale_rows:
                    last_dt = datetime.fromisoformat(str(srow["last_staged_at"])).astimezone(UTC)
                    if (ref_now - last_dt).total_seconds() > 72 * 3600.0:
                        conn.execute(
                            "DELETE FROM pbu_shadow_staging WHERE symbol = ?", (str(srow["symbol"]),)
                        )
                conn.execute(
                    "INSERT OR REPLACE INTO pbu_shadow_cycles (cycle_id, evaluated_at, payload) VALUES (?, ?, ?)",
                    (
                        str(cycle_summary["cycle_id"]),
                        str(cycle_summary["evaluated_at"]),
                        json.dumps(cycle_summary, sort_keys=True, allow_nan=False),
                    ),
                )
                conn.execute(
                    """
                    DELETE FROM pbu_shadow_cycles
                    WHERE cycle_id NOT IN (
                        SELECT cycle_id FROM pbu_shadow_cycles ORDER BY evaluated_at DESC, rowid DESC LIMIT 200
                    )
                    """
                )
                # Cap terminal episode retention to prevent unbounded SQLite growth over long runs.
                conn.execute(
                    """
                    DELETE FROM pbu_shadow_episodes
                    WHERE state != ?
                      AND episode_id NOT IN (
                          SELECT episode_id FROM pbu_shadow_episodes ORDER BY updated_at DESC LIMIT 2000
                      )
                    """,
                    (PbuWatchState.WATCHING.value,),
                )
                if cancel_event is not None and cancel_event.is_set():
                    raise _SaveCancelledError
        except _SaveCancelledError:
            return False
        return True

