import test from "node:test";
import assert from "node:assert/strict";

import {
  filterActiveWatchEpisodes,
  filterResolvedEpisodes,
  formatWatchlistGateBadge,
  isArmedOrRadarWatchEpisode,
  isFocusWatchlistEpisode,
  isLaggardWatchEpisode,
  isLeadershipFlowFresh,
  isTransientUnknownTelemetryEpisode,
  isUntriggeredWatchlistCancellation,
  partitionWatchlistFocus,
  resolveOutcomeDisplay,
  resolveRadarLineage,
} from "../app/lib/autoWatchLedger.ts";

const OG_UNTRIGGERED = {
  symbol: "OGUSDT",
  status: "HARD_INVALIDATED",
  radar_presence: "EVICTED_FROM_RADAR",
  execution_mode: "BREAKOUT_TRIGGER",
  retest_touched: false,
  breakout_touched: false,
  graduation_count: 0,
  origin_lane: "WATCHLIST_COIL",
  is_untriggered_watchlist_cancellation: true,
  radar_lineage: "WATCHLIST_STAGED",
  resolution_reason: "watchlist_dead_coil_drawdown",
  invalidation_category: "structural",
};

const XVG_UNTRIGGERED_STOP = {
  symbol: "XVGUSDT",
  status: "STOP_BREACHED",
  radar_presence: "EVICTED_FROM_RADAR",
  execution_mode: "BREAKOUT_TRIGGER",
  retest_touched: false,
  breakout_touched: false,
  graduation_count: 0,
  origin_lane: "WATCHLIST_COIL",
  radar_lineage: "WATCHLIST_STAGED",
  resolution_reason: "invalidation_stop_breached",
};

const HYPE_GRADUATED = {
  symbol: "HYPEUSDT",
  status: "TARGET_REACHED",
  radar_presence: "EVICTED_FROM_RADAR",
  execution_mode: "BREAKOUT_TRIGGER",
  retest_touched: false,
  breakout_touched: true,
  graduation_count: 1,
  origin_lane: "WATCHLIST_COIL",
  is_untriggered_watchlist_cancellation: false,
  radar_lineage: "GRADUATED_G2",
  resolution_reason: "target_1_reached",
};

const SFP_TIME_EXIT = {
  symbol: "SFPUSDT",
  status: "EXPIRED_48H",
  radar_presence: "EVICTED_FROM_RADAR",
  execution_mode: "RETEST_ACCUMULATION",
  retest_touched: false,
  breakout_touched: false,
  graduation_count: 0,
  origin_lane: "ON_RADAR",
  is_untriggered_watchlist_cancellation: false,
  radar_lineage: "EVICTED_FROM_RADAR",
  resolution_reason: "max_retention_age_exceeded",
  measurement_status: "retention_exit_measured",
};

const PHA_ON_RADAR = {
  symbol: "PHAUSDT",
  status: "TARGET_REACHED",
  radar_presence: "ON_RADAR",
  execution_mode: "BREAKOUT_TRIGGER",
  retest_touched: false,
  breakout_touched: true,
  graduation_count: 0,
  origin_lane: "ON_RADAR",
  is_untriggered_watchlist_cancellation: false,
  radar_lineage: "ON_RADAR",
  resolution_reason: "target_1_reached",
};

test("separates untriggered Watchlist coil cancellations from executed/triggered trade ledger", () => {
  assert.equal(isUntriggeredWatchlistCancellation(OG_UNTRIGGERED), true);
  assert.equal(isUntriggeredWatchlistCancellation(XVG_UNTRIGGERED_STOP), true);
  assert.equal(isUntriggeredWatchlistCancellation(HYPE_GRADUATED), false);
  assert.equal(isUntriggeredWatchlistCancellation(SFP_TIME_EXIT), false);
  assert.equal(isUntriggeredWatchlistCancellation(PHA_ON_RADAR), false);

  const all = [OG_UNTRIGGERED, XVG_UNTRIGGERED_STOP, HYPE_GRADUATED, SFP_TIME_EXIT, PHA_ON_RADAR];
  const executed = filterResolvedEpisodes(all, "EXECUTED");
  assert.deepEqual(
    executed.map((e) => e.symbol),
    ["HYPEUSDT", "SFPUSDT", "PHAUSDT"],
  );
  assert.deepEqual(
    filterResolvedEpisodes(all, "STAGING_CANCELLED").map((e) => e.symbol),
    ["OGUSDT", "XVGUSDT"],
  );
  assert.deepEqual(
    filterResolvedEpisodes(all, "STOP_BREACHED").map((e) => e.symbol),
    [],
  );
  assert.deepEqual(
    filterResolvedEpisodes(all, "ALL").map((e) => e.symbol),
    ["OGUSDT", "XVGUSDT", "HYPEUSDT", "SFPUSDT", "PHAUSDT"],
  );
});

test("displays clean outcome badges and Graduated (G2) Radar lineage", () => {
  const ogOutcome = resolveOutcomeDisplay(OG_UNTRIGGERED);
  assert.equal(ogOutcome.label, "STAGING CANCELLED");
  assert.equal(ogOutcome.sublabel, "untriggered coil");
  assert.equal(ogOutcome.muteReturn, true);

  const sfpOutcome = resolveOutcomeDisplay(SFP_TIME_EXIT);
  assert.equal(sfpOutcome.label, "TIME EXIT");
  assert.equal(sfpOutcome.tone, "yellow");
  assert.equal(sfpOutcome.muteReturn, false);
  assert.deepEqual(resolveOutcomeDisplay({ ...SFP_TIME_EXIT, measurement_status: "missing_endpoint" }), {
    label: "TIME EXIT", sublabel: "exit price unverified", tone: "yellow", muteReturn: true,
  });

  assert.deepEqual(resolveRadarLineage(HYPE_GRADUATED), {
    label: "Graduated (G2)",
    tone: "cyan",
  });
  assert.deepEqual(
    resolveRadarLineage({
      ...HYPE_GRADUATED,
      symbol: "TAKEUSDT",
      radar_lineage: "DIRECT_FROM_WATCHLIST",
    }),
    {
      label: "Promoted (Direct)",
      tone: "amber",
    },
  );
  assert.deepEqual(resolveRadarLineage(PHA_ON_RADAR), {
    label: "On 5/5",
    tone: "green",
  });
  assert.deepEqual(resolveRadarLineage(OG_UNTRIGGERED), {
    label: "Watchlist Coil",
    tone: "amber",
  });
  assert.deepEqual(resolveRadarLineage(SFP_TIME_EXIT), {
    label: "Evicted",
    tone: "muted",
  });
});

test("Phase 0 active Watchlist filter preserves thin-but-armed G2 coils and isolates Monitoring Only", () => {
  const activeFixtures = [
    {
      symbol: "KAIAUSDT",
      radar_presence: "ON_RADAR",
      watchlist_readiness: { watch_stage: "ON_RADAR", low_post_trigger_payoff: false },
    },
    {
      symbol: "HYPEUSDT",
      radar_presence: "EVICTED_FROM_RADAR",
      watchlist_readiness: { watch_stage: "ARMED_G2_CONFIRMATION", low_post_trigger_payoff: false },
    },
    {
      symbol: "ENAUSDT",
      radar_presence: "EVICTED_FROM_RADAR",
      watchlist_readiness: { watch_stage: "ARMED_G2_CONFIRMATION", low_post_trigger_payoff: true },
    },
    {
      symbol: "KERNELUSDT",
      radar_presence: "EVICTED_FROM_RADAR",
      watchlist_readiness: { watch_stage: "MONITORING_ONLY", low_post_trigger_payoff: true },
    },
    {
      symbol: "TAOUSDT",
      radar_presence: "EVICTED_FROM_RADAR",
      watchlist_readiness: { watch_stage: "MONITORING_ONLY", low_post_trigger_payoff: false },
    },
    {
      symbol: "LEGACYUSDT",
      radar_presence: "EVICTED_FROM_RADAR",
      watchlist_readiness: null,
    },
  ];

  assert.equal(isArmedOrRadarWatchEpisode(activeFixtures[0]), true);
  assert.equal(isArmedOrRadarWatchEpisode(activeFixtures[1]), true);
  assert.equal(isArmedOrRadarWatchEpisode(activeFixtures[2]), true);
  assert.equal(isArmedOrRadarWatchEpisode(activeFixtures[3]), false);
  assert.equal(isArmedOrRadarWatchEpisode(activeFixtures[4]), false);
  assert.equal(isArmedOrRadarWatchEpisode(activeFixtures[5]), true);

  assert.deepEqual(
    filterActiveWatchEpisodes(activeFixtures, "ARMED").map((e) => e.symbol),
    ["KAIAUSDT", "HYPEUSDT", "ENAUSDT", "LEGACYUSDT"],
  );
  assert.deepEqual(
    filterActiveWatchEpisodes(activeFixtures, "MONITORING").map((e) => e.symbol),
    ["KERNELUSDT", "TAOUSDT"],
  );
  assert.deepEqual(
    filterActiveWatchEpisodes(activeFixtures, "ALL").map((e) => e.symbol),
    ["KAIAUSDT", "HYPEUSDT", "ENAUSDT", "KERNELUSDT", "TAOUSDT", "LEGACYUSDT"],
  );
});

test("excludes transient unknown-telemetry grace episodes from Armed Watchlist and renders ?/5 instead of 0/5", () => {
  const nightGrace = {
    symbol: "NIGHTUSDT",
    radar_presence: "EVICTED_FROM_RADAR",
    eviction_reason: "transient_unknown_telemetry_grace",
    radar_status_label: "DATA GRACE WATCH",
    gates_passed: 0,
    gates_total: 5,
    checklist: Array.from({ length: 5 }, () => ({ status: "unknown", passed: false })),
    watchlist_readiness: { watch_stage: "ARMED_G2_CONFIRMATION", low_post_trigger_payoff: false },
  };
  const promArmed = {
    symbol: "PROMUSDT",
    radar_presence: "EVICTED_FROM_RADAR",
    eviction_reason: "awaiting_kinetic_ignition",
    radar_status_label: "PRE-IGNITION COIL",
    gates_passed: 5,
    gates_total: 5,
    checklist: Array.from({ length: 5 }, () => ({ status: "passed", passed: true })),
    watchlist_readiness: { watch_stage: "ARMED_G2_CONFIRMATION", low_post_trigger_payoff: false },
  };

  assert.equal(isTransientUnknownTelemetryEpisode(nightGrace), true);
  assert.equal(isArmedOrRadarWatchEpisode(nightGrace), false);
  assert.equal(formatWatchlistGateBadge(nightGrace), "?/5");

  assert.equal(isTransientUnknownTelemetryEpisode(promArmed), false);
  assert.equal(isArmedOrRadarWatchEpisode(promArmed), true);
  assert.equal(formatWatchlistGateBadge(promArmed), "5/5");

  assert.deepEqual(
    filterActiveWatchEpisodes([nightGrace, promArmed], "ARMED").map((e) => e.symbol),
    ["PROMUSDT"],
  );
  assert.deepEqual(
    filterActiveWatchEpisodes([nightGrace, promArmed], "MONITORING").map((e) => e.symbol),
    ["NIGHTUSDT"],
  );
});

test("partitionWatchlistFocus enforces 6h flow freshness parity so stale LAGGARD labels never demote Focus cards", () => {
  const nowMs = Date.parse("2026-12-31T10:15:00Z");
  const fresh30m = "2026-12-31T09:45:00+00:00";
  const stale7h = "2026-12-31T03:00:00+00:00";
  const stale40h = "2026-12-29T18:00:00+00:00";

  // Verify freshness helper matches backend 6.0h window + timezone requirement
  assert.equal(isLeadershipFlowFresh({ computed_at: fresh30m }, nowMs), true);
  assert.equal(isLeadershipFlowFresh({ computed_at: stale7h }, nowMs), false);
  assert.equal(isLeadershipFlowFresh({ computed_at: stale40h }, nowMs), false);
  assert.equal(isLeadershipFlowFresh({ computed_at: "2026-12-31T09:45:00" }, nowMs), false); // naive timestamp
  assert.equal(isLeadershipFlowFresh({ computed_at: "2026-12-31T10:20:00Z" }, nowMs), false); // >60s future
  assert.equal(isLeadershipFlowFresh(null, nowMs), false);

  const armedFixtures = [
    {
      symbol: "LDOUSDT",
      radar_presence: "EVICTED_FROM_RADAR",
      watchlist_readiness: { watch_stage: "ARMED_G2_CONFIRMATION", attention: "NEAR_VIABLE_TRIGGER", low_post_trigger_payoff: true },
      leadership_flow: { tier: "STRONG", score: 61.9, computed_at: fresh30m },
    },
    {
      symbol: "ALGOUSDT",
      radar_presence: "EVICTED_FROM_RADAR",
      watchlist_readiness: { watch_stage: "ARMED_G2_CONFIRMATION", attention: "AWAITING_PULLBACK", low_post_trigger_payoff: true },
      leadership_flow: { tier: "LEADER", score: 81.1, computed_at: stale40h },
    },
    {
      symbol: "SOLUSDT",
      radar_presence: "EVICTED_FROM_RADAR",
      watchlist_readiness: { watch_stage: "ARMED_G2_CONFIRMATION", attention: "NEAR_VIABLE_TRIGGER", low_post_trigger_payoff: false },
      leadership_flow: { tier: "LAGGARD", score: 44.5, computed_at: stale7h },
    },
    {
      symbol: "UNSCOREDUSDT",
      radar_presence: "EVICTED_FROM_RADAR",
      watchlist_readiness: { watch_stage: "ARMED_G2_CONFIRMATION", attention: "NEAR_VIABLE_TRIGGER" },
      leadership_flow: null,
    },
    {
      symbol: "DEEPUSDT",
      radar_presence: "EVICTED_FROM_RADAR",
      watchlist_readiness: { watch_stage: "ARMED_G2_CONFIRMATION", attention: "NEAR_VIABLE_TRIGGER" },
      leadership_flow: { tier: "LAGGARD", score: 38.2, computed_at: fresh30m },
    },
    {
      symbol: "LOWSCOREUSDT",
      radar_presence: "EVICTED_FROM_RADAR",
      watchlist_readiness: { watch_stage: "ARMED_G2_CONFIRMATION", attention: "NEAR_VIABLE_TRIGGER" },
      leadership_flow: { tier: "NEUTRAL", score: 44.2, computed_at: fresh30m },
    },
    {
      symbol: "AAVEUSDT",
      radar_presence: "EVICTED_FROM_RADAR",
      watchlist_readiness: { watch_stage: "ARMED_G2_CONFIRMATION", attention: "BUILDING_BASE" },
      leadership_flow: { tier: "STRONG", score: 66.8, computed_at: fresh30m },
    },
  ];

  // Stale 7h LAGGARD (SOLUSDT) must NOT be classified as active LAGGARD; fresh <6h LAGGARDs are!
  assert.equal(isLaggardWatchEpisode(armedFixtures[0], nowMs), false);
  assert.equal(isLaggardWatchEpisode(armedFixtures[2], nowMs), false);
  assert.equal(isLaggardWatchEpisode(armedFixtures[4], nowMs), true);
  assert.equal(isLaggardWatchEpisode(armedFixtures[5], nowMs), true);

  // Stale 40h LEADER (ALGOUSDT) stays in Focus by attention, while its badge is suppressed by isLeadershipFlowFresh=false!
  assert.equal(isLeadershipFlowFresh(armedFixtures[1].leadership_flow, nowMs), false);
  assert.equal(isFocusWatchlistEpisode(armedFixtures[1], nowMs), true);
  assert.equal(isFocusWatchlistEpisode(armedFixtures[2], nowMs), true);
  assert.equal(isFocusWatchlistEpisode(armedFixtures[4], nowMs), false);
  assert.equal(isFocusWatchlistEpisode(armedFixtures[5], nowMs), false);
  assert.equal(isFocusWatchlistEpisode(armedFixtures[6], nowMs), false);

  const { focus, secondary } = partitionWatchlistFocus(armedFixtures, nowMs);
  assert.deepEqual(focus.map((e) => e.symbol), ["LDOUSDT", "ALGOUSDT", "SOLUSDT", "UNSCOREDUSDT"]);
  assert.deepEqual(secondary.map((e) => e.symbol), ["DEEPUSDT", "LOWSCOREUSDT", "AAVEUSDT"]);
});

