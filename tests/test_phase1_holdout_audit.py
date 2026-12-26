"""Deterministic & adversarial unit tests for the offline Phase 1 Scout holdout verifier."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from algotrader.domain.models import (
    AssetClass,
    Candle,
    DerivativesSnapshot,
    Instrument,
    InstrumentId,
    MarketKind,
    Quote,
    Venue,
)
from algotrader.domain.phase1_holdout_audit import audit_phase1_scout_holdout
from algotrader.infrastructure.scout_evidence import scout_slot, write_scout_evidence

D = Decimal


def _inst(symbol: str, tick: str = "0.0001") -> Instrument:
    return Instrument(
        id=InstrumentId(Venue.BINANCE_USDM, symbol),
        base_asset=symbol.removesuffix("USDT"),
        quote_asset="USDT",
        asset_class=AssetClass.CRYPTO,
        market_kind=MarketKind.FUTURES,
        price_tick=D(tick),
        quantity_step=D("1"),
        min_quantity=D("1"),
        min_notional=D("5"),
        trading=True,
    )


def _quote(
    inst: Instrument,
    *,
    bid: str,
    ask: str,
    chg_24h: str = "4.0",
    qv_24h: str = "5000000",
    at: datetime,
) -> Quote:
    mid = (D(bid) + D(ask)) / D("2")
    return Quote(
        instrument_id=inst.id,
        bid=D(bid),
        ask=D(ask),
        last=mid,
        quote_volume_24h=D(qv_24h),
        price_change_pct_24h=D(chg_24h),
        observed_at=at,
        ticker_observed_at=at,
    )


def _deriv(at: datetime, *, degraded: bool = False) -> DerivativesSnapshot:
    return DerivativesSnapshot(
        observed_at=at,
        funding_rate=D("0.0001"),
        basis_rate=D("0"),
        open_interest=D("10000000"),
        open_interest_change_1h=D("0.03"),
        open_interest_change_4h=D("0.05"),
        open_interest_change_7d=D("0.12"),
        taker_buy_sell_ratio=D("1.15"),
        taker_buy_sell_ratio_4h=D("1.12"),
        bid_depth_notional=D("50000"),
        ask_depth_notional=D("50000"),
        degraded_telemetry=degraded,
        component_observed_at={"premium": at, "open_interest": at},
    )


def _make_cross_and_hold_15m(
    anchor: datetime,
    *,
    prev_low: str = "0.975",
    cross_low: str = "0.985",
    hold_low: str = "1.002",
    trigger_level: str = "1.000",
) -> list[Candle]:
    """Build 6 closed 15m bars ending at `anchor` with a clean cross-and-hold above `trigger_level`."""
    bars: list[Candle] = []
    # Align last closed bar right at anchor - 1m
    last_close = anchor.replace(minute=(anchor.minute // 15) * 15, second=0, microsecond=0) - timedelta(milliseconds=1)
    start_open = last_close + timedelta(milliseconds=1) - timedelta(minutes=15 * 6)
    specs = [
        ("0.980", "0.992", "0.976", "0.985", "100000", "55000"),
        ("0.985", "0.994", "0.978", "0.988", "100000", "55000"),
        ("0.988", "0.995", "0.980", "0.990", "100000", "55000"),
        # prev_bar (closed[-3])
        ("0.990", "0.998", prev_low, "0.995", "120000", "65000"),
        # cross_bar (closed[-2]): crosses >= trigger_level with strong close & taker >= 1.12
        ("0.995", "1.012", cross_low, "1.010", "200000", "130000"),
        # hold_bar (closed[-1]): holds above trigger_level without overextension
        ("1.010", "1.016", hold_low, "1.012", "180000", "105000"),
    ]
    for idx, (o, h, low, c, qv, tbqv) in enumerate(specs):
        op = start_open + timedelta(minutes=15 * idx)
        bars.append(
            Candle(
                opened_at=op,
                closed_at=op + timedelta(minutes=15) - timedelta(milliseconds=1),
                open=D(o),
                high=D(h),
                low=D(low),
                close=D(c),
                volume=D(qv),
                quote_volume=D(qv),
                taker_buy_volume=D(tbqv),
                taker_buy_quote_volume=D(tbqv),
                closed=True,
            )
        )
    assert bars[-2].close >= D(trigger_level)
    return bars


def _write_slot(
    receipts_dir: Path,
    evidence_dir: Path,
    *,
    when: datetime,
    scan_id: str,
    evidence: dict[str, Any],
    shadow_ranking: dict[str, Any] | None = None,
) -> None:
    receipts_dir.mkdir(parents=True, exist_ok=True)
    meta = write_scout_evidence(evidence_dir, when, scan_id, evidence)
    receipt: dict[str, Any] = {
        "schema": "atlas-scout-slot-v1",
        "scheduled_at": when.isoformat(),
        "scan_id": scan_id,
        "status": "ok",
        "h1_evidence": meta,
    }
    if shadow_ranking is not None:
        receipt["shadow_ranking"] = shadow_ranking
    slot = scout_slot(when)
    (receipts_dir / f"{slot:03d}.json").write_text(json.dumps(receipt), encoding="utf-8")


def test_phase1_holdout_verifies_cross_hold_5of5_shelf_early_top10_and_displacement(tmp_path: Path) -> None:
    receipts_dir = tmp_path / "scout-receipts"
    evidence_dir = tmp_path / "scout-evidence"

    t0 = datetime(2026, 12, 24, 10, 16, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=15)
    t2 = t0 + timedelta(hours=2)

    btc = _inst("BTCUSDT", "0.1")
    win = _inst("WINUSDT")
    wide = _inst("WIDEUSDT")
    top10_now = _inst("LATEUSDT")
    unenriched = _inst("UNENUSDT")

    # Tick 0:
    # - WINUSDT: clean 15m cross-and-hold, 5/5 passed, honest ~4% shelf stop, PRE_BOARD, T1=1.10 (>1.25:1 net at ask),
    #   and displaced by shadow_ranking!
    # - WIDEUSDT: real shelf sits at 0.90 (~11% risk > 6.5%) -> shelf_rejected MUST be True (never clamped!).
    # - LATEUSDT: already in Top-10 (+15% 24h) -> IN_TOP10_NOW (never credited as early Top-10 catch!).
    # - UNENUSDT: staged, not in baseline_enrichments -> five_of_five MUST be unmeasured_no_enrichment.
    bars_win_t0 = _make_cross_and_hold_15m(t0, prev_low="0.975", cross_low="0.985", hold_low="1.002")
    bars_wide_t0 = _make_cross_and_hold_15m(t0, prev_low="0.900", cross_low="0.910", hold_low="1.002")
    bars_late_t0 = _make_cross_and_hold_15m(t0, prev_low="0.975", cross_low="0.985", hold_low="1.002")
    bars_unen_t0 = _make_cross_and_hold_15m(t0, prev_low="0.975", cross_low="0.985", hold_low="1.002")

    q_win = _quote(win, bid="1.0110", ask="1.0120", chg_24h="4.5", at=t0)
    q_wide = _quote(wide, bid="1.0110", ask="1.0120", chg_24h="4.0", at=t0)
    q_late = _quote(top10_now, bid="1.0110", ask="1.0120", chg_24h="15.0", at=t0)
    q_unen = _quote(unenriched, bid="1.0110", ask="1.0120", chg_24h="3.0", at=t0)

    ev_t0 = {
        "anchor_at": t0,
        "policy_version": "radar-v3",
        "hold_enabled": True,
        "shelf_stop_enabled": True,
        "benchmark": btc,
        "benchmark_candles_15m": [],
        "checked_instruments": [win, wide, top10_now, unenriched],
        "candles_15m": {
            "WINUSDT": bars_win_t0,
            "WIDEUSDT": bars_wide_t0,
            "LATEUSDT": bars_late_t0,
            "UNENUSDT": bars_unen_t0,
        },
        "prefilter_quotes": {
            "WINUSDT": q_win,
            "WIDEUSDT": q_wide,
            "LATEUSDT": q_late,
            "UNENUSDT": q_unen,
        },
        "rank_tickers": [
            ["LATEUSDT", "binance_usdm", "15.0", "5000000", t0.isoformat()],
            ["WINUSDT", "binance_usdm", "4.5", "5000000", t0.isoformat()],
            ["WIDEUSDT", "binance_usdm", "4.0", "5000000", t0.isoformat()],
            ["UNENUSDT", "binance_usdm", "3.0", "5000000", t0.isoformat()],
        ],
        "staged": {
            "WINUSDT": {
                "episode_id": "ep-win",
                "setup_label": "VCP_COMPRESSION_LONG",
                "published_at": (t0 - timedelta(hours=2)).isoformat(),
                "expires_at": (t0 + timedelta(hours=46)).isoformat(),
                "trigger": "1.0000",
                "entry": "0.9900",
                "stop": "0.9500",
                "targets": ("1.1000", "1.1800", None),
            },
            "WIDEUSDT": {
                "episode_id": "ep-wide",
                "setup_label": "VCP_COMPRESSION_LONG",
                "published_at": (t0 - timedelta(hours=2)).isoformat(),
                "expires_at": (t0 + timedelta(hours=46)).isoformat(),
                "trigger": "1.0000",
                "entry": "0.9900",
                "stop": "0.8800",
                "targets": ("1.1000", "1.1800", None),
            },
            "LATEUSDT": {
                "episode_id": "ep-late",
                "setup_label": "VCP_COMPRESSION_LONG",
                "published_at": (t0 - timedelta(hours=2)).isoformat(),
                "expires_at": (t0 + timedelta(hours=46)).isoformat(),
                "trigger": "1.0000",
                "entry": "0.9900",
                "stop": "0.9500",
                "targets": ("1.1000", "1.1800", None),
            },
            "UNENUSDT": {
                "episode_id": "ep-unen",
                "setup_label": "VCP_COMPRESSION_LONG",
                "published_at": (t0 - timedelta(hours=2)).isoformat(),
                "expires_at": (t0 + timedelta(hours=46)).isoformat(),
                "trigger": "1.0000",
                "entry": "0.9900",
                "stop": "0.9500",
                "targets": ("1.1000", "1.1800", None),
            },
        },
        "confirmed_triggers": ["WINUSDT", "WIDEUSDT", "LATEUSDT", "UNENUSDT"],
        "ignition_order": ["WINUSDT", "WIDEUSDT", "LATEUSDT"],
        "baseline_enrichments": ["WINUSDT", "WIDEUSDT", "LATEUSDT"],
        "deep": {
            "decision_at": t0,
            "publication_at": t0,
            "top10": ["LATEUSDT"],
            "effective_quotes": {"WINUSDT": q_win, "WIDEUSDT": q_wide, "LATEUSDT": q_late},
            "derivatives": {
                "WINUSDT": _deriv(t0),
                "WIDEUSDT": _deriv(t0),
                "LATEUSDT": _deriv(t0),
            },
            "opportunities": [
                {
                    "symbol": "WINUSDT",
                    "lane": "WATCHLIST_COIL",
                    "setup_label": "VCP_COMPRESSION_LONG",
                    "checklist": [(f"G{i}", True, "ok") for i in range(1, 6)],
                },
                {
                    "symbol": "WIDEUSDT",
                    "lane": "WATCHLIST_COIL",
                    "setup_label": "VCP_COMPRESSION_LONG",
                    "checklist": [(f"G{i}", True, "ok") for i in range(1, 6)],
                },
                {
                    "symbol": "LATEUSDT",
                    "lane": "WATCHLIST_COIL",
                    "setup_label": "VCP_COMPRESSION_LONG",
                    "checklist": [(f"G{i}", True, "ok") for i in range(1, 6)],
                },
            ],
            "published": [{"symbol": "WINUSDT"}],
        },
    }
    _write_slot(
        receipts_dir,
        evidence_dir,
        when=t0,
        scan_id="scan-t0",
        evidence=ev_t0,
        shadow_ranking={
            "baseline": ["WINUSDT", "WIDEUSDT", "LATEUSDT"],
            "challenger": ["UNENUSDT", "WIDEUSDT", "LATEUSDT"],
        },
    )

    # Tick 1 (+15m): WINUSDT contiguous bar reaches T1 (1.11 >= 1.10) cleanly!
    bar_win_hit = Candle(
        opened_at=t0.replace(minute=15, second=0, microsecond=0) + timedelta(minutes=15),
        closed_at=t0.replace(minute=15, second=0, microsecond=0) + timedelta(minutes=30) - timedelta(milliseconds=1),
        open=D("1.012"),
        high=D("1.110"),
        low=D("1.010"),
        close=D("1.105"),
        volume=D("300000"),
        quote_volume=D("300000"),
        taker_buy_volume=D("210000"),
        taker_buy_quote_volume=D("210000"),
        closed=True,
    )
    _write_slot(
        receipts_dir,
        evidence_dir,
        when=t1,
        scan_id="scan-t1",
        evidence={
            "anchor_at": t1,
            "candles_15m": {"WINUSDT": [bar_win_hit]},
            "rank_tickers": [["LATEUSDT", "binance_usdm", "14.0", "5000000", t1.isoformat()]],
            "staged": {},
            "baseline_enrichments": [],
            "deep": None,
        },
    )

    # Tick 2 (+2h): WINUSDT enters Top-10 (+16.5% 24h) -> verifies early Top-10 catch with >=1.25:1 reward left!
    _write_slot(
        receipts_dir,
        evidence_dir,
        when=t2,
        scan_id="scan-t2",
        evidence={
            "anchor_at": t2,
            "candles_15m": {},
            "rank_tickers": [
                ["WINUSDT", "binance_usdm", "16.5", "12000000", t2.isoformat()],
                ["LATEUSDT", "binance_usdm", "12.0", "5000000", t2.isoformat()],
            ],
            "staged": {},
            "baseline_enrichments": [],
            "deep": None,
        },
    )

    # Corrupt an extra slot to confirm fail-closed handling
    (receipts_dir / "999.json").write_text(
        json.dumps({"scheduled_at": t2.isoformat(), "scan_id": "bad", "h1_evidence": {"status": "saved", "filename": "missing.gz"}}),
        encoding="utf-8",
    )

    run1 = audit_phase1_scout_holdout(receipts_dir, evidence_dir)
    run2 = audit_phase1_scout_holdout(receipts_dir, evidence_dir)
    assert run1 == run2
    assert run1["deterministic_sha256"] == run2["deterministic_sha256"]

    cov = run1["holdout_coverage"]
    assert cov["valid_evidence_slots"] == 3
    assert cov["skipped_slots"] == 1
    assert cov["top10_reconstruction_mismatches"] == 0
    assert cov["decision_ready"] is False  # only 2h span, <48h & <20 mature decisions

    by_sym = {row["symbol"]: row for row in run1["candidate_audits"] if row["scan_id"] == "scan-t0"}
    # 1. WINUSDT: verified 15m cross-and-hold, 5/5 passed, honest shelf stop, early Top-10 catch, T1 hit!
    w = by_sym["WINUSDT"]
    assert w["cross_and_hold_15m"] is True
    assert w["five_of_five"]["status"] == "passed"
    assert w["shelf_stop"] is not None
    assert w["shelf_rejected"] is False
    assert w["top10_bucket"] == "PRE_BOARD"
    assert w["early_top10_catch_with_125_reward_left"] is True
    assert w["early_top10_lead_minutes"] == 120.0
    assert w["followup_24h_24bps"]["status"] == "target_1_hit"
    assert w["followup_24h_24bps"]["positive"] is True

    # 2. WIDEUSDT: wide shelf (>6.5%) MUST be rejected, never clamped!
    wd = by_sym["WIDEUSDT"]
    assert wd["shelf_stop"] is None
    assert wd["shelf_rejected"] is True

    # 3. LATEUSDT: IN_TOP10_NOW -> never credited as early Top-10 catch
    lt = by_sym["LATEUSDT"]
    assert lt["top10_bucket"] == "IN_TOP10_NOW"
    assert lt["early_top10_catch_with_125_reward_left"] is False

    # 4. UNENUSDT: unenriched -> fails closed as unmeasured_no_enrichment
    un = by_sym["UNENUSDT"]
    assert un["five_of_five"]["status"] == "unmeasured_no_enrichment"

    # 5. Displacement accounting: WINUSDT was displaced AND was a published T1 winner!
    summary = run1["verification_summary"]
    assert summary["displacement_ticks"] == 1
    assert summary["total_baseline_probes_displaced"] == 1
    assert summary["displaced_published_baseline"] == 1
    assert summary["baseline_winners_displaced"] == 1
    assert summary["early_top10_catches_with_125_reward_left"] == 1


def test_phase1_holdout_reads_live_staged_priority_shadow_receipt_schema(tmp_path: Path) -> None:
    """Regression: KineticScoutService persists `staged_priority_shadow`, not `shadow_ranking`."""
    receipts_dir = tmp_path / "scout-receipts"
    evidence_dir = tmp_path / "scout-evidence"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    evidence_dir.mkdir(parents=True, exist_ok=True)

    t0 = datetime(2026, 12, 26, 6, 15, tzinfo=UTC)
    ev = {
        "anchor_at": t0,
        "candles_15m": {},
        "rank_tickers": [],
        "staged": {},
        "baseline_enrichments": ["IDUSDT"],
        "deep": {"published": []},
    }
    meta = write_scout_evidence(evidence_dir, t0, "scan-live-schema", ev)
    receipt = {
        "schema": "atlas-scout-slot-v1",
        "scheduled_at": t0.isoformat(),
        "scan_id": "scan-live-schema",
        "h1_evidence": meta,
        "staged_priority_shadow": {
            "policy": "scout-staged-priority-v1",
            "publication_enabled": False,
            "baseline": ["ORCAUSDT", "IDUSDT"],
            "challenger": ["ORCAUSDT", "FUSDT"],
            "added": ["FUSDT"],
            "displaced": ["IDUSDT"],
        },
    }
    slot = scout_slot(t0)
    (receipts_dir / f"{slot:03d}.json").write_text(json.dumps(receipt), encoding="utf-8")

    rep = audit_phase1_scout_holdout(receipts_dir, evidence_dir)
    assert rep["verification_summary"]["displacement_ticks"] == 1
    assert rep["verification_summary"]["total_baseline_probes_displaced"] == 1
    assert len(rep["displacement_events"]) == 1
    assert rep["displacement_events"][0]["added"] == ["FUSDT"]
    assert rep["displacement_events"][0]["displaced"][0]["symbol"] == "IDUSDT"
