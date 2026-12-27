import assert from "node:assert/strict";
import test from "node:test";
import {
  isPbuMainWatchlistEpisode,
  isPbuMainWatchlistStage,
  pbuBreakdownLevel,
  pbuEffectiveChecklist,
  pbuEffectiveTargets,
  pbuStageChecklist,
  pbuWatchlistStatusLabel,
  rankPbuWatchlistCards,
} from "../app/lib/pbuEpisode.ts";

test("PBU breakdown status describes the observed trigger independently of Radar qualification", () => {
  assert.equal(pbuWatchlistStatusLabel("breakdown_observed"), "1H breakdown observed");
  assert.equal(
    pbuWatchlistStatusLabel("eligible_for_shadow_recheck"),
    "1H breakdown confirmed · Radar qualification pending",
  );
});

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

test("PBU chart uses only the recorded level for an enrolled episode", () => {
  const stage = { projected_trigger: 0.99 };
  assert.equal(pbuBreakdownLevel(undefined, stage), 0.99);
  assert.equal(pbuBreakdownLevel(baseEpisode, stage), 0.975);
  assert.equal(pbuBreakdownLevel({ ...baseEpisode, breakdown_trigger: null }, stage), undefined);
  assert.equal(pbuBreakdownLevel({ ...baseEpisode, breakdown_trigger: { price: "NaN" } }), undefined);
});

test("PBU Watchlist ranks frozen, staged, and legacy Watchlist cards and excludes SHADOW_ONLY, expired, and Radar symbols", () => {
  const now = Date.parse("2026-12-04T11:00:00Z");
  const active = { ...baseEpisode, radar_lane: "WATCHLIST", symbol: "MARSCOINUSDT" };
  const legacyWatchlist = { ...active, episode_id: "legacy-wl", symbol: "LITUSDT", breakdown_trigger: null };
  const shadowOnly = { ...active, episode_id: "shadow-low-pump", symbol: "ARBUSDT", radar_lane: "SHADOW_ONLY" };
  const staged = {
    symbol: "MEMEUSDT", stage: "exhaustion_staging", reason: "awaiting_ordered_ema20_retest",
    radar_lane: "WATCHLIST", conviction_tier: "tier_a", pre_peak_pump_pct: 121.5,
    observed_at: "2026-12-04T10:00:00Z", expires_at: "2026-12-04T11:15:00Z", projected_trigger: 0.0003594,
  };
  const expired = { ...active, symbol: "EXPIREDUSDT", expires_at: "2026-12-04T11:00:00Z" };
  const alreadyOnRadar = { ...active, symbol: "RADARUSDT" };
  const repeatedStage = { ...staged, symbol: active.symbol };
  const cards = rankPbuWatchlistCards(
    [shadowOnly, legacyWatchlist, expired, alreadyOnRadar, active], [staged, repeatedStage], ["radarusdt"], now,
  );
  assert.deepEqual(cards.map(({ kind, symbol }) => [kind, symbol]), [
    ["active", "MARSCOINUSDT"], ["staged", "MEMEUSDT"], ["active", "LITUSDT"],
  ]);
});

test("legacy staging checklist cannot imply automatic Radar publication", () => {
  const [gate] = pbuStageChecklist({ checklist: [{
    title: "Radar Unwind Graduation", passed: true, status: "passed", detail: "Graduates immediately",
  }] });
  assert.equal(gate.title, "Independent Radar Qualification");
  assert.equal(gate.passed, false);
  assert.equal(gate.status, "unknown");
});

test("pbuEffectiveTargets derives strictly ordered 1R/2R/3R short ladder when backend targets absent", () => {
  const targets = pbuEffectiveTargets(baseEpisode);
  assert.equal(targets.length, 3);
  assert.ok(Math.abs(targets[0] - 0.9) < 1e-9);
  assert.ok(Math.abs(targets[1] - 0.8) < 1e-9);
  assert.ok(Math.abs(targets[2] - 0.7) < 1e-9);
});

test("PBU Watchlist requires explicit authority and rejects legacy Radar projections", () => {
  assert.equal(isPbuMainWatchlistEpisode(baseEpisode), false);
  const watch = { ...baseEpisode, radar_lane: "WATCHLIST" };
  assert.equal(isPbuMainWatchlistEpisode(watch), true);
  assert.equal(isPbuMainWatchlistEpisode({ ...watch, coverage_complete: false }), false);
  assert.equal(isPbuMainWatchlistEpisode({ ...watch, radar_lane: "ON_RADAR" }), false);
  assert.equal(isPbuMainWatchlistEpisode({ ...watch, state: "target_reached" }), false);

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
    false,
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
  const legacy = pbuEffectiveChecklist({
    ...baseEpisode, pre_peak_pump_pct: 19.11, htf_pump_14d_pct: 69.06,
    breakdown_observation: { close_price: "0.97" },
  });
  assert.equal(legacy[2].passed, false);
  assert.equal(legacy[4].passed, false);
  assert.match(legacy[4].detail, /Radar qualification pending/);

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

test("dead-cat bounces below +15% net 72h pump are excluded from Watchlist sidebar", () => {
  const now = Date.parse("2026-12-07T14:05:00+00:00");
  const dcbEpisode = {
    ...baseEpisode,
    episode_id: "xpl-dcb",
    symbol: "XPLUSDT",
    enrolled_at: "2026-12-07T13:03:00+00:00",
    expires_at: "2026-12-08T13:03:00+00:00",
    updated_at: "2026-12-07T14:03:00+00:00",
    pre_peak_pump_pct: 20.9,
    net_pump_vs_72h_open_pct: -39.7,
    radar_lane: "WATCHLIST",
  };
  const trueBlowoffEpisode = {
    ...baseEpisode,
    episode_id: "strk-true",
    symbol: "STRKUSDT",
    enrolled_at: "2026-12-07T13:03:00+00:00",
    expires_at: "2026-12-08T13:03:00+00:00",
    updated_at: "2026-12-07T14:03:00+00:00",
    pre_peak_pump_pct: 65.0,
    net_pump_vs_72h_open_pct: 48.0,
    radar_lane: "WATCHLIST",
  };
  const dcbStage = {
    symbol: "EVAAUSDT",
    stage: "exhaustion_staging",
    reason: "awaiting_ordered_ema20_retest",
    observed_at: "2026-12-07T14:03:00+00:00",
    expires_at: "2026-12-07T15:18:00+00:00",
    radar_lane: "WATCHLIST",
    conviction_tier: "tier_a",
    pre_peak_pump_pct: 97.3,
    net_pump_vs_72h_open_pct: -69.3,
    below_ema80: true,
    volume_decay_ratio: 0.37,
    rsi_1h: 37.8,
    drawdown_from_peak_pct: -28.7,
    rel_ret_6h_vs_btc: -6.2,
    last_price: 0.434,
    ema20_1h: 0.445,
  };
  assert.equal(isPbuMainWatchlistEpisode(dcbEpisode), false);
  assert.equal(isPbuMainWatchlistEpisode(trueBlowoffEpisode), true);
  assert.equal(isPbuMainWatchlistStage(dcbStage), false);
  const cards = rankPbuWatchlistCards([dcbEpisode, trueBlowoffEpisode], [dcbStage], [], now);
  assert.deepEqual(cards.map((c) => c.symbol), ["STRKUSDT"]);
});

test("v4.2 unifies TIER B blow-offs onto Watchlist and blocks stale lower-highs (peak_vs_98h < 0.90)", () => {
  const tierBStage = {
    symbol: "GIGGLEUSDT",
    stage: "exhaustion_staging",
    reason: "awaiting_ordered_ema20_retest",
    observed_at: "2026-12-17T05:00:00+00:00",
    expires_at: "2026-12-17T06:15:00+00:00",
    radar_lane: "WATCHLIST",
    conviction_tier: "tier_b",
    pre_peak_pump_pct: 40.9,
    net_pump_vs_72h_open_pct: 39.95,
    peak_vs_98h_high_ratio: 1.0,
    below_ema80: false,
    volume_decay_ratio: 1.45,
    rsi_1h: 44.0,
    drawdown_from_peak_pct: -24.0,
    rel_ret_6h_vs_btc: -2.0,
    last_price: 1.0,
    ema20_1h: 1.04,
  };
  assert.equal(isPbuMainWatchlistStage(tierBStage), true);
  // MIRAUSDT specimen: net72 >= +15% but peak_vs_98h_high_ratio = 0.6026 (< 0.90) -> excluded!
  assert.equal(isPbuMainWatchlistStage({ ...tierBStage, symbol: "MIRAUSDT", peak_vs_98h_high_ratio: 0.6026 }), false);
  assert.equal(
    isPbuMainWatchlistEpisode({ ...baseEpisode, symbol: "MIRAUSDT", radar_lane: "WATCHLIST", peak_vs_98h_high_ratio: 0.6026 }),
    false,
  );
  assert.equal(
    isPbuMainWatchlistEpisode({ ...baseEpisode, symbol: "SKYAIUSDT", conviction_tier: "tier_b", radar_lane: "WATCHLIST", peak_vs_98h_high_ratio: 1.0 }),
    true,
  );
});

test("Active PBU shorts stay on Watchlist sidebar until T1 (1.0R) is reached", () => {
  // baseEpisode has entry=1.0, stop=1.1, target=0.8 -> T1 = 0.9
  const preT1Winner = {
    ...baseEpisode,
    symbol: "MOVEUSDT",
    radar_lane: "SHADOW_ONLY",
    graduation_reason: "remaining_net_rr_below_1_25",
    latest_price: 0.94,
    partial_t1_armed: false,
    net_pump_vs_72h_open_pct: 52.45,
    peak_vs_98h_high_ratio: 1.0,
  };
  assert.equal(isPbuMainWatchlistEpisode(preT1Winner), true);
  // Once T1 (0.9) is touched or partial_t1_armed is true, auto-hide from Watchlist sidebar.
  assert.equal(isPbuMainWatchlistEpisode({ ...preT1Winner, partial_t1_armed: true }), false);
  assert.equal(isPbuMainWatchlistEpisode({ ...preT1Winner, latest_price: 0.90 }), false);
  assert.equal(isPbuMainWatchlistEpisode({ ...preT1Winner, latest_price: 0.85 }), false);
  // Underwater or stopped-out price (>= entry) must never qualify as a pre-T1 running winner.
  assert.equal(isPbuMainWatchlistEpisode({ ...preT1Winner, latest_price: 1.00 }), false);
  assert.equal(isPbuMainWatchlistEpisode({ ...preT1Winner, latest_price: 1.12 }), false);
  // Other SHADOW_ONLY reasons (adverse squeeze, prior policy) remain hidden.
  assert.equal(
    isPbuMainWatchlistEpisode({ ...preT1Winner, graduation_reason: "adverse_squeeze_over_0_5r" }),
    false,
  );
  assert.equal(
    isPbuMainWatchlistEpisode({ ...preT1Winner, graduation_reason: "coverage_or_policy_ineligible" }),
    false,
  );
});
