from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from algotrader.api import portal
from algotrader.config import Settings
from algotrader.infrastructure.scan_archive import LocalScanArchive
from scripts import research_pbu_capture_once as runner


async def test_hourly_capture_keeps_wall_clock_slots_after_a_slow_scan(monkeypatch, tmp_path):
    current = datetime(2026, 12, 4, 18, 23, tzinfo=UTC)
    starts, receipts = [], []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.astimezone(tz)

    async def sleep(seconds):
        nonlocal current
        current += timedelta(seconds=seconds)

    async def capture(*, include_diagnostics):
        nonlocal current
        assert include_diagnostics
        starts.append(current)
        current += timedelta(seconds=70)
        return {"scout_cycle_at": (starts[-1] + timedelta(seconds=8)).isoformat(), "baseline_complete": True}

    monkeypatch.setattr(runner, "datetime", Clock)
    monkeypatch.setattr(runner.asyncio, "sleep", sleep)
    monkeypatch.setattr(runner, "capture", capture)
    monkeypatch.setattr(runner, "MIN_FREE_BYTES", 0)
    monkeypatch.setattr(runner, "print_receipt", receipts.append)
    assert await runner.capture_hourly(tmp_path, 2) is True
    assert [(t.hour, t.minute) for t in starts] == [(19, 1), (20, 1)]
    assert [row["scout_delay_from_close_seconds"] for row in receipts[1:]] == [68, 68]


def test_dispositions_identify_a_late_enrollment_and_an_unobserved_breakdown():
    episode = {
        "episode_id": "late", "symbol": "BLESSUSDT", "enrolled_at": "2026-12-04T23:29:00+00:00",
        "conviction_tier": "tier_a", "pre_peak_pump_pct": 44.38,
        "breakdown_trigger": {"source_bars": [{"closed_at": "2026-12-04T22:59:59+00:00"}]},
    }
    [row] = runner.scout_dispositions([episode], {"episodes": [], "unavailable_episodes": {}})
    assert row["enrollment_delay_seconds"] == 1741
    assert row["reasons"] == ["rejection_outside_enrollment_window", "breakdown_not_observed"]
    assert row["archived"] is False


@pytest.mark.parametrize("complete", [False, True])
async def test_pbu_pilot_records_baseline_after_scout_and_closes_market_clients(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, complete: bool,
) -> None:
    scan_id = "f70c12da-90d9-4aff-989c-aedb03d603f6"
    events = []
    monkeypatch.setattr("algotrader.config.load_settings", lambda: Settings(research_archive_dir=tmp_path))

    async def short_watch():
        events.append("short_watch")

    async def pbu():
        events.append("pbu")
        return {"status": "ok", "enrolled_count": 1}

    async def scan(**kwargs):
        events.append("scan")
        assert kwargs == {"mode": "all", "min_score": 50.0, "max_symbols": 320}
        return {"data_status": "current", "scan_id": scan_id}

    def read_frame(self, requested_id):
        assert self.root == tmp_path and requested_id == scan_id
        return {
            "baseline_observed_at": "2026-12-04T12:00:03+00:00", "complete": complete, "episodes": [{}],
            "capture_overflow": 0, "active": [{"direction": "short"}, {"direction": "long"}],
        }

    monkeypatch.setattr(portal, "warm_screener_cache", lambda: None)
    stop = AsyncMock()
    monkeypatch.setattr(portal, "_run_short_watch_cycle", short_watch)
    monkeypatch.setattr(portal, "_run_pbu_watch_cycle", pbu)
    monkeypatch.setattr(portal, "_do_crypto_screen", scan)
    monkeypatch.setattr(portal, "stop_portal", stop)
    monkeypatch.setattr(LocalScanArchive, "read_pbu_handoff_frame", read_frame)

    receipt = await runner.capture()
    assert events == ["short_watch", "pbu", "scan"]
    assert receipt["baseline_complete"] is complete
    assert receipt["captured_pbu_signals"] == 1
    assert receipt["shorts"] == 1
    stop.assert_awaited_once()


def test_summarize_derivatives_coverage_maps_all_five_m2_buckets() -> None:
    summary = runner.summarize_derivatives_coverage(
        [
            {"status": "reused_baseline"},
            {"status": "captured"},
            {"status": "derivatives_or_quote_stale_or_unavailable"},
            {"status": "capture_window_ended"},
            {"status": "derivatives_timed_out"},
            {"status": "other_baseline_inputs_missing"},
        ],
        deferred=2,
    )
    assert summary == {
        "reused": 1,
        "captured": 1,
        "stale": 2,
        "unavailable": 2,
        "deferred": 2,
        "verified_count": 2,
        "total_eligible": 8,
        "verified_coverage_pct": 25.0,
    }
