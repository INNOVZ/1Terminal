from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from algotrader.api import portal
from algotrader.config import Settings
from algotrader.infrastructure.scan_archive import LocalScanArchive
from scripts.research_pbu_capture_once import capture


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

    receipt = await capture()
    assert events == ["short_watch", "pbu", "scan"]
    assert receipt["baseline_complete"] is complete
    assert receipt["captured_pbu_signals"] == 1
    assert receipt["shorts"] == 1
    stop.assert_awaited_once()
