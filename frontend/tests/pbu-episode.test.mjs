import assert from "node:assert/strict";
import test from "node:test";
import {
  isPbuRadarGraduated,
  pbuEffectiveChecklist,
  pbuEffectiveTargets,
  pbuStageChecklist,
} from "../app/lib/pbuEpisode.ts";

const baseEpisode = {
  episode_id: "ep-1",
  symbol: "EVAAUSDT",
  base_asset: "EVAA",
  direction: "short",
  shadow_only: true,
  track: "fast_blowoff_failure",
  state: "watching",
  enrolled_at: "2026-12-04T10:00:00+00:00",
  expires_at: "2026-12-05T10:00:00+00:00",
  updated_at: "2026-12-04T11:00:00+00:00",
  entry_price: 1.0,
  stop_price: 1.1,
  target_price: 0.8,
  risk_pct: 10.0,
  breakdown_rvol_12h: 1.25,
  peak_price: 1.8,
  hours_since_peak: 8,
  pre_peak_pump_pct: 80.0,
  volume_decay_ratio: 0.55,
  rsi_1h: 41.2,
  conviction_tier: "tier_a",
  rel_ret_6h_vs_btc: -5.2,
  below_ema80: true,
  prior_staging_cycles: 2,
  be_stop_armed: false,
  be_simulated_r: null,
  drawdown_from_peak_pct: -44.4,
  quote_volume_24h: 55000000,
  latest_price: 0.96,
  current_return_pct: 4.0,
  peak_mfe_pct: 5.0,
  worst_mae_pct: -1.0,
  resolved_at: null,
  resolved_price: null,
  resolved_return_pct: null,
  realized_r: null,
  resolution_reason: null,
  coverage_complete: true,
  coverage_gap_reason: null,
  policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
  breakdown_trigger: {
    price: "0.9750",
    price_tick: "0.0001",
    retest_ema20: "1.0300",
    frozen_at: "2026-12-04T10:00:00+00:00",
    rule_version: "ordered-retest-floor-1h-close-v1",
    source_bars: [],
  },
  breakdown_observation: null,
};

test("pbuEffectiveTargets derives strictly ordered 1R/2R/3R short ladder when backend targets absent", () => {
  const targets = pbuEffectiveTargets(baseEpisode);
  assert.equal(targets.length, 3);
  assert.ok(Math.abs(targets[0] - 0.9) < 1e-9);
  assert.ok(Math.abs(targets[1] - 0.8) < 1e-9);
  assert.ok(Math.abs(targets[2] - 0.7) < 1e-9);
});

test("isPbuRadarGraduated keeps pre-breakdown episodes in Watchlist and graduates confirmed breakdowns to Radar", () => {
  assert.equal(isPbuRadarGraduated(baseEpisode), false);
  const graduated = {
    ...baseEpisode,
    radar_lane: "ON_RADAR",
    breakdown_observation: {
      bar_closed_at: "2026-12-04T11:00:00+00:00",
      observed_at: "2026-12-04T11:00:05+00:00",
      close_price: "0.9680",
    },
  };
  assert.equal(isPbuRadarGraduated(graduated), true);
  assert.equal(isPbuRadarGraduated({ ...graduated, state: "target_reached" }), false);
});

test("pbuEffectiveChecklist and pbuStageChecklist return 5 explicit verification gates", () => {
  const preChecks = pbuEffectiveChecklist(baseEpisode, baseEpisode.policy_version);
  assert.equal(preChecks.length, 5);
  assert.equal(preChecks.filter((c) => c.passed).length, 4);
  assert.equal(preChecks[4].passed, false);

  const stageChecks = pbuStageChecklist({
    symbol: "MEMEUSDT",
    stage: "exhaustion_staging",
    reason: "awaiting_ordered_ema20_retest",
    observed_at: "2026-12-04T10:00:00+00:00",
    expires_at: "2026-12-04T11:15:00+00:00",
    projected_trigger: 0.0123,
  });
  assert.equal(stageChecks.length, 5);
  assert.equal(stageChecks[0].passed, true);
  assert.equal(stageChecks[1].passed, false);
  assert.equal(stageChecks[3].status, "unknown");
});
