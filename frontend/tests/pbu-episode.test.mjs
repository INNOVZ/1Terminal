import assert from "node:assert/strict";
import test from "node:test";
import {
  isPbuMainWatchlistEpisode,
  isPbuMainWatchlistStage,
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

test("isPbuRadarGraduated & isPbuMainWatchlist* separate Radar, coiled Watchlist, and capitulated/shadow noise", () => {
  assert.equal(isPbuRadarGraduated(baseEpisode), false);
  assert.equal(isPbuMainWatchlistEpisode(baseEpisode), true);
  assert.equal(isPbuMainWatchlistEpisode({ ...baseEpisode, radar_lane: "SHADOW_ONLY" }), false);
  assert.equal(isPbuMainWatchlistEpisode({ ...baseEpisode, breakdown_trigger: null }), false);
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
  assert.equal(isPbuMainWatchlistEpisode(graduated), false);
  assert.equal(isPbuRadarGraduated({ ...graduated, state: "target_reached" }), false);

  assert.equal(
    isPbuMainWatchlistStage({
      symbol: "MAGMAUSDT",
      stage: "exhaustion_staging",
      reason: "awaiting_ordered_ema20_retest",
      observed_at: "2026-12-04T10:00:00+00:00",
      expires_at: "2026-12-04T11:15:00+00:00",
      radar_lane: "WATCHLIST",
      conviction_tier: "tier_a",
      pre_peak_pump_pct: 28.6,
      below_ema80: true,
      volume_decay_ratio: 0.152,
      rsi_1h: 41.1,
      drawdown_from_peak_pct: -23.0,
      rel_ret_6h_vs_btc: -0.62,
      last_price: 0.2307,
      ema20_1h: 0.2383,
    }),
    true,
  );
  assert.equal(
    isPbuMainWatchlistStage({
      symbol: "EULUSDT",
      stage: "exhaustion_staging",
      reason: "awaiting_ordered_ema20_retest",
      observed_at: "2026-12-04T10:00:00+00:00",
      expires_at: "2026-12-04T11:15:00+00:00",
      radar_lane: "WATCHLIST",
      conviction_tier: "tier_a",
      pre_peak_pump_pct: 3.9,
      htf_pump_14d_pct: 129.1,
      below_ema80: true,
      volume_decay_ratio: 0.42,
      rsi_1h: 39.0,
      drawdown_from_peak_pct: -27.0,
      rel_ret_6h_vs_btc: -1.2,
      last_price: 1.0,
      ema20_1h: 1.04,
    }),
    true,
  );
  assert.equal(
    isPbuMainWatchlistStage({
      symbol: "GRAMUSDT",
      stage: "exhaustion_staging",
      reason: "awaiting_ordered_ema20_retest",
      observed_at: "2026-12-04T10:00:00+00:00",
      expires_at: "2026-12-04T11:15:00+00:00",
      conviction_tier: "tier_a",
      pre_peak_pump_pct: 5.5,
      htf_pump_14d_pct: 12.0,
      below_ema80: true,
      volume_decay_ratio: 0.376,
      rsi_1h: 34.3,
      drawdown_from_peak_pct: -18.4,
      last_price: 0.8255,
      ema20_1h: 0.8415,
    }),
    false,
  );
  assert.equal(
    isPbuMainWatchlistStage({
      symbol: "AIAUSDT",
      stage: "exhaustion_staging",
      reason: "oversold_awaiting_bounce",
      observed_at: "2026-12-04T10:00:00+00:00",
      expires_at: "2026-12-04T11:15:00+00:00",
      rsi_1h: 18.6,
      drawdown_from_peak_pct: -55.7,
      last_price: 0.03096,
      ema20_1h: 0.03699,
    }),
    false,
  );
  assert.equal(
    isPbuMainWatchlistStage({
      symbol: "BULLAUSDT",
      stage: "early_watch",
      reason: "early_watch_above_htf_trend",
      observed_at: "2026-12-04T10:00:00+00:00",
      expires_at: "2026-12-04T11:15:00+00:00",
      radar_lane: "SHADOW_ONLY",
    }),
    false,
  );
});

test("pbuEffectiveChecklist and pbuStageChecklist return 5 explicit verification gates", () => {
  const preChecks = pbuEffectiveChecklist(baseEpisode, baseEpisode.policy_version);
  assert.equal(preChecks.length, 5);
  assert.equal(preChecks.filter((c) => c.passed).length, 4);
  assert.equal(preChecks[4].passed, false);

  const stageChecks = pbuStageChecklist({
    symbol: "MAGMAUSDT",
    stage: "exhaustion_staging",
    reason: "awaiting_ordered_ema20_retest",
    observed_at: "2026-12-04T10:00:00+00:00",
    expires_at: "2026-12-04T11:15:00+00:00",
    projected_trigger: 0.2245,
  });
  assert.equal(stageChecks.length, 5);
  assert.equal(stageChecks[0].passed, true);
  assert.equal(stageChecks[1].passed, false);
  assert.equal(stageChecks[3].status, "unknown");
});
