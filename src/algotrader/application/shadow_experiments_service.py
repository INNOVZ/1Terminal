"""Read-only SQLite receipt store & service for Atlas shadow experiments.

Tracks four independent, zero-live-impact shadow studies:
1. `spike_and_climax`: 1h single-bar spike guard + separate RS6/VA6/climax diagnostics keyed
   by immutable `origin_lane` (`ON_RADAR` vs `WATCHLIST_COIL`) with `route_stage` separate
   and measured-only denominators.
2. `radar_t2_runner`: strictly ONE enrollment per Radar activation (`scan_id='enrollment'`),
   graded on contiguous closed 15m bars from the exact first eligible bar open.
3. `momentum_emerging_g2`: MOMENTUM_EMERGING_LONG Watchlist -> G2 15m cross-and-hold shadow
   enforcing production G2's exact safety checks with explicit coverage denominators.
4. `post_eviction_requalification`: verified fresh 5/5 long requalification within 24h of a
   hard invalidation with exact `block_reason`.

Concurrency guarantee:
- Uses a short SQLite lock timeout (`timeout=0.5`, `busy_timeout=500`) and MUST only be
  invoked OUTSIDE live scan locks so SQLite write contention can never delay Scout or Core
  publication.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Lock
from typing import Any

from algotrader.domain.auto_watchlist import (
    AutoWatchEpisode,
    AutoWatchStatus,
    has_verified_g2_graduation,
)
from algotrader.domain.crypto_screener_models import SetupLabel
from algotrader.domain.kinetic_readiness import build_bel_high_va6_staged_coil_shadow
from algotrader.domain.models import Candle
from algotrader.domain.shadow_experiments import (
    build_post_eviction_requalification_receipt,
    compute_spike_and_climax_diagnostics,
    first_eligible_15m_open,
    grade_paired_t2_runner,
)
from algotrader.domain.stage2_regime_ranking import (
    CAP6_REPEAT_COOLDOWN_HOURS,
    apply_cap6_cooldown,
    classify_btc_6h_regime,
)

SHADOW_EXPERIMENTS_SCHEMA_VERSION = "atlas-shadow-experiments-v2"
MAX_SHADOW_RETENTION_DAYS = 30
MAX_SHADOW_ROWS = 8000
T2_ENROLLMENT_KEY = "enrollment"
T2_TERMINAL_STATUSES = frozenset({"measured", "invalid", "unrecoverable_missing_evidence"})
T2_MAX_RECOVERY_AGE_HOURS = 24.5
SHADOW_SQLITE_TIMEOUT_SECONDS = 0.5


def _t2_grading_is_terminal(grading: object) -> bool:
    if not isinstance(grading, Mapping):
        return False
    # Earlier local versions finalized short responses even within the recovery window.
    if (
        grading.get("status") == "unrecoverable_missing_evidence"
        and grading.get("reason") == "missing_first_eligible_bar"
    ):
        return False
    return grading.get("status") in T2_TERMINAL_STATUSES


class ShadowExperimentsService:
    """Thread-safe SQLite logger for isolated, read-only shadow experiment receipts."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._lock = Lock()
        self._schema_ready = False

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if not self._schema_ready:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=SHADOW_SQLITE_TIMEOUT_SECONDS)
        conn.row_factory = sqlite3.Row
        try:
            if not self._schema_ready:
                self._ensure_schema(conn)
                self._schema_ready = True
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _ensure_schema(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS atlas_shadow_receipts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                experiment TEXT NOT NULL,
                episode_id TEXT NOT NULL,
                scan_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                origin_lane TEXT NOT NULL,
                setup_label TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                UNIQUE(experiment, episode_id, scan_id)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_atlas_shadow_exp_time
            ON atlas_shadow_receipts (experiment, recorded_at DESC)
            """
        )
        conn.commit()

    def record_receipt(
        self,
        *,
        experiment: str,
        episode_id: str,
        scan_id: str,
        symbol: str,
        origin_lane: str,
        setup_label: str,
        payload: Mapping[str, Any],
        recorded_at: datetime | None = None,
    ) -> bool:
        """Idempotently store one shadow receipt. Returns True if inserted, False if duplicate."""
        ts = (recorded_at or datetime.now(UTC)).astimezone(UTC)
        body = json.dumps(dict(payload), sort_keys=True)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO atlas_shadow_receipts (
                    experiment, episode_id, scan_id, symbol, origin_lane,
                    setup_label, recorded_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    experiment,
                    episode_id,
                    scan_id,
                    symbol.upper().strip(),
                    origin_lane,
                    setup_label,
                    ts.isoformat(),
                    body,
                ),
            )
            inserted = cur.rowcount > 0
            if inserted:
                cutoff = (ts - timedelta(days=MAX_SHADOW_RETENTION_DAYS)).isoformat()
                conn.execute("DELETE FROM atlas_shadow_receipts WHERE recorded_at < ?", (cutoff,))
                conn.execute(
                    """
                    DELETE FROM atlas_shadow_receipts
                    WHERE id NOT IN (
                        SELECT id FROM atlas_shadow_receipts ORDER BY recorded_at DESC LIMIT ?
                    )
                    """,
                    (MAX_SHADOW_ROWS,),
                )
            conn.commit()
            return inserted

    def record_receipts_batch(self, receipts: Sequence[Mapping[str, Any]]) -> int:
        """Store a batch of pre-computed shadow receipts in one short SQLite transaction."""
        if not receipts:
            return 0
        inserted = 0
        for item in receipts:
            if self.record_receipt(
                experiment=str(item["experiment"]),
                episode_id=str(item["episode_id"]),
                scan_id=str(item["scan_id"]),
                symbol=str(item["symbol"]),
                origin_lane=str(item["origin_lane"]),
                setup_label=str(item["setup_label"]),
                payload=item["payload"],
                recorded_at=item.get("recorded_at"),
            ):
                inserted += 1
        return inserted

    def recent_cap6_tail_symbols(
        self,
        *,
        now: datetime,
        cooldown_hours: int = CAP6_REPEAT_COOLDOWN_HOURS,
    ) -> frozenset[str]:
        """Return symbols nominated by `regime_challenger_cap6` within the last `cooldown_hours`."""
        cutoff = (now.astimezone(UTC) - timedelta(hours=cooldown_hours)).isoformat()
        recent_syms: set[str] = set()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT payload_json FROM atlas_shadow_receipts
                WHERE experiment = 'stage2_regime_tail_seat' AND recorded_at >= ?
                """,
                (cutoff,),
            ).fetchall()
            for row in rows:
                try:
                    payload = json.loads(str(row["payload_json"]))
                except Exception:
                    continue
                cap6 = payload.get("regime_challenger_cap6")
                if isinstance(cap6, Mapping):
                    sym = str(cap6.get("symbol") or "").upper().strip()
                    if sym:
                        recent_syms.add(sym)
        return frozenset(recent_syms)

    def record_scan_observations(
        self,
        *,
        scan_id: str,
        now: datetime,
        published_radar: Sequence[Mapping[str, Any]],
        pre_ignition_coils: Sequence[Mapping[str, Any]],
        stage1_candles_1h: Mapping[str, Sequence[Candle]],
        recent_episodes: Sequence[AutoWatchEpisode],
        blocked_radar_pairs: Mapping[tuple[str, str], str] | None = None,
        all_verified_longs: Sequence[Mapping[str, Any]] = (),
        stage2_regime_tail_shadow: Mapping[str, Any] | None = None,
        leadership_flow_shadow: Mapping[str, Any] | None = None,
        dropped_watchlist_coils: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, int]:
        """Record zero-extra-API-call shadow receipts AFTER releasing the live scan lock."""
        ref_now = now.astimezone(UTC)
        btc_1h = stage1_candles_1h.get("BTCUSDT") or ()
        btc_6h, btc_regime = classify_btc_6h_regime(btc_1h, ref_now)
        closed_btc_1h = sorted(
            (c for c in btc_1h if c.closed and c.closed_at <= ref_now),
            key=lambda c: c.opened_at,
        )
        btc_24h: Decimal | None = None
        if len(closed_btc_1h) >= 25:
            c_now = closed_btc_1h[-1].close
            c_24h = closed_btc_1h[-25].close
            if c_now.is_finite() and c_24h.is_finite() and c_24h > Decimal("0"):
                btc_24h = ((c_now - c_24h) / c_24h * Decimal("100")).quantize(Decimal("0.01"))
        counts: dict[str, int] = {
            "spike_and_climax": 0,
            "radar_t2_runner": 0,
            "post_eviction_requalification": 0,
            "direct_me_withhold": 0,
            "direct_btc_weak_withhold": 0,
            "bel_high_va6_staged_coil": 0,
        }
        if stage2_regime_tail_shadow:
            counts["stage2_regime_tail_seat"] = 0
            if stage2_regime_tail_shadow.get("cap6_promoted_live") is True:
                tail_payload = dict(stage2_regime_tail_shadow)
            else:
                recent_cap6 = self.recent_cap6_tail_symbols(now=ref_now)
                tail_payload = apply_cap6_cooldown(stage2_regime_tail_shadow, recent_cap6)
            challenger = tail_payload.get("regime_challenger")
            challenger_sym = (
                str(challenger.get("symbol") or "*")
                if isinstance(challenger, Mapping)
                else "*"
            )
            if self.record_receipt(
                experiment="stage2_regime_tail_seat",
                episode_id=f"stage2_tail:{scan_id}",
                scan_id=scan_id,
                symbol=challenger_sym,
                origin_lane="STAGE2_OVERFLOW",
                setup_label=str(tail_payload.get("btc_regime") or "BTC_NEUTRAL"),
                payload=tail_payload,
                recorded_at=ref_now,
            ):
                counts["stage2_regime_tail_seat"] += 1

        if leadership_flow_shadow:
            counts["leadership_flow_entry_order"] = 0
            lf_payload = dict(leadership_flow_shadow)
            if self.record_receipt(
                experiment="leadership_flow_entry_order",
                episode_id=f"lf_entry:{scan_id}",
                scan_id=scan_id,
                symbol="*",
                origin_lane="FINALIST_POOL",
                setup_label=str(lf_payload.get("ranking_mode") or "shadow"),
                payload=lf_payload,
                recorded_at=ref_now,
            ):
                counts["leadership_flow_entry_order"] += 1

        ep_by_sym_dir: dict[tuple[str, str], AutoWatchEpisode] = {}
        hard_inv_by_sym: dict[str, AutoWatchEpisode] = {}
        for ep in recent_episodes:
            key = (ep.symbol.upper().strip(), ep.direction.lower().strip())
            if ep.is_live_tracked and key not in ep_by_sym_dir:
                ep_by_sym_dir[key] = ep
            if (
                ep.status is AutoWatchStatus.HARD_INVALIDATED
                and ep.direction.lower() == "long"
                and ep.symbol.upper().strip() not in hard_inv_by_sym
            ):
                hard_inv_by_sym[ep.symbol.upper().strip()] = ep

        def _extract_bracket(cand: Mapping[str, Any], ep_match: AutoWatchEpisode | None) -> dict[str, float | None]:
            if ep_match is not None and ep_match.radar_activation is not None:
                act = ep_match.radar_activation
                return {
                    "signal_price": float(act.get("entry_price") or ep_match.signal_price),
                    "stop_price": float(act.get("stop_price") or ep_match.stop_price),
                    "target_1": float(act.get("target_1") or ep_match.target_1),
                    "target_2": float(act["target_2"]) if act.get("target_2") is not None else (
                        float(ep_match.target_2) if ep_match.target_2 is not None else None
                    ),
                }
            raw_sig = cand.get("radar_signal")
            sig_px = (
                raw_sig.get("price") if isinstance(raw_sig, Mapping) else None
            ) or cand.get("current_price")
            targets = list(cand.get("suggested_targets") or ())
            return {
                "signal_price": float(sig_px) if sig_px is not None else None,
                "stop_price": float(cand["suggested_stop"]) if cand.get("suggested_stop") is not None else None,
                "target_1": float(targets[0]) if len(targets) >= 1 else None,
                "target_2": float(targets[1]) if len(targets) >= 2 else None,
            }

        lane_batches: tuple[tuple[str, Sequence[Mapping[str, Any]]], ...] = (
            ("ON_RADAR", published_radar),
            ("WATCHLIST_COIL", pre_ignition_coils),
        )
        for batch_lane, items in lane_batches:
            for cand in items:
                if str(cand.get("direction", "long")).lower().strip() != "long":
                    continue
                sym = str(cand.get("symbol", "")).upper().strip()
                if not sym:
                    continue
                setup = str(cand.get("setup_label") or "UNKNOWN")
                ep_match = ep_by_sym_dir.get((sym, "long"))
                raw_sig = cand.get("radar_signal")
                sig_map: Mapping[str, Any] = raw_sig if isinstance(raw_sig, Mapping) else {}
                episode_id = (
                    ep_match.episode_id
                    if ep_match is not None
                    else str(sig_map.get("episode_id") or f"{scan_id}:{sym}:{batch_lane}")
                )
                # Preserve immutable origin_lane (`ON_RADAR` | `WATCHLIST_COIL`) separately from `route_stage`.
                # Only count verified G2 graduations as `G2_GRADUATED`; non-G2 promotions from an open
                # Watchlist episode (e.g. `t10_direct_admission`) stay distinct as `DIRECT_FROM_WATCHLIST`.
                has_activation = ep_match is not None and ep_match.radar_activation is not None
                is_g2 = bool(
                    has_verified_g2_graduation(cand)
                    or (has_activation and ep_match is not None and ep_match.is_verified_g2_graduation)
                )
                origin_lane = (
                    ep_match.effective_origin_lane
                    if ep_match is not None and ep_match.effective_origin_lane in ("ON_RADAR", "WATCHLIST_COIL")
                    else batch_lane
                )
                if is_g2:
                    route_stage = "G2_GRADUATED"
                elif has_activation and batch_lane == "ON_RADAR":
                    route_stage = "DIRECT_FROM_WATCHLIST"
                elif batch_lane == "ON_RADAR":
                    route_stage = "DIRECT_RADAR"
                else:
                    route_stage = "WATCHLIST_COIL"

                diag = compute_spike_and_climax_diagnostics(
                    stage1_candles_1h.get(sym) or (),
                    btc_1h,
                    reference_at=ref_now,
                )
                bracket = _extract_bracket(cand, ep_match)
                if self.record_receipt(
                    experiment="spike_and_climax",
                    episode_id=episode_id,
                    scan_id=scan_id,
                    symbol=sym,
                    origin_lane=origin_lane,
                    setup_label=setup,
                    payload={
                        "publication_enabled": False,
                        "origin_lane": origin_lane,
                        "route_stage": route_stage,
                        "bracket": bracket,
                        "diagnostics": diag,
                    },
                    recorded_at=ref_now,
                ):
                    counts["spike_and_climax"] += 1

                if batch_lane == "ON_RADAR":
                    # Strictly ONE enrollment per Radar activation (`scan_id = T2_ENROLLMENT_KEY`)
                    act_at = (
                        str(ep_match.radar_activation["activated_at"])
                        if is_g2 and ep_match is not None and ep_match.radar_activation and ep_match.radar_activation.get("activated_at")
                        else (
                            ep_match.published_at.isoformat()
                            if ep_match is not None
                            else ref_now.isoformat()
                        )
                    )
                    activation_ep_id = (
                        str(ep_match.radar_episode_id or ep_match.episode_id)
                        if is_g2 and ep_match is not None
                        else episode_id
                    )
                    if self.record_receipt(
                        experiment="radar_t2_runner",
                        episode_id=activation_ep_id,
                        scan_id=T2_ENROLLMENT_KEY,
                        symbol=sym,
                        origin_lane=origin_lane,
                        setup_label=setup,
                        payload={
                            "publication_enabled": False,
                            "origin_lane": origin_lane,
                            "route_stage": route_stage,
                            "g2_verified": is_g2,
                            "enrollment_scan_id": scan_id,
                            "published_at": act_at,
                            "bracket": bracket,
                            "grading": None,
                        },
                        recorded_at=ref_now,
                    ):
                        counts["radar_t2_runner"] += 1

                    # Separate Direct Radar withholding shadows (one immutable enrollment per activation).
                    if not is_g2:
                        common_direct = {
                            "publication_enabled": False,
                            "zero_live_admission_impact": True,
                            "publication_source": "core",
                            "origin_lane": origin_lane,
                            "route_stage": route_stage,
                            "setup_label": setup,
                            "execution_mode": str(cand.get("execution_mode") or ""),
                            "enrollment_scan_id": scan_id,
                            "published_at": act_at,
                            "btc_6h_return_pct": float(btc_6h) if btc_6h is not None else None,
                            "btc_24h_return_pct": float(btc_24h) if btc_24h is not None else None,
                            "btc_regime": btc_regime,
                            "bracket": bracket,
                            "leadership_flow": cand.get("leadership_flow"),
                        }
                        if self.record_receipt(
                            experiment="direct_me_withhold",
                            episode_id=activation_ep_id,
                            scan_id=T2_ENROLLMENT_KEY,
                            symbol=sym,
                            origin_lane=origin_lane,
                            setup_label=setup,
                            payload={
                                **common_direct,
                                "would_withhold": setup == SetupLabel.MOMENTUM_EMERGING_LONG.value,
                            },
                            recorded_at=ref_now,
                        ):
                            counts["direct_me_withhold"] += 1
                        if self.record_receipt(
                            experiment="direct_btc_weak_withhold",
                            episode_id=activation_ep_id,
                            scan_id=T2_ENROLLMENT_KEY,
                            symbol=sym,
                            origin_lane=origin_lane,
                            setup_label=setup,
                            payload={
                                **common_direct,
                                "threshold_pct": -1.0,
                                "would_withhold": bool(
                                    btc_6h is not None and btc_6h <= Decimal("-1.0")
                                ),
                            },
                            recorded_at=ref_now,
                        ):
                            counts["direct_btc_weak_withhold"] += 1

        seen_bel: set[str] = set()
        for dropped in dropped_watchlist_coils:
            sym = str(dropped.get("symbol", "")).upper().strip()
            if not sym or sym in seen_bel:
                continue
            bel_payload = build_bel_high_va6_staged_coil_shadow(dropped)
            if bel_payload is None:
                continue
            seen_bel.add(sym)
            if self.record_receipt(
                experiment="bel_high_va6_staged_coil",
                episode_id=f"bel_coil:{scan_id}:{sym}",
                scan_id=scan_id,
                symbol=sym,
                origin_lane="WATCHLIST_COIL",
                setup_label=str(dropped.get("setup_label") or "UNKNOWN"),
                payload=bel_payload,
                recorded_at=ref_now,
            ):
                counts["bel_high_va6_staged_coil"] += 1

        blocked_map = blocked_radar_pairs or {}
        seen_req: set[str] = set()
        for cand in list(all_verified_longs) + list(published_radar):
            if str(cand.get("direction", "long")).lower().strip() != "long":
                continue
            sym = str(cand.get("symbol", "")).upper().strip()
            if not sym or sym in seen_req or sym not in hard_inv_by_sym:
                continue
            seen_req.add(sym)
            prior = hard_inv_by_sym[sym]
            receipt = build_post_eviction_requalification_receipt(
                prior,
                cand,
                now=ref_now,
                scan_id=scan_id,
                block_reason=blocked_map.get((sym, "long")),
            )
            if receipt is not None:
                if self.record_receipt(
                    experiment="post_eviction_requalification",
                    episode_id=prior.episode_id,
                    scan_id=scan_id,
                    symbol=sym,
                    origin_lane=str(cand.get("publication_lane") or "ON_RADAR"),
                    setup_label=str(cand.get("setup_label") or "UNKNOWN"),
                    payload=receipt,
                    recorded_at=ref_now,
                ):
                    counts["post_eviction_requalification"] += 1

        return counts

    def expire_unrecoverable_t2_runners(
        self,
        *,
        now: datetime | None = None,
        max_age_hours: float = T2_MAX_RECOVERY_AGE_HOURS,
    ) -> int:
        """Mark aged T2 enrollments whose first eligible candle left the rolling window as terminal."""
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        expired = 0
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, payload_json FROM atlas_shadow_receipts
                WHERE experiment = 'radar_t2_runner'
                """
            ).fetchall()
            for row in rows:
                payload = json.loads(str(row["payload_json"]))
                existing = payload.get("grading")
                if _t2_grading_is_terminal(existing):
                    continue
                pub_iso = payload.get("published_at")
                if not pub_iso:
                    payload["grading"] = {
                        "status": "unrecoverable_missing_evidence",
                        "reason": "missing_published_at",
                    }
                    conn.execute(
                        "UPDATE atlas_shadow_receipts SET payload_json = ? WHERE id = ?",
                        (json.dumps(payload, sort_keys=True), int(row["id"])),
                    )
                    expired += 1
                    continue
                try:
                    pub_dt = datetime.fromisoformat(str(pub_iso)).astimezone(UTC)
                except ValueError:
                    payload["grading"] = {
                        "status": "unrecoverable_missing_evidence",
                        "reason": "invalid_published_at",
                    }
                    conn.execute(
                        "UPDATE atlas_shadow_receipts SET payload_json = ? WHERE id = ?",
                        (json.dumps(payload, sort_keys=True), int(row["id"])),
                    )
                    expired += 1
                    continue
                first_open = first_eligible_15m_open(pub_dt)
                if (ref_now - first_open).total_seconds() > max_age_hours * 3600.0:
                    payload["grading"] = {
                        "status": "unrecoverable_missing_evidence",
                        "reason": "aged_past_rolling_window",
                        "expected_first_open": first_open.isoformat(),
                        "expired_at": ref_now.isoformat(),
                    }
                    conn.execute(
                        "UPDATE atlas_shadow_receipts SET payload_json = ? WHERE id = ?",
                        (json.dumps(payload, sort_keys=True), int(row["id"])),
                    )
                    expired += 1
            conn.commit()
        return expired

    def peek_pending_t2_runner_symbols(
        self,
        *,
        now: datetime | None = None,
        limit: int = 4,
        max_age_hours: float = T2_MAX_RECOVERY_AGE_HOURS,
    ) -> list[str]:
        """Pure read-only lookup of fresh, gradable `radar_t2_runner` symbols (newest-first, zero writes)."""
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT symbol, payload_json FROM atlas_shadow_receipts
                WHERE experiment = 'radar_t2_runner'
                ORDER BY recorded_at DESC
                """
            ).fetchall()
        out: list[str] = []
        seen: set[str] = set()
        for row in rows:
            sym = str(row["symbol"]).upper().strip()
            if sym in seen:
                continue
            payload = json.loads(str(row["payload_json"]))
            grading = payload.get("grading")
            if _t2_grading_is_terminal(grading):
                continue
            pub_iso = payload.get("published_at")
            if not pub_iso:
                continue
            try:
                pub_dt = datetime.fromisoformat(str(pub_iso)).astimezone(UTC)
            except ValueError:
                continue
            if (ref_now - pub_dt).total_seconds() < 900.0:
                continue
            first_open = first_eligible_15m_open(pub_dt)
            if (ref_now - first_open).total_seconds() > max_age_hours * 3600.0:
                continue
            seen.add(sym)
            out.append(sym)
            if len(out) >= limit:
                break
        return out

    def list_pending_t2_runner_symbols(
        self,
        *,
        now: datetime | None = None,
        limit: int = 4,
        max_age_hours: float = T2_MAX_RECOVERY_AGE_HOURS,
    ) -> list[str]:
        """Expire aged/unrecoverable rows and return fresh, gradable `radar_t2_runner` symbols (newest-first)."""
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        self.expire_unrecoverable_t2_runners(now=ref_now, max_age_hours=max_age_hours)
        return self.peek_pending_t2_runner_symbols(
            now=ref_now,
            limit=limit,
            max_age_hours=max_age_hours,
        )

    def grade_pending_t2_runners(
        self,
        bars_by_symbol: Mapping[str, Sequence[Candle]],
        *,
        now: datetime | None = None,
        horizon_hours: int = 24,
        cost_bps: int = 24,
        max_age_hours: float = T2_MAX_RECOVERY_AGE_HOURS,
    ) -> int:
        """Grade pending `radar_t2_runner` enrollments using already-fetched 15m bars (zero extra API calls)."""
        if now is not None:
            self.expire_unrecoverable_t2_runners(now=now.astimezone(UTC), max_age_hours=max_age_hours)
        if not bars_by_symbol:
            return 0
        graded_count = 0
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, symbol, payload_json FROM atlas_shadow_receipts
                WHERE experiment = 'radar_t2_runner'
                ORDER BY recorded_at DESC
                """
            ).fetchall()
            for row in rows:
                sym = str(row["symbol"]).upper().strip()
                bars = bars_by_symbol.get(sym)
                if not bars:
                    continue
                payload = json.loads(str(row["payload_json"]))
                existing = payload.get("grading")
                if _t2_grading_is_terminal(existing):
                    continue
                bracket = payload.get("bracket") or {}
                pub_iso = payload.get("published_at")
                if not pub_iso or bracket.get("stop_price") is None or bracket.get("target_1") is None:
                    continue
                grading = grade_paired_t2_runner(
                    bars,
                    published_at=datetime.fromisoformat(str(pub_iso)).astimezone(UTC),
                    stop_price=Decimal(str(bracket["stop_price"])),
                    target_1=Decimal(str(bracket["target_1"])),
                    target_2=(
                        Decimal(str(bracket["target_2"]))
                        if bracket.get("target_2") is not None
                        else None
                    ),
                    horizon_hours=horizon_hours,
                    cost_bps=cost_bps,
                )
                # A short or gapped response can be retried until the recovery window expires.
                payload["grading"] = grading
                conn.execute(
                    "UPDATE atlas_shadow_receipts SET payload_json = ? WHERE id = ?",
                    (json.dumps(payload, sort_keys=True), int(row["id"])),
                )
                if grading.get("status") == "measured":
                    graded_count += 1
            conn.commit()
        return graded_count

    def grade_t2_runner_receipt(
        self,
        *,
        episode_id: str,
        scan_id: str = T2_ENROLLMENT_KEY,
        bars_15m: Sequence[Candle],
        horizon_hours: int = 24,
        cost_bps: int = 24,
    ) -> dict[str, Any] | None:
        """Offline/on-demand grading of one enrolled `radar_t2_runner` receipt from saved 15m candles."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, payload_json FROM atlas_shadow_receipts
                WHERE experiment = 'radar_t2_runner' AND episode_id = ? AND scan_id = ?
                """,
                (episode_id, scan_id),
            ).fetchone()
            if row is None:
                return None
            payload = json.loads(str(row["payload_json"]))
            bracket = payload.get("bracket") or {}
            pub_iso = payload.get("published_at")
            if not pub_iso or bracket.get("stop_price") is None or bracket.get("target_1") is None:
                return None
            grading = grade_paired_t2_runner(
                bars_15m,
                published_at=datetime.fromisoformat(str(pub_iso)).astimezone(UTC),
                stop_price=Decimal(str(bracket["stop_price"])),
                target_1=Decimal(str(bracket["target_1"])),
                target_2=(
                    Decimal(str(bracket["target_2"]))
                    if bracket.get("target_2") is not None
                    else None
                ),
                horizon_hours=horizon_hours,
                cost_bps=cost_bps,
            )
            payload["grading"] = grading
            conn.execute(
                "UPDATE atlas_shadow_receipts SET payload_json = ? WHERE id = ?",
                (json.dumps(payload, sort_keys=True), int(row["id"])),
            )
            conn.commit()
            return grading

    def build_summary(self, *, days: int = 14, limit: int = 50, now: datetime | None = None) -> dict[str, Any]:
        """Return read-only grouped statistics and recent receipts across all 4 shadow arms."""
        ref_now = (now or datetime.now(UTC)).astimezone(UTC)
        cutoff = (ref_now - timedelta(days=max(1, min(30, days)))).isoformat()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT experiment, episode_id, scan_id, symbol, origin_lane,
                       setup_label, recorded_at, payload_json
                FROM atlas_shadow_receipts
                WHERE recorded_at >= ?
                ORDER BY recorded_at DESC
                """,
                (cutoff,),
            ).fetchall()

        by_exp: Counter[str] = Counter()
        spike_by_lane: dict[str, dict[str, Any]] = {}
        spike_by_stage: dict[str, dict[str, Any]] = {}
        me_g2: Counter[str] = Counter()
        me_coverage_ticks = 0
        me_coverage_eligible = 0
        me_coverage_in_top_ignited = 0
        me_coverage_evaluated = 0
        t2_stats: dict[str, Any] = {
            "enrolled": 0,
            "measured": 0,
            "immature": 0,
            "invalid": 0,
            "unrecoverable_missing_evidence": 0,
            "t1_hits": 0,
            "full_t1_cum_r": 0.0,
            "t2_runner_cum_r": 0.0,
            "delta_cum_r": 0.0,
        }
        requal_stats: Counter[str] = Counter()
        first_cross_stats: Counter[str] = Counter()
        stage2_tail_stats: dict[str, Any] = {
            "scans": 0,
            "saturated_scans": 0,
            "challenger_nominated": 0,
            "cap6_nominated": 0,
            "cap6_replaces_uncapped_count": 0,
            "cap6_cooldown_skipped_sum": 0,
            "cap6_promoted_live_count": 0,
            "cap6_qualified_live_count": 0,
            "tail_qualified_live_count": 0,
            "tail_unknown_not_enriched_count": 0,
            "leadership_cap6_nominated": 0,
            "leadership_replaces_cap6_count": 0,
            "btc_weak_neg_abs_filtered_sum": 0,
            "by_regime": {},
        }
        lf_entry_stats: dict[str, Any] = {
            "scans": 0,
            "reordered_scans": 0,
            "membership_changed_scans": 0,
            "candidates_total": 0,
            "candidates_with_1_25r_room_24bps": 0,
            "by_route": {},
        }
        direct_me_stats: dict[str, int] = {"enrolled": 0, "would_withhold": 0, "would_keep": 0}
        direct_btc_stats: dict[str, int] = {
            "enrolled": 0,
            "would_withhold": 0,
            "would_keep": 0,
            "unmeasured_btc": 0,
        }
        bel_coil_stats: dict[str, Any] = {
            "total_blocked": 0,
            "would_exempt_accumulation": 0,
            "unique_symbols": 0,
        }
        bel_unique_syms: set[str] = set()
        recent: list[dict[str, Any]] = []

        def _blank_spike_bucket() -> dict[str, Any]:
            return {
                "total": 0,
                "measured": 0,
                "unmeasured": 0,
                "spike_guard_triggered": 0,
                "spike_guard_rate_pct": None,
                "rs6_below_1_5": 0,
                "va6_below_1_0": 0,
                "climax_churn_flagged": 0,
            }

        def _accum_spike(bucket: dict[str, Any], diag: Mapping[str, Any]) -> None:
            bucket["total"] += 1
            if diag.get("status") != "ok":
                bucket["unmeasured"] += 1
                return
            bucket["measured"] += 1
            if diag.get("spike_guard_triggered"):
                bucket["spike_guard_triggered"] += 1
            if diag.get("rs6_below_1_5"):
                bucket["rs6_below_1_5"] += 1
            if diag.get("va6_below_1_0"):
                bucket["va6_below_1_0"] += 1
            if diag.get("climax_churn_flagged"):
                bucket["climax_churn_flagged"] += 1

        for row in rows:
            exp = str(row["experiment"])
            lane = str(row["origin_lane"])
            payload = json.loads(str(row["payload_json"]))
            by_exp[exp] += 1

            if exp == "spike_and_climax":
                diag = payload.get("diagnostics") or {}
                route_stage = str(payload.get("route_stage") or lane)
                _accum_spike(spike_by_lane.setdefault(lane, _blank_spike_bucket()), diag)
                _accum_spike(spike_by_stage.setdefault(route_stage, _blank_spike_bucket()), diag)
            elif exp == "momentum_emerging_g2_coverage":
                me_coverage_ticks += 1
                me_coverage_eligible += int(payload.get("me_watchlist_eligible") or 0)
                me_coverage_in_top_ignited += int(payload.get("me_in_top_ignited") or 0)
                me_coverage_evaluated += int(payload.get("me_evaluated") or 0)
            elif exp == "momentum_emerging_g2":
                me_g2["evaluated"] += 1
                if payload.get("would_graduate"):
                    me_g2["would_graduate"] += 1
                else:
                    me_g2[f"blocked:{payload.get('blocked_reason') or 'unknown'}"] += 1
            elif exp == "radar_t2_runner":
                t2_stats["enrolled"] += 1
                g = payload.get("grading")
                if isinstance(g, dict):
                    st = g.get("status")
                    if st == "measured":
                        t2_stats["measured"] += 1
                        if g.get("t1_reached"):
                            t2_stats["t1_hits"] += 1
                        t2_stats["full_t1_cum_r"] = round(t2_stats["full_t1_cum_r"] + float(g.get("full_t1_r") or 0.0), 4)
                        t2_stats["t2_runner_cum_r"] = round(t2_stats["t2_runner_cum_r"] + float(g.get("t2_runner_r") or 0.0), 4)
                        t2_stats["delta_cum_r"] = round(t2_stats["t2_runner_cum_r"] - t2_stats["full_t1_cum_r"], 4)
                    elif st == "invalid":
                        t2_stats["invalid"] += 1
                    elif st == "unrecoverable_missing_evidence":
                        t2_stats["unrecoverable_missing_evidence"] += 1
                    else:
                        t2_stats["immature"] += 1
                else:
                    t2_stats["immature"] += 1
            elif exp == "post_eviction_requalification":
                requal_stats["total"] += 1
                if payload.get("blocked_by_cooldown"):
                    requal_stats["blocked_by_cooldown"] += 1
                br = payload.get("block_reason")
                if br:
                    requal_stats[f"block:{br}"] += 1
            elif exp == "g2_first_cross_probe":
                first_cross_stats["probed"] += 1
                st = str(payload.get("status") or "unknown")
                first_cross_stats[f"status:{st}"] += 1
                src = str(payload.get("source_path") or "spare_slot_probe")
                first_cross_stats[f"source:{src}"] += 1
            elif exp == "stage2_regime_tail_seat":
                stage2_tail_stats["scans"] += 1
                if payload.get("saturated"):
                    stage2_tail_stats["saturated_scans"] += 1
                if payload.get("regime_challenger"):
                    stage2_tail_stats["challenger_nominated"] += 1
                cap6_obj = payload.get("regime_challenger_cap6")
                if isinstance(cap6_obj, dict) and cap6_obj.get("symbol"):
                    stage2_tail_stats["cap6_nominated"] += 1
                    if cap6_obj.get("replaces_uncapped_pick"):
                        stage2_tail_stats["cap6_replaces_uncapped_count"] += 1
                stage2_tail_stats["cap6_cooldown_skipped_sum"] += int(
                    payload.get("cap6_cooldown_skipped_count") or 0
                )
                if payload.get("cap6_promoted_live"):
                    stage2_tail_stats["cap6_promoted_live_count"] += 1
                if payload.get("cap6_qualified_live"):
                    stage2_tail_stats["cap6_qualified_live_count"] += 1
                tail_obj = payload.get("discretionary_tail")
                if isinstance(tail_obj, dict):
                    if tail_obj.get("qualified_live"):
                        stage2_tail_stats["tail_qualified_live_count"] += 1
                    if tail_obj.get("qualification_status") == "unknown":
                        stage2_tail_stats["tail_unknown_not_enriched_count"] += 1
                lead_obj = payload.get("leadership_challenger_cap6")
                if isinstance(lead_obj, dict) and lead_obj.get("symbol"):
                    stage2_tail_stats["leadership_cap6_nominated"] += 1
                    if lead_obj.get("replaces_cap6_pick"):
                        stage2_tail_stats["leadership_replaces_cap6_count"] += 1
                stage2_tail_stats["btc_weak_neg_abs_filtered_sum"] += int(
                    payload.get("btc_weak_neg_abs_filtered_count") or 0
                )
                reg = str(payload.get("btc_regime") or "UNKNOWN")
                stage2_tail_stats["by_regime"][reg] = int(stage2_tail_stats["by_regime"].get(reg, 0)) + 1
            elif exp == "leadership_flow_entry_order":
                lf_entry_stats["scans"] += 1
                if payload.get("order_changed"):
                    lf_entry_stats["reordered_scans"] += 1
                if payload.get("membership_changed"):
                    lf_entry_stats["membership_changed_scans"] += 1
                cands = payload.get("candidates")
                if isinstance(cands, list):
                    for cand in cands:
                        if not isinstance(cand, Mapping):
                            continue
                        lf_entry_stats["candidates_total"] += 1
                        if cand.get("has_1_25r_t1_room_24bps"):
                            lf_entry_stats["candidates_with_1_25r_room_24bps"] += 1
                        rt = str(cand.get("route") or cand.get("lane") or "DIRECT_CORE")
                        lf_entry_stats["by_route"][rt] = int(lf_entry_stats["by_route"].get(rt, 0)) + 1
            elif exp == "direct_me_withhold":
                direct_me_stats["enrolled"] += 1
                if payload.get("would_withhold"):
                    direct_me_stats["would_withhold"] += 1
                else:
                    direct_me_stats["would_keep"] += 1
            elif exp == "direct_btc_weak_withhold":
                direct_btc_stats["enrolled"] += 1
                if payload.get("btc_6h_return_pct") is None:
                    direct_btc_stats["unmeasured_btc"] += 1
                elif payload.get("would_withhold"):
                    direct_btc_stats["would_withhold"] += 1
                else:
                    direct_btc_stats["would_keep"] += 1
            elif exp == "bel_high_va6_staged_coil":
                bel_coil_stats["total_blocked"] += 1
                if payload.get("would_exempt_accumulation"):
                    bel_coil_stats["would_exempt_accumulation"] += 1
                bel_unique_syms.add(str(row["symbol"]))

            if len(recent) < limit:
                recent.append(
                    {
                        "experiment": exp,
                        "episode_id": str(row["episode_id"]),
                        "scan_id": str(row["scan_id"]),
                        "symbol": str(row["symbol"]),
                        "origin_lane": lane,
                        "setup_label": str(row["setup_label"]),
                        "recorded_at": str(row["recorded_at"]),
                        "payload": payload,
                    }
                )

        for buckets in (spike_by_lane, spike_by_stage):
            for bucket in buckets.values():
                if bucket["measured"] > 0:
                    bucket["spike_guard_rate_pct"] = round(
                        bucket["spike_guard_triggered"] / bucket["measured"] * 100.0, 1
                    )

        bel_coil_stats["unique_symbols"] = len(bel_unique_syms)
        return {
            "schema_version": SHADOW_EXPERIMENTS_SCHEMA_VERSION,
            "generated_at": ref_now.isoformat(),
            "lookback_days": days,
            "publication_enabled": False,
            "zero_live_admission_impact": True,
            "counts_by_experiment": dict(by_exp),
            "spike_and_climax_by_origin_lane": spike_by_lane,
            "spike_and_climax_by_route_stage": spike_by_stage,
            "momentum_emerging_g2_shadow": {
                **dict(me_g2),
                "coverage_ticks": me_coverage_ticks,
                "coverage_eligible_sum": me_coverage_eligible,
                "coverage_in_top_ignited_sum": me_coverage_in_top_ignited,
                "coverage_evaluated_sum": me_coverage_evaluated,
                "coverage_rate_pct": (
                    round(me_coverage_evaluated / me_coverage_eligible * 100.0, 1)
                    if me_coverage_eligible > 0
                    else None
                ),
            },
            "radar_t2_runner_shadow": t2_stats,
            "post_eviction_requalification_shadow": dict(requal_stats),
            "g2_first_cross_probe_shadow": dict(first_cross_stats),
            "stage2_regime_tail_seat_shadow": stage2_tail_stats,
            "leadership_flow_entry_order_shadow": lf_entry_stats,
            "direct_me_withhold_shadow": direct_me_stats,
            "direct_btc_weak_withhold_shadow": direct_btc_stats,
            "bel_high_va6_staged_coil_shadow": bel_coil_stats,
            "recent_receipts": recent,
        }
