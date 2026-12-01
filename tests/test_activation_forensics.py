"""Matched-time forensics must retain missing evidence and count both outcome classes."""

from scripts.research_activation_forensics import summarize


def record(symbol, ret48, issued="2026-11-15T12:00:00+00:00"):
    return {
        "symbol": symbol,
        "issued_at": issued,
        "opportunity": {"setup_label": "COIL_SPRING_LONG"},
        "outcomes": {
            "ret_24h_pct": 1,
            "ret_48h_pct": ret48,
            "mae_48h_pct": -3,
            "early_top10_within_initial_study_48h": symbol == "WIN",
        },
    }


def test_exact_matching_does_not_replace_missing_decision_with_later_evidence():
    baseline = {
        "first_alert_records": {
            "kinetic": [record("WIN", 10), record("LOSE", -5), record("MISSING", None)]
        },
        "rolling_study_402_frames": {"v33_radar_summary": {}},
    }
    challenger = {
        "first_alert_records": {"kinetic": [record("LOSE", -5)]},
        "rolling_study_402_frames": {"v33_radar_summary": {}},
    }
    traces = [
        {
            "symbol": s,
            "family_label": "COIL_SPRING_LONG",
            "observed_at": "2026-11-15T12:00:00+00:00",
            "evidence": {
                "lane": "WATCHLIST_COIL",
                "checks": {"price_confirmation": False, "flow": True},
            },
        }
        for s in ("WIN", "LOSE")
    ]
    traces.append(
        {
            "symbol": "MISSING",
            "family_label": "COIL_SPRING_LONG",
            "observed_at": "2026-11-15T13:00:00+00:00",
            "evidence": {"lane": "ON_RADAR", "checks": {"flow": True}},
        }
    )
    result = summarize(traces, baseline, challenger)
    assert result["exact_matches"] == 2
    assert result["baseline_winner_blockers"] == {"price_confirmation": 1}
    assert result["baseline_loser_blockers"] == {"price_confirmation": 1}
    missing = next(r for r in result["rows"] if r["symbol"] == "MISSING")
    assert missing["matched_cutoff_status"] == "unavailable"
    assert missing["first_cutoff_evidence"] is None
    assert missing["first_later_family_confirmation"]["observed_at"] == "2026-11-15T13:00:00+00:00"
    assert result["claims"]["predictive_uplift"] is None


def test_family_mismatch_cannot_supply_a_baseline_decision():
    baseline = {
        "first_alert_records": {"kinetic": [record("WIN", 10)]},
        "rolling_study_402_frames": {"v33_radar_summary": {}},
    }
    challenger = {
        "first_alert_records": {"kinetic": []},
        "rolling_study_402_frames": {"v33_radar_summary": {}},
    }
    traces = [
        {
            "symbol": "WIN",
            "family_label": "MOMENTUM_EMERGING_LONG",
            "observed_at": "2026-11-15T12:00:00+00:00",
            "evidence": {"lane": "ON_RADAR", "checks": {"flow": True}},
        }
    ]
    assert summarize(traces, baseline, challenger)["exact_matches"] == 0
