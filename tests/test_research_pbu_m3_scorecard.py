"""Tests for the offline M3a / M3b / M3c PBU prospective audit scorecard."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from algotrader.domain.post_blowoff_unwind_watch import DEFAULT_PBU_POLICY
from scripts.research_pbu_m3_scorecard import (
    M3A_MIN_PAIRED,
    build_m3_scorecard,
    load_episodes,
)


def _make_episode(
    idx: int,
    *,
    tier: str = "tier_a",
    pump_pct: float = 45.0,
    rs6: float = -4.0,
    state: str = "target_reached",
    base_r: float | None = 1.5,
    be_r: float | None = 1.4,
    p50_r: float | None = 1.2,
    p33_r: float | None = 1.35,
    rvol_12h: float | None = 0.9,
    macd_hist_1h: float | None = -0.05,
    funding: float | None = None,
    oi_4h: float | None = None,
    taker_1h: float | None = None,
    missing_reason: str | None = None,
) -> dict[str, Any]:
    enrolled = datetime(2026, 12, 1, 0, 0, tzinfo=UTC) + timedelta(hours=idx)
    resolved = enrolled + timedelta(hours=6) if state != "watching" else None
    ep: dict[str, Any] = {
        "episode_id": f"ep-{idx:03d}",
        "symbol": f"COIN{idx}USDT",
        "policy_version": DEFAULT_PBU_POLICY.version,
        "state": state,
        "enrolled_at": enrolled.isoformat(),
        "resolved_at": resolved.isoformat() if resolved else None,
        "conviction_tier": tier,
        "pre_peak_pump_pct": pump_pct,
        "rel_ret_6h_vs_btc": rs6,
        "hours_since_peak": 12.0,
        "rsi_1h": 40.0,
        "risk_pct": 12.0,
        "breakdown_rvol_12h": rvol_12h,
        "macd_hist_1h": macd_hist_1h,
        "realized_r": base_r,
        "be_simulated_r": be_r,
        "partial_t1_be_simulated_r": p50_r,
        "partial_t1_075r_be_simulated_r": p33_r,
    }
    if any(v is not None for v in (funding, oi_4h, taker_1h, missing_reason)):
        ep["enrollment_derivatives"] = {
            "funding_rate": funding,
            "open_interest_change_1h": None,
            "open_interest_change_4h": oi_4h,
            "open_interest_change_24h": None,
            "taker_buy_sell_ratio_1h": taker_1h,
            "taker_buy_sell_ratio_4h": None,
            "degraded_telemetry": False,
            "missing_reason": missing_reason,
        }
    return ep


@pytest.mark.asyncio
async def test_m3_scorecard_selects_lowest_dd_arm_at_30_pairs_and_blocks_m4_without_m3b() -> None:
    episodes: list[dict[str, Any]] = []
    # 30 fully paired tier_a_blowoff episodes: 21 winners (70% WR) and 9 stops.
    # Make partial33_t1_075r_be have lower drawdown than baseline while passing WR>=60% and PF>=1.75.
    for i in range(M3A_MIN_PAIRED):
        is_loss = i in {2, 3, 4, 10, 11, 18, 19, 25, 26}
        if is_loss:
            episodes.append(
                _make_episode(
                    i,
                    state="stop_breached",
                    base_r=-1.0,
                    be_r=-1.0,
                    p50_r=-0.9,
                    p33_r=-0.6,
                    funding=-0.0012,
                    oi_4h=6.5,
                    taker_1h=1.18,
                )
            )
        else:
            episodes.append(
                _make_episode(
                    i,
                    state="target_reached",
                    base_r=1.8,
                    be_r=1.7,
                    p50_r=1.4,
                    p33_r=1.55,
                    funding=0.0002,
                    oi_4h=-3.2,
                    taker_1h=0.88,
                )
            )

    # Add 1 unpaired legacy episode (missing partial33) and 1 tier_b_blowoff episode.
    episodes.append(_make_episode(100, p33_r=None, p50_r=None))
    episodes.append(_make_episode(101, tier="tier_b", base_r=1.2, be_r=1.2, p50_r=1.1, p33_r=1.15))

    report = await build_m3_scorecard(episodes, archive_dir=None)
    m3a = report["m3a_exit_selection"]
    assert m3a["primary"]["resolved_count"] == 31
    assert m3a["primary"]["paired_measured_count"] == 30
    assert m3a["remaining_paired_for_threshold"] == 0
    assert m3a["gate_passed"] is True
    assert m3a["recommended_arm"] == "partial33_t1_075r_be"
    assert m3a["primary"]["paired_arms"]["partial33_t1_075r_be"]["wr_pct"] == 70.0
    assert m3a["primary"]["paired_arms"]["partial33_t1_075r_be"]["exit_ordered_max_dd"] < (
        m3a["primary"]["paired_arms"]["baseline"]["exit_ordered_max_dd"]
    )
    assert m3a["parallel_challengers_read_only"]["tier_b_blowoff"]["paired_measured_count"] == 1
    assert m3a["parallel_challengers_read_only"]["tier_a_rvol_12h_lt_1_2"]["paired_measured_count"] == 30
    assert m3a["parallel_challengers_read_only"]["tier_a_macd_hist_1h_lt_0"]["paired_measured_count"] == 30

    # M3c squeeze study has >= 5 stops and >= 5 winners with derivatives
    m3c_ta = report["m3c_derivatives_squeeze_study"]["tier_a_blowoff"]
    assert m3c_ta["sample_status"] == "ready_for_review"
    assert m3c_ta["stops"]["count"] == 9
    assert m3c_ta["positive_winners"]["count"] == 21
    assert m3c_ta["stops"]["metrics"]["funding_rate"]["median"] == -0.0012
    assert m3c_ta["positive_winners"]["metrics"]["open_interest_change_4h"]["median"] == -3.2

    # M4 gate MUST stay False because M3b archive was not supplied
    assert report["m3b_first_quote_radar_replay"]["gate_passed"] is False
    assert report["m4_promotion_gate"]["m4_promotion_ready"] is False
    assert any("M3b" in blocker for blocker in report["m4_promotion_gate"]["blockers"])


@pytest.mark.asyncio
async def test_m3_scorecard_pending_sample_and_json_loader(tmp_path: Path) -> None:
    snap = tmp_path / "pbu-watch.json"
    ep1 = _make_episode(1, base_r=1.2, be_r=1.2, p50_r=None, p33_r=None, missing_reason="snapshot_timeout")
    ep2 = _make_episode(2, state="watching", base_r=None, be_r=None, p50_r=None, p33_r=None)
    snap.write_text(
        __import__("json").dumps({"active": [ep2], "resolved": [ep1]}),
        encoding="utf-8",
    )
    loaded = load_episodes(pbu_json_path=snap)
    assert len(loaded) == 2
    report = await build_m3_scorecard(loaded, archive_dir=None)
    m3a = report["m3a_exit_selection"]
    assert m3a["status"] == "pending_sample"
    assert m3a["gate_passed"] is False
    assert m3a["primary"]["paired_measured_count"] == 0
    assert m3a["remaining_paired_for_threshold"] == M3A_MIN_PAIRED
    assert report["m3c_derivatives_squeeze_study"]["tier_a_blowoff"]["missing_reason_counts"] == {
        "snapshot_timeout": 1
    }
    assert report["m4_promotion_gate"]["m4_promotion_ready"] is False
