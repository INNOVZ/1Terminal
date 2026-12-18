"""Tests for replayable T10 configuration capture and immutable Radar decision evidence."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

from algotrader.api import portal
from algotrader.application.scan_recording import (
    screening_configuration,
    supported_screening_configuration,
)
from algotrader.config import Settings
from algotrader.domain.models import Quote, Venue
from algotrader.domain.radar_insights import (
    build_decision_evidence_record,
    infer_publication_route,
    record_radar_publication,
)
from tests.conftest import make_instrument

NOW = datetime(2026, 12, 18, 17, 0, tzinfo=UTC)
INST = make_instrument(symbol="TESTUSDT", venue=Venue.BINANCE_USDM)
QUOTE = Quote(INST.id, Decimal("99.90"), Decimal("100.10"), Decimal("100.00"), Decimal("5000000"), NOW)


def test_t10_flag_produces_distinct_screening_configuration_and_allowlist() -> None:
    s_off = Settings(
        _env_file=None,
        kinetic_ignition_v33_enabled=True,
        t10_direct_admission_enabled=False,
    )
    s_on = Settings(
        _env_file=None,
        kinetic_ignition_v33_enabled=True,
        t10_direct_admission_enabled=True,
    )
    cfg_off = screening_configuration(s_off)
    cfg_on = screening_configuration(s_on)

    assert cfg_off != cfg_on
    assert "t10_direct_admission_enabled" not in cfg_off
    assert cfg_on["t10_direct_admission_enabled"] is True

    assert supported_screening_configuration(cfg_off, allow_kinetic_v33=True) is True
    assert supported_screening_configuration(cfg_on, allow_kinetic_v33=True, allow_t10=False) is False
    assert supported_screening_configuration(cfg_on, allow_kinetic_v33=True, allow_t10=True) is True


def test_decision_evidence_record_captures_route_quote_bracket_gates_t10_and_invalidation_separation() -> None:
    direct_candidate = {
        "symbol": "TESTUSDT",
        "direction": "long",
        "setup_label": "VCP_COMPRESSION_LONG",
        "suggested_entry": "100.00",
        "breakout_trigger": "101.00",
        "suggested_stop": "95.00",
        "suggested_targets": ["108.00", "114.00", "120.00"],
        "gates_passed": 5,
        "gates_total": 5,
        "checklist": [{"title": f"G{i}", "passed": True, "detail": "ok"} for i in range(1, 6)],
        "t10_admission_receipt": {
            "enabled": True,
            "evaluated": True,
            "passed": True,
            "rs6_pp": "4.20",
            "va6_ratio": "1.65",
            "reason": "t10_direct_confirmed(rs6=4.20,va6=1.65)",
        },
    }
    record_radar_publication(direct_candidate, QUOTE, NOW, "scan-uuid-1", publication_route="direct_core")

    fresh_event = {
        "symbol": "TESTUSDT",
        "at": NOW.isoformat(),
        "state": "FRESH_COIL",
        "retained": True,
        "reason": "new_setup",
        "candidate": direct_candidate,
    }
    rec = build_decision_evidence_record(fresh_event, t10_enabled=True, default_route="direct_core")
    assert rec["schema"] == "atlas-decision-evidence-v1"
    assert rec["publication_route"] == "direct_core"
    assert rec["episode_id"] == direct_candidate["radar_signal"]["episode_id"]
    assert rec["first_eligible_quote"] == {
        "bid": "99.90",
        "ask": "100.10",
        "mid": "100.00",
        "observed_at": NOW.isoformat(),
        "source": "binance_usdm_bid_ask_midpoint",
    }
    assert rec["immutable_bracket"] == {
        "direction": "long",
        "entry": "100.00",
        "trigger": "101.00",
        "stop": "95.00",
        "target_1": "108.00",
        "target_2": "114.00",
        "target_3": "120.00",
    }
    assert rec["gate_outcomes"]["passed"] == 5
    assert rec["gate_outcomes"]["total"] == 5
    assert rec["t10_receipt"]["passed"] is True
    assert rec["t10_receipt"]["rs6_pp"] == "4.20"
    assert rec["invalidation_verdict"] is None
    assert rec["trade_path_verdict"] == "separate_frozen_bracket_evaluation"

    # Hard invalidation explicitly separates invalidation_verdict from frozen-bracket trade_path_verdict
    inv_event = {
        "symbol": "TESTUSDT",
        "at": NOW.isoformat(),
        "state": "HARD_INVALIDATED",
        "retained": False,
        "reason": "structural_gate_failed:Trend Baseline",
        "candidate": direct_candidate,
    }
    inv_rec = build_decision_evidence_record(inv_event, t10_enabled=True, default_route="direct_core")
    assert inv_rec["invalidation_verdict"] is not None
    assert inv_rec["invalidation_verdict"]["state"] == "HARD_INVALIDATED"
    assert inv_rec["invalidation_verdict"]["reason"] == "structural_gate_failed:Trend Baseline"
    assert inv_rec["trade_path_verdict"] == "separate_frozen_bracket_evaluation"

    # Scout route differentiation
    assert infer_publication_route({"coil_graduation_evidence": {"verified": True}}) == "scout_g2_graduation"
    assert infer_publication_route({"requalification_evidence": {"source": "scout"}}) == "scout_requalification"
    assert infer_publication_route({"radar_signal": {"route": "scout", "scan_id": "scout-1"}}) == "scout_promotion"


async def test_portal_radar_events_envelope_persists_source_hash_t10_config_and_evidence(
    monkeypatch,
    tmp_path,
) -> None:
    now = datetime.now(UTC)
    settings = Settings(
        _env_file=None,
        kinetic_ignition_v33_enabled=True,
        t10_direct_admission_enabled=True,
    )
    row = {
        "symbol": "TESTUSDT",
        "direction": "long",
        "setup_label": "VCP_COMPRESSION_LONG",
        "evaluated_at": now.isoformat(),
        "current_price": "100.00",
        "suggested_entry": "100.00",
        "suggested_stop": "95.00",
        "suggested_targets": ["108.00", "114.00"],
        "checklist": [{"title": str(i), "passed": True} for i in range(5)],
        "candles": [{"time": 1}],
        "radar_data_status": "current",
        "t10_admission_receipt": {
            "enabled": True,
            "evaluated": True,
            "passed": True,
            "rs6_pp": "3.10",
            "va6_ratio": "1.40",
            "reason": "t10_direct_confirmed(rs6=3.10,va6=1.40)",
        },
    }

    class _Opp:
        instrument = INST
        checklist = [(str(i), True, "ok") for i in range(5)]
        macro_narrative = "fixture"

        def as_dict(self):
            return dict(row)

    runtime = SimpleNamespace(
        settings=settings,
        futures_market=object(),
        run_crypto_scan=AsyncMock(
            return_value=SimpleNamespace(
                opportunities=[_Opp()],
                counts={},
                receipt=SimpleNamespace(scan_id="scan-t10-1", as_dict=lambda: {}),
            )
        ),
    )

    async def reconcile(**kwargs):
        kwargs["quote_sink"]["TESTUSDT"] = replace(QUOTE, observed_at=datetime.now(UTC))
        return []

    written: list[tuple[str, dict]] = []

    def fake_write(path, payload):
        written.append((str(path), payload))

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(portal, "get_portal_runtime", AsyncMock(return_value=runtime))
    monkeypatch.setattr(portal, "reconcile_radar_cohort", reconcile)
    monkeypatch.setattr(portal, "_screener_cache", {})
    monkeypatch.setattr(portal, "_cache_timestamp", None)
    monkeypatch.setattr(portal, "_episode_roster", [])
    monkeypatch.setattr(portal, "_cached_process_source_hash", None)
    monkeypatch.setattr(portal, "atomic_write_json", fake_write)

    res = await portal._do_crypto_screen()
    assert res["radar_audit_status"] == "persisted"

    event_files = [payload for path, payload in written if "radar_events" in path]
    assert len(event_files) == 1
    envelope = event_files[0]
    assert envelope["source_hash"]
    assert envelope["screening_configuration"]["t10_direct_admission_enabled"] is True
    assert len(envelope["events"]) == 1
    ev = envelope["events"][0]
    assert ev["evidence_record"]["publication_route"] == "direct_core"
    assert ev["evidence_record"]["first_eligible_quote"]["ask"] == "100.10"
    assert ev["evidence_record"]["t10_receipt"]["passed"] is True
