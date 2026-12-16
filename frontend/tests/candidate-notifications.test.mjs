import assert from "node:assert/strict";
import test from "node:test";
import { screenerPublication } from "../app/lib/screenerPublication.ts";
import { pbuEpisodeHref } from "../app/lib/pbuEpisode.ts";
import {
  BURST_INDIVIDUAL_LIMIT,
  DEFAULT_NOTIFICATION_PREFS,
  FETCH_ABORT_MS,
  FRESH_WINDOW_MS,
  LEASE_TTL_MS,
  NOTIF_PREFS_STORAGE_KEY,
  NOTIF_STATE_STORAGE_KEY,
  SNAPSHOT_EVENT_NAME,
  applyListToggle,
  applyMasterToggle,
  claimPollLease,
  createEmptyNotificationState,
  createNotificationRuntime,
  detectNotificationSupport,
  ingestPbuSnapshot,
  ingestRadarSnapshot,
  ingestWatchlistSnapshot,
  isPollLeaseActive,
  parseNotificationPrefs,
  parseNotificationState,
  parseWatchlistTab,
  preserveWatchlistSelectionOnRadarClear,
  releasePollLease,
  requiredEndpointsForPrefs,
  shouldSkipFallbackPoll,
  watchlistTabHref,
} from "../app/lib/candidateNotifications.ts";

const RADAR_DEPS = { resolvePublication: screenerPublication };
const PBU_DEPS = { buildPbuEpisodeHref: pbuEpisodeHref };

function enabledPrefs(overrides = {}) {
  return {
    enabled: true,
    lists: {
      radar: true,
      watchlist: true,
      pbu: true,
      ...(overrides.lists || {}),
    },
    events: {
      added: true,
      removed: true,
      ...(overrides.events || {}),
    },
  };
}

function makeRadarPayload(overrides = {}) {
  return {
    timestamp: "2026-12-09T10:00:00Z",
    data_status: "current",
    stale: false,
    is_scanning: false,
    scan_source: "scheduled",
    opportunities: [],
    ...overrides,
  };
}

function makeWatchlistPayload(overrides = {}) {
  return {
    generated_at: "2026-12-09T10:00:00Z",
    watchlist: [],
    active: [],
    resolved: [],
    radar_publication: {
      status: "current",
      timestamp: "2026-12-09T10:00:00Z",
      revision: "scan-1",
    },
    ...overrides,
  };
}

function makePbuEpisode(overrides = {}) {
  return {
    episode_id: "pbu-42",
    symbol: "MEMEUSDT",
    base_asset: "MEME",
    direction: "short",
    shadow_only: true,
    state: "watching",
    enrolled_at: "2026-12-09T10:00:00Z",
    expires_at: "2026-12-10T10:00:00Z",
    updated_at: "2026-12-09T10:00:00Z",
    resolved_at: null,
    ...overrides,
  };
}

function makePbuStage(overrides = {}) {
  return {
    symbol: "MEMEUSDT",
    stage: "exhaustion_staging",
    reason: "awaiting_ordered_ema20_retest",
    observed_at: "2026-12-09T10:00:00Z",
    expires_at: "2026-12-09T11:15:00Z",
    ...overrides,
  };
}

function makePbuPayload(overrides = {}) {
  const policyVersion = overrides.policy_version ?? "pbu-shadow-watch-v4.1-fast-blowoff";
  const active = overrides.active ?? [];
  return {
    enabled: true,
    shadow_only: true,
    live_radar_unaffected: true,
    policy_version: policyVersion,
    latest_cycle: {
      cycle_id: "cycle-1",
      evaluated_at: "2026-12-09T10:00:00Z",
      status: "ok",
      policy_version: policyVersion,
      active_count: active.length,
    },
    early_watch: [],
    staging: [],
    active,
    resolved: [],
    watchlist_stages: [],
    ...overrides,
  };
}

test("constants and default preferences match specification", () => {
  assert.equal(NOTIF_PREFS_STORAGE_KEY, "atlas_notif_prefs_v1");
  assert.equal(NOTIF_STATE_STORAGE_KEY, "atlas_notif_state_v1");
  assert.equal(LEASE_TTL_MS, 25_000);
  assert.equal(FETCH_ABORT_MS, 20_000);
  assert.equal(FRESH_WINDOW_MS, 65_000);
  assert.equal(BURST_INDIVIDUAL_LIMIT, 3);
  assert.deepEqual(DEFAULT_NOTIFICATION_PREFS, {
    enabled: false,
    lists: { radar: true, watchlist: true, pbu: true },
    events: { added: true, removed: true },
  });
});

test("parseNotificationPrefs and parseNotificationState safely handle corrupt JSON, wrong types, and prototype keys", () => {
  assert.deepEqual(parseNotificationPrefs(null), DEFAULT_NOTIFICATION_PREFS);
  assert.deepEqual(parseNotificationPrefs("{not-json"), DEFAULT_NOTIFICATION_PREFS);
  assert.deepEqual(parseNotificationPrefs("null"), DEFAULT_NOTIFICATION_PREFS);
  assert.deepEqual(parseNotificationPrefs("[1,2,3]"), DEFAULT_NOTIFICATION_PREFS);
  assert.deepEqual(
    parseNotificationPrefs(JSON.stringify({ enabled: "yes", lists: "bad", events: { added: false, removed: 42 } })),
    {
      enabled: false,
      lists: { radar: true, watchlist: true, pbu: true },
      events: { added: false, removed: true },
    },
  );

  const empty = createEmptyNotificationState();
  assert.deepEqual(parseNotificationState(null), empty);
  assert.deepEqual(parseNotificationState("{corrupt"), empty);
  assert.deepEqual(parseNotificationState('"hello"'), empty);
  assert.deepEqual(parseNotificationState("42"), empty);
  assert.deepEqual(parseNotificationState("[]"), empty);

  const pollutedJson = JSON.stringify({
    __proto__: { polluted: true },
    constructor: { prototype: { polluted: true } },
    masterGeneration: "NaN",
    watchlist: {
      baseline: {
        "__proto__": { symbol: "EVILUSDT", direction: "long", episodeId: "x" },
        "constructor": { symbol: "EVIL2USDT", direction: "long", episodeId: "y" },
        "BTCUSDT:long": { symbol: "BTCUSDT", direction: "long", episodeId: "ep-1" },
      },
      lastServerTsMs: "bad",
      lastRequestStartedAtMs: 100,
    },
    leases: {
      __proto__: { ownerToken: "evil", expiresAtMs: 999999999 },
      radar: { ownerToken: "tok-1", expiresAtMs: 5000 },
    },
  });

  const parsed = parseNotificationState(pollutedJson);
  assert.equal(({}).polluted, undefined);
  assert.equal(Object.hasOwn(parsed.watchlist.baseline, "__proto__"), false);
  assert.equal(Object.hasOwn(parsed.watchlist.baseline, "constructor"), false);
  assert.deepEqual(Object.keys(parsed.watchlist.baseline), ["BTCUSDT:long"]);
  assert.equal(parsed.masterGeneration, 0);
  assert.equal(parsed.watchlist.lastServerTsMs, null);
  assert.equal(parsed.watchlist.lastRequestStartedAtMs, 100);
  assert.deepEqual(parsed.leases.radar, { ownerToken: "tok-1", expiresAtMs: 5000 });
});

test("reload continuity preserves shared baselines and avoids false alerts", () => {
  const prefs = enabledPrefs();
  let state = createEmptyNotificationState();

  const seed = ingestRadarSnapshot(
    state,
    prefs,
    makeRadarPayload({ opportunities: [{ symbol: "BTCUSDT", base_asset: "BTC" }] }),
    { requestStartedAtMs: 1000, nowMs: 1050 },
    RADAR_DEPS,
  );
  assert.equal(seed.accepted, true);
  assert.equal(seed.alerts.length, 0);

  // Simulate reload via localStorage round-trip
  const reloadedState = parseNotificationState(JSON.stringify(seed.nextState));
  const reloadedPrefs = parseNotificationPrefs(JSON.stringify(prefs));

  const unchanged = ingestRadarSnapshot(
    reloadedState,
    reloadedPrefs,
    makeRadarPayload({
      timestamp: "2026-12-09T10:01:00Z",
      opportunities: [{ symbol: "BTCUSDT", base_asset: "BTC" }],
    }),
    { requestStartedAtMs: 2000, nowMs: 2050 },
    RADAR_DEPS,
  );
  assert.equal(unchanged.accepted, true);
  assert.equal(unchanged.alerts.length, 0);

  const changed = ingestRadarSnapshot(
    unchanged.nextState,
    reloadedPrefs,
    makeRadarPayload({
      timestamp: "2026-12-09T10:02:00Z",
      opportunities: [
        { symbol: "BTCUSDT", base_asset: "BTC" },
        { symbol: "ETHUSDT", base_asset: "ETH" },
      ],
    }),
    { requestStartedAtMs: 3000, nowMs: 3050 },
    RADAR_DEPS,
  );
  assert.equal(changed.accepted, true);
  assert.equal(changed.alerts.length, 1);
  assert.equal(changed.alerts[0].eventType, "added");
  assert.deepEqual(changed.alerts[0].symbols, ["ETHUSDT"]);
  assert.equal(changed.alerts[0].href, "/?symbol=ETHUSDT");
});

test("enable-cycle generations isolate pre-disable requests and re-baseline silently", () => {
  const prefs = enabledPrefs();
  let state = createEmptyNotificationState();

  state = ingestRadarSnapshot(
    state,
    prefs,
    makeRadarPayload({ opportunities: [{ symbol: "BTCUSDT" }] }),
    { requestStartedAtMs: 1000, nowMs: 1020 },
    RADAR_DEPS,
  ).nextState;
  state = ingestWatchlistSnapshot(
    state,
    prefs,
    makeWatchlistPayload({ watchlist: [{ episode_id: "ep-1", symbol: "SOLUSDT", direction: "long" }] }),
    { requestStartedAtMs: 1000, nowMs: 1020 },
  ).nextState;

  const genBefore = state.masterGeneration;
  const offState = applyMasterToggle(state, prefs, false, 1500);
  assert.equal(offState.masterGeneration, genBefore + 1);
  assert.equal(offState.radar.baseline, null);
  assert.equal(offState.watchlist.baseline, null);
  assert.equal(offState.pbu.activeBaseline, null);
  assert.equal(offState.pbu.stagedBaseline, null);

  const onState = applyMasterToggle(offState, prefs, true, 2000);
  assert.equal(onState.masterGeneration, genBefore + 2);
  assert.equal(onState.enabledAtMs.radar, 2000);
  assert.equal(onState.enabledAtMs.watchlist, 2000);
  assert.equal(onState.enabledAtMs.pbu, 2000);

  // Pre-enable request (requestStartedAtMs < enabledAtMs) is rejected and cannot seed
  const preEnableRes = ingestRadarSnapshot(
    onState,
    prefs,
    makeRadarPayload({
      timestamp: "2026-12-09T10:05:00Z",
      opportunities: [{ symbol: "ADAUSDT" }],
    }),
    { requestStartedAtMs: 1999, nowMs: 2050 },
    RADAR_DEPS,
  );
  assert.equal(preEnableRes.accepted, false);
  assert.equal(preEnableRes.alerts.length, 0);
  assert.equal(preEnableRes.nextState.radar.baseline, null);

  // Stale capturedMasterGeneration is also rejected even with newer timestamp
  const staleGenRes = ingestRadarSnapshot(
    onState,
    prefs,
    makeRadarPayload({
      timestamp: "2026-12-09T10:05:00Z",
      opportunities: [{ symbol: "ADAUSDT" }],
    }),
    { requestStartedAtMs: 2010, nowMs: 2050, capturedMasterGeneration: genBefore },
    RADAR_DEPS,
  );
  assert.equal(staleGenRes.accepted, false);
  assert.equal(staleGenRes.nextState.radar.baseline, null);

  // First valid post-enable snapshot seeds silently with 0 alerts
  const seedRes = ingestRadarSnapshot(
    onState,
    prefs,
    makeRadarPayload({
      timestamp: "2026-12-09T10:06:00Z",
      opportunities: [{ symbol: "XRPUSDT" }],
    }),
    { requestStartedAtMs: 2010, nowMs: 2060, capturedMasterGeneration: onState.masterGeneration },
    RADAR_DEPS,
  );
  assert.equal(seedRes.accepted, true);
  assert.equal(seedRes.alerts.length, 0);
  assert.deepEqual(seedRes.nextState.radar.baseline, ["XRPUSDT"]);
});

test("applyListToggle clears only the targeted list baseline and increments only its listGeneration", () => {
  const prefs = enabledPrefs();
  let state = createEmptyNotificationState();
  state = ingestRadarSnapshot(
    state,
    prefs,
    makeRadarPayload({ opportunities: [{ symbol: "BTCUSDT" }] }),
    { requestStartedAtMs: 1000, nowMs: 1020 },
    RADAR_DEPS,
  ).nextState;
  state = ingestWatchlistSnapshot(
    state,
    prefs,
    makeWatchlistPayload({ watchlist: [{ episode_id: "ep-1", symbol: "SOLUSDT", direction: "long" }] }),
    { requestStartedAtMs: 1000, nowMs: 1020 },
  ).nextState;
  state = ingestPbuSnapshot(
    state,
    prefs,
    makePbuPayload({ active: [makePbuEpisode()], watchlist_stages: [makePbuStage({ symbol: "DOGEUSDT" })] }),
    { requestStartedAtMs: 1000, nowMs: 1020 },
    PBU_DEPS,
  ).nextState;

  const offWl = applyListToggle(state, prefs, "watchlist", false, 2000);
  assert.equal(offWl.listGeneration.watchlist, state.listGeneration.watchlist + 1);
  assert.equal(offWl.listGeneration.radar, state.listGeneration.radar);
  assert.equal(offWl.listGeneration.pbu, state.listGeneration.pbu);
  assert.equal(offWl.watchlist.baseline, null);
  assert.deepEqual(offWl.radar.baseline, ["BTCUSDT"]);
  assert.ok(offWl.pbu.activeBaseline);
  assert.ok(offWl.pbu.stagedBaseline);

  const onWl = applyListToggle(offWl, prefs, "watchlist", true, 2500);
  assert.equal(onWl.listGeneration.watchlist, state.listGeneration.watchlist + 2);
  assert.equal(onWl.enabledAtMs.watchlist, 2500);

  // Stale listGeneration is rejected
  const staleListRes = ingestWatchlistSnapshot(
    onWl,
    prefs,
    makeWatchlistPayload({ generated_at: "2026-12-09T10:05:00Z", watchlist: [] }),
    { requestStartedAtMs: 2600, nowMs: 2620, capturedListGeneration: state.listGeneration.watchlist },
  );
  assert.equal(staleListRes.accepted, false);

  // Valid post-toggle seeds silently
  const reseeded = ingestWatchlistSnapshot(
    onWl,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:05:00Z",
      watchlist: [{ episode_id: "ep-2", symbol: "AVAXUSDT", direction: "long" }],
    }),
    { requestStartedAtMs: 2600, nowMs: 2620, capturedListGeneration: onWl.listGeneration.watchlist },
  );
  assert.equal(reseeded.accepted, true);
  assert.equal(reseeded.alerts.length, 0);
});

test("Radar authority handles replace, verified empty [], base-asset dedup, withhold statuses, progress, and burst >3", () => {
  const prefs = enabledPrefs();
  let state = ingestRadarSnapshot(
    createEmptyNotificationState(),
    prefs,
    makeRadarPayload({
      opportunities: [
        { symbol: "BTCUSDT", base_asset: "BTC" },
        { symbol: "BTCUSDC", base_asset: "BTC" }, // deduped like page.tsx
      ],
    }),
    { requestStartedAtMs: 1000, nowMs: 1010 },
    RADAR_DEPS,
  ).nextState;
  assert.deepEqual(state.radar.baseline, ["BTCUSDT"]);

  // Withhold statuses & progress preserve baseline and emit 0 alerts
  for (const status of ["stale", "scan_failed", "degraded_zero_usable_inputs", "startup_revalidation_required"]) {
    const withheld = ingestRadarSnapshot(
      state,
      prefs,
      makeRadarPayload({
        timestamp: "2026-12-09T10:01:00Z",
        data_status: status,
        stale: status === "stale",
        opportunities: [],
      }),
      { requestStartedAtMs: 1100, nowMs: 1110 },
      RADAR_DEPS,
    );
    assert.equal(withheld.accepted, true);
    assert.equal(withheld.alerts.length, 0);
    assert.equal(withheld.nextState.radarAuthority.status, "withheld");
    assert.equal(withheld.nextState.watchlistHoldPending, true);
    assert.deepEqual(withheld.nextState.radar.baseline, ["BTCUSDT"]);
  }

  const prog = ingestRadarSnapshot(
    state,
    prefs,
    makeRadarPayload({
      timestamp: "2026-12-09T10:02:00Z",
      is_scanning: true,
      scan_source: "manual_or_init",
      opportunities: [],
    }),
    { requestStartedAtMs: 1200, nowMs: 1210 },
    RADAR_DEPS,
  );
  assert.equal(prog.accepted, true);
  assert.equal(prog.alerts.length, 0);
  assert.equal(prog.nextState.radarAuthority.status, "progress");
  assert.equal(prog.nextState.watchlistHoldPending, true);
  assert.deepEqual(prog.nextState.radar.baseline, ["BTCUSDT"]);

  // Burst >3 additions coalesce into a single summary alert pointing to "/"
  const burstAdd = ingestRadarSnapshot(
    prog.nextState,
    prefs,
    makeRadarPayload({
      timestamp: "2026-12-09T10:03:00Z",
      opportunities: [
        { symbol: "BTCUSDT" },
        { symbol: "ETHUSDT" },
        { symbol: "SOLUSDT" },
        { symbol: "XRPUSDT" },
        { symbol: "ADAUSDT" },
      ],
    }),
    { requestStartedAtMs: 1300, nowMs: 1310 },
    RADAR_DEPS,
  );
  assert.equal(burstAdd.accepted, true);
  assert.equal(burstAdd.alerts.length, 1);
  assert.equal(burstAdd.alerts[0].feed, "radar");
  assert.equal(burstAdd.alerts[0].eventType, "added");
  assert.equal(burstAdd.alerts[0].href, "/");
  assert.deepEqual(burstAdd.alerts[0].symbols, ["ETHUSDT", "SOLUSDT", "XRPUSDT", "ADAUSDT"]);

  // Verified empty [] removes all >3 as a single summary alert pointing to "/"
  const emptyRes = ingestRadarSnapshot(
    burstAdd.nextState,
    prefs,
    makeRadarPayload({
      timestamp: "2026-12-09T10:04:00Z",
      opportunities: [],
    }),
    { requestStartedAtMs: 1400, nowMs: 1410 },
    RADAR_DEPS,
  );
  assert.equal(emptyRes.accepted, true);
  assert.equal(emptyRes.alerts.length, 1);
  assert.equal(emptyRes.alerts[0].eventType, "removed");
  assert.equal(emptyRes.alerts[0].href, "/");
  assert.deepEqual(emptyRes.nextState.radar.baseline, []);
});

test("Review Focus #2: delayed progress or withheld Radar response after recovery is rejected before mutating radarAuthority or watchlistHoldPending", () => {
  const prefs = enabledPrefs();
  // T1: Radar was withheld/progress
  let state = ingestRadarSnapshot(
    createEmptyNotificationState(),
    prefs,
    makeRadarPayload({ timestamp: "2026-12-09T10:00:00Z", data_status: "scan_failed", opportunities: [] }),
    { requestStartedAtMs: 1000, nowMs: 1050 },
    RADAR_DEPS,
  ).nextState;

  // T2: Radar recovers with replace at requestStartedAtMs = 2000
  const recovered = ingestRadarSnapshot(
    state,
    prefs,
    makeRadarPayload({ timestamp: "2026-12-09T10:05:00Z", opportunities: [{ symbol: "BTCUSDT" }] }),
    { requestStartedAtMs: 2000, nowMs: 2050 },
    RADAR_DEPS,
  );
  assert.equal(recovered.accepted, true);
  assert.equal(recovered.nextState.radarAuthority.status, "current");

  // Reconcile Watchlist so watchlistHoldPending becomes false
  const wlReconciled = ingestWatchlistSnapshot(
    recovered.nextState,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:05:01Z",
      radar_publication: { status: "current", timestamp: "2026-12-09T10:05:00Z", revision: "r2" },
    }),
    { requestStartedAtMs: 2060, nowMs: 2070 },
  );
  assert.equal(wlReconciled.accepted, true);
  assert.equal(wlReconciled.nextState.watchlistHoldPending, false);

  // Delayed progress response started at 1500 (even with request-time timestamp) must be rejected cleanly
  const delayedProgress = ingestRadarSnapshot(
    wlReconciled.nextState,
    prefs,
    makeRadarPayload({
      timestamp: "2026-12-09T10:05:02Z",
      is_scanning: true,
      scan_source: "manual_or_init",
      opportunities: [],
    }),
    { requestStartedAtMs: 1500, nowMs: 2200 },
    RADAR_DEPS,
  );
  assert.equal(delayedProgress.accepted, false);
  assert.equal(delayedProgress.alerts.length, 0);
  assert.equal(delayedProgress.nextState.radarAuthority.status, "current");
  assert.equal(delayedProgress.nextState.watchlistHoldPending, false);

  // Delayed withheld response started at 1500 must also be rejected cleanly
  const delayedWithheld = ingestRadarSnapshot(
    wlReconciled.nextState,
    prefs,
    makeRadarPayload({
      timestamp: "2026-12-09T10:04:00Z",
      data_status: "scan_failed",
      opportunities: [],
    }),
    { requestStartedAtMs: 1500, nowMs: 2250 },
    RADAR_DEPS,
  );
  assert.equal(delayedWithheld.accepted, false);
  assert.equal(delayedWithheld.alerts.length, 0);
  assert.equal(delayedWithheld.nextState.radarAuthority.status, "current");
  assert.equal(delayedWithheld.nextState.watchlistHoldPending, false);
});

test("Auto-Watchlist diffs payload.watchlist only, skips refresh_warning, allows verified empty [], and routes ep-123 / /watchlist", () => {
  const prefs = enabledPrefs();
  const seed = ingestWatchlistSnapshot(
    createEmptyNotificationState(),
    prefs,
    makeWatchlistPayload({
      watchlist: [{ episode_id: "ep-1", symbol: "DEFUSDT", direction: "long" }],
      active: [{ episode_id: "ignored-1", symbol: "IGNOREDUSDT", direction: "long" }],
      resolved: [],
    }),
    { requestStartedAtMs: 1000, nowMs: 1010 },
  );
  assert.equal(seed.accepted, true);
  assert.equal(seed.alerts.length, 0);

  // Changing active/resolved only emits 0 alerts
  const ignoredDiff = ingestWatchlistSnapshot(
    seed.nextState,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:01:00Z",
      watchlist: [{ episode_id: "ep-1", symbol: "DEFUSDT", direction: "long" }],
      active: [],
      resolved: [{ episode_id: "ignored-1", symbol: "IGNOREDUSDT", direction: "long" }],
    }),
    { requestStartedAtMs: 1100, nowMs: 1110 },
  );
  assert.equal(ignoredDiff.accepted, true);
  assert.equal(ignoredDiff.alerts.length, 0);

  // Non-empty refresh_warning skips diff and preserves baseline
  const warned = ingestWatchlistSnapshot(
    ignoredDiff.nextState,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:02:00Z",
      refresh_warning: "Binance refresh degraded",
      watchlist: [{ episode_id: "ep-123", symbol: "NEWUSDT", direction: "long" }],
    }),
    { requestStartedAtMs: 1200, nowMs: 1210 },
  );
  assert.equal(warned.accepted, false);
  assert.equal(warned.alerts.length, 0);
  assert.deepEqual(Object.keys(warned.nextState.watchlist.baseline), ["DEFUSDT:long"]);

  // Add ep-123 -> exact /?watchlistEpisode=ep-123
  const added = ingestWatchlistSnapshot(
    warned.nextState,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:03:00Z",
      watchlist: [
        { episode_id: "ep-1", symbol: "DEFUSDT", direction: "long" },
        { episode_id: "ep-123", symbol: "NEWUSDT", direction: "long" },
      ],
    }),
    { requestStartedAtMs: 1300, nowMs: 1310 },
  );
  assert.equal(added.accepted, true);
  assert.equal(added.alerts.length, 1);
  assert.equal(added.alerts[0].href, "/?watchlistEpisode=ep-123");

  // Verified empty [] removes both -> individual removed alerts route to /watchlist
  const emptied = ingestWatchlistSnapshot(
    added.nextState,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:04:00Z",
      watchlist: [],
    }),
    { requestStartedAtMs: 1400, nowMs: 1410 },
  );
  assert.equal(emptied.accepted, true);
  assert.equal(emptied.alerts.length, 2);
  assert.ok(emptied.alerts.every((a) => a.eventType === "removed" && a.href === "/watchlist"));
  assert.deepEqual(emptied.nextState.watchlist.baseline, {});
});

test("Auto-Watchlist concurrent races: failed-cache race and manual-scan progress race hold cleanly", () => {
  const prefs = enabledPrefs();
  let state = ingestRadarSnapshot(
    createEmptyNotificationState(),
    prefs,
    makeRadarPayload({
      timestamp: "2026-12-09T10:00:00Z",
      opportunities: [{ symbol: "OUSDT" }],
    }),
    { requestStartedAtMs: 1000, nowMs: 1010 },
    RADAR_DEPS,
  ).nextState;

  state = ingestWatchlistSnapshot(
    state,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:00:01Z",
      watchlist: [{ episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" }],
      radar_publication: { status: "current", timestamp: "2026-12-09T10:00:00Z", revision: "s1" },
    }),
    { requestStartedAtMs: 1000, nowMs: 1010 },
  ).nextState;

  // Failed-cache concurrent race: Watchlist arrives FIRST with OUSDT exposed and scan_failed metadata
  const failedRace = ingestWatchlistSnapshot(
    state,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:05:00Z",
      watchlist: [
        { episode_id: "ep-o", symbol: "OUSDT", direction: "long" },
        { episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" },
      ],
      radar_publication: { status: "scan_failed", timestamp: "2026-12-09T10:04:50Z", revision: "fail-1" },
    }),
    { requestStartedAtMs: 1500, nowMs: 1510 },
  );
  assert.equal(failedRace.alerts.length, 0);
  assert.equal(failedRace.nextState.watchlistHoldPending, true);
  assert.deepEqual(Object.keys(failedRace.nextState.watchlist.baseline), ["DEFUSDT:long"]);

  // Manual-scan progress race: Watchlist arrives FIRST with progress metadata (timestamp: null)
  const progressRace = ingestWatchlistSnapshot(
    state,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:05:00Z",
      watchlist: [
        { episode_id: "ep-o", symbol: "OUSDT", direction: "long" },
        { episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" },
      ],
      radar_publication: { status: "progress", timestamp: null, revision: null },
    }),
    { requestStartedAtMs: 1500, nowMs: 1510 },
  );
  assert.equal(progressRace.alerts.length, 0);
  assert.equal(progressRace.nextState.watchlistHoldPending, true);
  assert.deepEqual(Object.keys(progressRace.nextState.watchlist.baseline), ["DEFUSDT:long"]);
});

test("Review Focus #1: Radar-off same-clock recovery works under +10 minute browser clock skew", () => {
  const prefs = enabledPrefs({ lists: { radar: false, watchlist: true, pbu: false } });
  assert.deepEqual(requiredEndpointsForPrefs(prefs), ["radar", "watchlist"]);
  assert.deepEqual(requiredEndpointsForPrefs({ ...prefs, enabled: false }), []);

  // Browser clock is +10 minutes (+600_000 ms) ahead of server UTC timestamps
  const skewMs = 10 * 60 * 1000;
  const serverBaseMs = Date.parse("2026-12-09T10:00:00Z");

  // Initial Radar (silent) & Watchlist baselines
  let state = ingestRadarSnapshot(
    createEmptyNotificationState(),
    prefs,
    makeRadarPayload({ timestamp: "2026-12-09T10:00:00Z", opportunities: [{ symbol: "OUSDT" }] }),
    { requestStartedAtMs: serverBaseMs + skewMs + 100, nowMs: serverBaseMs + skewMs + 200 },
    RADAR_DEPS,
  ).nextState;

  state = ingestWatchlistSnapshot(
    state,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:00:05Z",
      watchlist: [{ episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" }],
      radar_publication: { status: "current", timestamp: "2026-12-09T10:00:00Z", revision: "s1" },
    }),
    { requestStartedAtMs: serverBaseMs + skewMs + 150, nowMs: serverBaseMs + skewMs + 250 },
  ).nextState;

  // Radar fails, Watchlist sees scan_failed first and holds
  const tHold = serverBaseMs + skewMs + 60_000;
  state = ingestWatchlistSnapshot(
    state,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:01:00Z",
      watchlist: [
        { episode_id: "ep-o", symbol: "OUSDT", direction: "long" },
        { episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" },
      ],
      radar_publication: { status: "scan_failed", timestamp: "2026-12-09T10:00:55Z", revision: "f1" },
    }),
    { requestStartedAtMs: tHold, nowMs: tHold + 50 },
  ).nextState;
  assert.equal(state.watchlistHoldPending, true);

  // Radar silently returns replace (lists.radar is false -> 0 alerts), recording client & server recovery boundaries
  const tRecoveryClient = serverBaseMs + skewMs + 120_000;
  const radarRec = ingestRadarSnapshot(
    state,
    prefs,
    makeRadarPayload({ timestamp: "2026-12-09T10:02:00Z", opportunities: [{ symbol: "OUSDT" }] }),
    { requestStartedAtMs: tRecoveryClient - 100, nowMs: tRecoveryClient },
    RADAR_DEPS,
  );
  assert.equal(radarRec.accepted, true);
  assert.equal(radarRec.alerts.length, 0);
  assert.equal(radarRec.nextState.watchlistHoldClearedClientAtMs, tRecoveryClient);
  assert.equal(radarRec.nextState.radarAuthority.lastCurrentServerTsMs, Date.parse("2026-12-09T10:02:00Z"));

  // Pre-recovery Watchlist (started before watchlistHoldClearedClientAtMs) is rejected
  const preRecoveryClient = ingestWatchlistSnapshot(
    radarRec.nextState,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:02:01Z",
      watchlist: [{ episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" }],
      radar_publication: { status: "current", timestamp: "2026-12-09T10:02:00Z", revision: "s2" },
    }),
    { requestStartedAtMs: tRecoveryClient - 1, nowMs: tRecoveryClient + 10 },
  );
  assert.equal(preRecoveryClient.accepted, false);
  assert.equal(preRecoveryClient.alerts.length, 0);
  assert.equal(preRecoveryClient.nextState.watchlistHoldPending, true);

  // Pre-recovery Watchlist (older radar_publication.timestamp < lastCurrentServerTsMs) is rejected
  const preRecoveryServer = ingestWatchlistSnapshot(
    radarRec.nextState,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:02:02Z",
      watchlist: [
        { episode_id: "ep-o", symbol: "OUSDT", direction: "long" },
        { episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" },
      ],
      radar_publication: { status: "current", timestamp: "2026-12-09T10:00:00Z", revision: "s1" },
    }),
    { requestStartedAtMs: tRecoveryClient + 20, nowMs: tRecoveryClient + 30 },
  );
  assert.equal(preRecoveryServer.accepted, false);
  assert.equal(preRecoveryServer.alerts.length, 0);
  assert.equal(preRecoveryServer.nextState.watchlistHoldPending, true);

  // Fresh post-recovery Watchlist passes both same-clock boundaries and reconciles with 0 false alerts
  const postRecovery = ingestWatchlistSnapshot(
    radarRec.nextState,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:02:05Z",
      watchlist: [{ episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" }],
      radar_publication: { status: "current", timestamp: "2026-12-09T10:02:00Z", revision: "s2" },
    }),
    { requestStartedAtMs: tRecoveryClient + 50, nowMs: tRecoveryClient + 60 },
  );
  assert.equal(postRecovery.accepted, true);
  assert.equal(postRecovery.alerts.length, 0);
  assert.equal(postRecovery.nextState.watchlistHoldPending, false);
});

test("regression: second Radar replace while watchlistHoldPending is true preserves original recovery timestamp", () => {
  const prefs = enabledPrefs();
  // Seed Watchlist and Radar, then Radar enters withheld at t=1000
  let state = ingestWatchlistSnapshot(
    createEmptyNotificationState(),
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:00:00Z",
      watchlist: [{ episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" }],
      radar_publication: { status: "current", timestamp: "2026-12-09T10:00:00Z", revision: "s0" },
    }),
    { requestStartedAtMs: 500, nowMs: 510 },
  ).nextState;

  state = ingestRadarSnapshot(
    state,
    prefs,
    makeRadarPayload({ timestamp: "2026-12-09T10:01:00Z", data_status: "scan_failed", opportunities: [] }),
    { requestStartedAtMs: 1000, nowMs: 1010 },
    RADAR_DEPS,
  ).nextState;
  assert.equal(state.watchlistHoldPending, true);
  assert.equal(state.watchlistHoldClearedClientAtMs, null);

  // First Radar recovery at t=2000 sets recovery boundary to 2000
  state = ingestRadarSnapshot(
    state,
    prefs,
    makeRadarPayload({ timestamp: "2026-12-09T10:02:00Z", opportunities: [{ symbol: "OUSDT" }] }),
    { requestStartedAtMs: 1990, nowMs: 2000 },
    RADAR_DEPS,
  ).nextState;
  assert.equal(state.watchlistHoldClearedClientAtMs, 2000);
  assert.equal(state.radarAuthority.recoveredClientAtMs, 2000);
  assert.equal(state.watchlistHoldPending, true);

  // Second Radar replace arrives at t=2050 (e.g. from another tab) before Watchlist finishes
  const afterSecondReplace = ingestRadarSnapshot(
    state,
    prefs,
    makeRadarPayload({ timestamp: "2026-12-09T10:02:00Z", opportunities: [{ symbol: "OUSDT" }] }),
    { requestStartedAtMs: 2030, nowMs: 2050 },
    RADAR_DEPS,
  );
  assert.equal(afterSecondReplace.accepted, true);
  assert.equal(afterSecondReplace.nextState.watchlistHoldClearedClientAtMs, 2000);
  assert.equal(afterSecondReplace.nextState.radarAuthority.recoveredClientAtMs, 2000);

  // Valid post-recovery Watchlist started at 2010 (2000 <= 2010 < 2050) must succeed and release hold
  const wlPostRecovery = ingestWatchlistSnapshot(
    afterSecondReplace.nextState,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:02:02Z",
      watchlist: [{ episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" }],
      radar_publication: { status: "current", timestamp: "2026-12-09T10:02:00Z", revision: "s1" },
    }),
    { requestStartedAtMs: 2010, nowMs: 2060 },
  );
  assert.equal(wlPostRecovery.accepted, true);
  assert.equal(wlPostRecovery.nextState.watchlistHoldPending, false);
  assert.equal(wlPostRecovery.alerts.length, 0);

  // Watchlist-saw-failure-first variant: Radar was current, Watchlist saw scan_failed first,
  // then two Radar replaces arrive before Watchlist reconciles.
  const wlHoldFirst = ingestWatchlistSnapshot(
    wlPostRecovery.nextState,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:03:00Z",
      watchlist: [
        { episode_id: "ep-o", symbol: "OUSDT", direction: "long" },
        { episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" },
      ],
      radar_publication: { status: "scan_failed", timestamp: "2026-12-09T10:02:50Z", revision: "f2" },
    }),
    { requestStartedAtMs: 3000, nowMs: 3010 },
  ).nextState;
  assert.equal(wlHoldFirst.watchlistHoldPending, true);
  assert.equal(wlHoldFirst.watchlistHoldClearedClientAtMs, null);

  const firstRecovery = ingestRadarSnapshot(
    wlHoldFirst,
    prefs,
    makeRadarPayload({ timestamp: "2026-12-09T10:04:00Z", opportunities: [{ symbol: "OUSDT" }] }),
    { requestStartedAtMs: 3990, nowMs: 4000 },
    RADAR_DEPS,
  ).nextState;
  assert.equal(firstRecovery.watchlistHoldClearedClientAtMs, 4000);

  const secondRecovery = ingestRadarSnapshot(
    firstRecovery,
    prefs,
    makeRadarPayload({ timestamp: "2026-12-09T10:04:00Z", opportunities: [{ symbol: "OUSDT" }] }),
    { requestStartedAtMs: 4030, nowMs: 4050 },
    RADAR_DEPS,
  ).nextState;
  assert.equal(secondRecovery.watchlistHoldClearedClientAtMs, 4000);

  const wlReconciled = ingestWatchlistSnapshot(
    secondRecovery,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:04:05Z",
      watchlist: [{ episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" }],
      radar_publication: { status: "current", timestamp: "2026-12-09T10:04:00Z", revision: "s2" },
    }),
    { requestStartedAtMs: 4010, nowMs: 4060 },
  );
  assert.equal(wlReconciled.accepted, true);
  assert.equal(wlReconciled.nextState.watchlistHoldPending, false);
});

test("PBU separate watermarks reject delayed same-cycle response from resurrecting staged row after active enrollment", () => {
  const prefs = enabledPrefs();
  const tCycle = "2026-12-09T10:00:00Z";
  const tNow = Date.parse("2026-12-09T10:05:00Z");

  // Seed cycle T1 with staged MEMEUSDT
  const seed = ingestPbuSnapshot(
    createEmptyNotificationState(),
    prefs,
    makePbuPayload({
      latest_cycle: {
        cycle_id: "c1",
        evaluated_at: tCycle,
        status: "ok",
        policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
        active_count: 0,
      },
      watchlist_stages: [makePbuStage({ symbol: "MEMEUSDT", observed_at: tCycle, expires_at: "2026-12-09T11:15:00Z" })],
    }),
    { requestStartedAtMs: 1000, nowMs: tNow },
    PBU_DEPS,
  );
  assert.equal(seed.accepted, true);

  // Enrollment in active episode (updated_at = 10:02:00Z), requestStartedAtMs = 2000
  const enrolled = ingestPbuSnapshot(
    seed.nextState,
    prefs,
    makePbuPayload({
      latest_cycle: {
        cycle_id: "c1",
        evaluated_at: tCycle,
        status: "ok",
        policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
        active_count: 1,
      },
      active: [makePbuEpisode({ episode_id: "pbu-42", symbol: "MEMEUSDT", updated_at: "2026-12-09T10:02:00Z" })],
      staging: [{ symbol: "MEMEUSDT" }],
      watchlist_stages: [],
    }),
    { requestStartedAtMs: 2000, nowMs: tNow + 1000 },
    PBU_DEPS,
  );
  assert.equal(enrolled.accepted, true);
  assert.equal(enrolled.alerts.length, 1);
  assert.equal(enrolled.alerts[0].feed, "pbu_active");
  assert.equal(enrolled.alerts[0].href, "/?pbuEpisode=pbu-42");
  assert.deepEqual(enrolled.nextState.pbu.stagedBaseline, {});

  // Delayed pre-enrollment response from the SAME cycle (requestStartedAtMs = 1500, active: []) cannot resurrect MEMEUSDT in pbu_staged
  const delayedSameCycle = ingestPbuSnapshot(
    enrolled.nextState,
    prefs,
    makePbuPayload({
      latest_cycle: {
        cycle_id: "c1",
        evaluated_at: tCycle,
        status: "ok",
        policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
        active_count: 0,
      },
      active: [],
      watchlist_stages: [makePbuStage({ symbol: "MEMEUSDT", observed_at: tCycle, expires_at: "2026-12-09T11:15:00Z" })],
    }),
    { requestStartedAtMs: 1500, nowMs: tNow + 2000 },
    PBU_DEPS,
  );
  assert.equal(delayedSameCycle.accepted, false);
  assert.equal(delayedSameCycle.alerts.length, 0);
  assert.deepEqual(delayedSameCycle.nextState.pbu.stagedBaseline, {});
  assert.deepEqual(Object.keys(delayedSameCycle.nextState.pbu.activeBaseline), ["pbu-42"]);
});

test("PBU defense-in-depth active_count mismatch, staged preservation guards, and custom 4h expires_at", () => {
  const prefs = enabledPrefs();
  const baseTime = Date.parse("2026-12-09T10:05:00Z");

  // Seed with 4-hour interval expires_at (+255 minutes — no hardcoded 75m limit!)
  const seed = ingestPbuSnapshot(
    createEmptyNotificationState(),
    prefs,
    makePbuPayload({
      active: [makePbuEpisode({ episode_id: "pbu-1", symbol: "ALPHAUSDT" })],
      watchlist_stages: [
        makePbuStage({
          symbol: "FOURHUSDT",
          stage: "early_watch",
          observed_at: "2026-12-09T10:00:00Z",
          expires_at: "2026-12-09T14:15:00Z", // +255m
        }),
      ],
    }),
    { requestStartedAtMs: 1000, nowMs: baseTime + 120 * 60_000 }, // 120m > 75m!
    PBU_DEPS,
  );
  assert.equal(seed.accepted, true);
  assert.deepEqual(Object.keys(seed.nextState.pbu.stagedBaseline), ["stage:FOURHUSDT"]);

  // active_count mismatch rejects entire payload without advancing watermarks or touching baselines
  const mismatch = ingestPbuSnapshot(
    seed.nextState,
    prefs,
    makePbuPayload({
      latest_cycle: {
        cycle_id: "c2",
        evaluated_at: "2026-12-09T10:15:00Z",
        status: "ok",
        policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
        active_count: 2,
      },
      active: [makePbuEpisode({ episode_id: "pbu-1", symbol: "ALPHAUSDT", updated_at: "2026-12-09T10:15:00Z" })],
    }),
    { requestStartedAtMs: 2000, nowMs: baseTime + 121 * 60_000 },
    PBU_DEPS,
  );
  assert.equal(mismatch.accepted, false);
  assert.equal(mismatch.rejectedReason, "active_count_mismatch");
  assert.equal(mismatch.nextState.pbu.cycleEvaluatedAtMs, seed.nextState.pbu.cycleEvaluatedAtMs);
  assert.deepEqual(mismatch.nextState.pbu.stagedBaseline, seed.nextState.pbu.stagedBaseline);

  // Failed cycle preserves pbu_staged while pbu_active still updates
  const failedCycle = ingestPbuSnapshot(
    seed.nextState,
    prefs,
    makePbuPayload({
      latest_cycle: {
        cycle_id: "c2",
        evaluated_at: "2026-12-09T10:15:00Z",
        status: "failed",
        policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
        active_count: 1,
      },
      active: [
        makePbuEpisode({ episode_id: "pbu-1", symbol: "ALPHAUSDT" }),
        makePbuEpisode({ episode_id: "pbu-2", symbol: "BETAUSDT", updated_at: "2026-12-09T10:15:00Z" }),
      ],
      watchlist_stages: [],
    }),
    { requestStartedAtMs: 2100, nowMs: baseTime + 122 * 60_000 },
    PBU_DEPS,
  );
  assert.equal(failedCycle.accepted, true);
  assert.equal(failedCycle.alerts.length, 1);
  assert.equal(failedCycle.alerts[0].feed, "pbu_active");
  assert.equal(failedCycle.alerts[0].href, "/?pbuEpisode=pbu-2");
  assert.deepEqual(Object.keys(failedCycle.nextState.pbu.stagedBaseline), ["stage:FOURHUSDT"]);

  // Policy mismatch preserves pbu_staged while pbu_active updates
  const policyMismatch = ingestPbuSnapshot(
    failedCycle.nextState,
    prefs,
    makePbuPayload({
      policy_version: "pbu-v5",
      latest_cycle: {
        cycle_id: "c3",
        evaluated_at: "2026-12-09T10:20:00Z",
        status: "ok",
        policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
        active_count: 2,
      },
      active: [
        makePbuEpisode({ episode_id: "pbu-1", symbol: "ALPHAUSDT" }),
        makePbuEpisode({ episode_id: "pbu-2", symbol: "BETAUSDT", updated_at: "2026-12-09T10:15:00Z" }),
      ],
      watchlist_stages: [],
    }),
    { requestStartedAtMs: 2200, nowMs: baseTime + 123 * 60_000 },
    PBU_DEPS,
  );
  assert.equal(policyMismatch.accepted, true);
  assert.deepEqual(Object.keys(policyMismatch.nextState.pbu.stagedBaseline), ["stage:FOURHUSDT"]);

  // Ambiguous empty watchlist_stages when non-active staging/early_watch candidate exists preserves pbu_staged
  const ambiguousStaging = ingestPbuSnapshot(
    policyMismatch.nextState,
    prefs,
    makePbuPayload({
      latest_cycle: {
        cycle_id: "c4",
        evaluated_at: "2026-12-09T10:25:00Z",
        status: "ok",
        policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
        active_count: 2,
      },
      active: [
        makePbuEpisode({ episode_id: "pbu-1", symbol: "ALPHAUSDT" }),
        makePbuEpisode({ episode_id: "pbu-2", symbol: "BETAUSDT", updated_at: "2026-12-09T10:15:00Z" }),
      ],
      early_watch: [{ symbol: "FOURHUSDT" }],
      watchlist_stages: [],
    }),
    { requestStartedAtMs: 2300, nowMs: baseTime + 124 * 60_000 },
    PBU_DEPS,
  );
  assert.equal(ambiguousStaging.accepted, true);
  assert.equal(ambiguousStaging.alerts.length, 0);
  assert.deepEqual(Object.keys(ambiguousStaging.nextState.pbu.stagedBaseline), ["stage:FOURHUSDT"]);

  // Ambiguous empty due to client-clock expiry of unchanged evaluated_at preserves pbu_staged
  const clientExpiry = ingestPbuSnapshot(
    ambiguousStaging.nextState,
    prefs,
    makePbuPayload({
      latest_cycle: {
        cycle_id: "c4",
        evaluated_at: "2026-12-09T10:25:00Z", // unchanged evaluated_at!
        status: "ok",
        policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
        active_count: 2,
      },
      active: [
        makePbuEpisode({ episode_id: "pbu-1", symbol: "ALPHAUSDT" }),
        makePbuEpisode({ episode_id: "pbu-2", symbol: "BETAUSDT", updated_at: "2026-12-09T10:15:00Z" }),
      ],
      watchlist_stages: [
        makePbuStage({
          symbol: "FOURHUSDT",
          stage: "early_watch",
          observed_at: "2026-12-09T10:00:00Z",
          expires_at: "2026-12-09T14:15:00Z",
        }),
      ],
    }),
    { requestStartedAtMs: 2400, nowMs: Date.parse("2026-12-09T14:20:00Z") },
    PBU_DEPS,
  );
  assert.equal(clientExpiry.accepted, true);
  assert.equal(clientExpiry.alerts.length, 0);
  assert.deepEqual(Object.keys(clientExpiry.nextState.pbu.stagedBaseline), ["stage:FOURHUSDT"]);
});

test("PBU malformed/out-of-order enabled:false keeps baselines; ordered enabled:false clears silently; staged->active graduation suppresses staged removal", () => {
  const prefs = enabledPrefs();
  const seed = ingestPbuSnapshot(
    createEmptyNotificationState(),
    prefs,
    makePbuPayload({
      active: [makePbuEpisode({ episode_id: "pbu-1", symbol: "ALPHAUSDT" })],
      watchlist_stages: [makePbuStage({ symbol: "STAGEUSDT" })],
    }),
    { requestStartedAtMs: 2000, nowMs: Date.parse("2026-12-09T10:05:00Z") },
    PBU_DEPS,
  ).nextState;

  // Missing enabled leaves baselines intact
  const missingEnabled = ingestPbuSnapshot(
    seed,
    prefs,
    { active: [], watchlist_stages: [] },
    { requestStartedAtMs: 2500, nowMs: Date.parse("2026-12-09T10:06:00Z") },
    PBU_DEPS,
  );
  assert.equal(missingEnabled.accepted, false);
  assert.ok(missingEnabled.nextState.pbu.activeBaseline);
  assert.ok(missingEnabled.nextState.pbu.stagedBaseline);

  // Out-of-order enabled: false (older requestStartedAtMs) leaves baselines intact
  const staleDisabled = ingestPbuSnapshot(
    seed,
    prefs,
    makePbuPayload({ enabled: false, latest_cycle: null, active: [] }),
    { requestStartedAtMs: 1500, nowMs: Date.parse("2026-12-09T10:06:00Z") },
    PBU_DEPS,
  );
  assert.equal(staleDisabled.accepted, false);
  assert.ok(staleDisabled.nextState.pbu.activeBaseline);
  assert.ok(staleDisabled.nextState.pbu.stagedBaseline);

  // Ordered explicit enabled: false clears both silently so subsequent enabled: true re-baselines silently
  const orderedDisabled = ingestPbuSnapshot(
    seed,
    prefs,
    makePbuPayload({
      enabled: false,
      latest_cycle: {
        cycle_id: "c-off",
        evaluated_at: "2026-12-09T10:10:00Z",
        status: "ok",
        policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
        active_count: 0,
      },
      active: [],
    }),
    { requestStartedAtMs: 3000, nowMs: Date.parse("2026-12-09T10:10:05Z") },
    PBU_DEPS,
  );
  assert.equal(orderedDisabled.accepted, true);
  assert.equal(orderedDisabled.alerts.length, 0);
  assert.equal(orderedDisabled.nextState.pbu.activeBaseline, null);
  assert.equal(orderedDisabled.nextState.pbu.stagedBaseline, null);

  // Re-enabled seeds silently with 0 alerts
  const reenabled = ingestPbuSnapshot(
    orderedDisabled.nextState,
    prefs,
    makePbuPayload({
      latest_cycle: {
        cycle_id: "c-on",
        evaluated_at: "2026-12-09T10:15:00Z",
        status: "ok",
        policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
        active_count: 0,
      },
      active: [],
      watchlist_stages: [
        makePbuStage({
          symbol: "GRADUSDT",
          observed_at: "2026-12-09T10:15:00Z",
          expires_at: "2026-12-09T11:30:00Z",
        }),
      ],
    }),
    { requestStartedAtMs: 3500, nowMs: Date.parse("2026-12-09T10:16:00Z") },
    PBU_DEPS,
  );
  assert.equal(reenabled.accepted, true);
  assert.equal(reenabled.alerts.length, 0);

  // Staged -> Active graduation emits ONLY pbu_active add alert and suppresses staged removal
  const graduated = ingestPbuSnapshot(
    reenabled.nextState,
    prefs,
    makePbuPayload({
      latest_cycle: {
        cycle_id: "c-grad",
        evaluated_at: "2026-12-09T10:20:00Z",
        status: "ok",
        policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
        active_count: 1,
      },
      active: [
        makePbuEpisode({
          episode_id: "pbu-42",
          symbol: "GRADUSDT",
          enrolled_at: "2026-12-09T10:20:00Z",
          updated_at: "2026-12-09T10:20:00Z",
        }),
      ],
      staging: [{ symbol: "GRADUSDT" }],
      watchlist_stages: [],
    }),
    { requestStartedAtMs: 4000, nowMs: Date.parse("2026-12-09T10:21:00Z") },
    PBU_DEPS,
  );
  assert.equal(graduated.accepted, true);
  assert.equal(graduated.alerts.length, 1);
  assert.equal(graduated.alerts[0].feed, "pbu_active");
  assert.equal(graduated.alerts[0].eventType, "added");
  assert.equal(graduated.alerts[0].href, "/?pbuEpisode=pbu-42");
  assert.deepEqual(graduated.nextState.pbu.stagedBaseline, {});
});

test("exact routing, Watchlist tab URL helpers, burst coalescing, and URL injection safety", () => {
  assert.equal(parseWatchlistTab(null), "auto");
  assert.equal(parseWatchlistTab(undefined), "auto");
  assert.equal(parseWatchlistTab(""), "auto");
  assert.equal(parseWatchlistTab("auto"), "auto");
  assert.equal(parseWatchlistTab("unknown"), "auto");
  assert.equal(parseWatchlistTab("st2"), "st2");
  assert.equal(parseWatchlistTab("shadow"), "shadow");
  assert.equal(parseWatchlistTab("personal"), "personal");

  assert.equal(watchlistTabHref("auto"), "/watchlist");
  assert.equal(watchlistTabHref("st2"), "/watchlist?tab=st2");
  assert.equal(watchlistTabHref("shadow"), "/watchlist?tab=shadow");
  assert.equal(watchlistTabHref("personal"), "/watchlist?tab=personal");

  // PBU staged individual and burst >3 summary route to /watchlist?tab=shadow
  const prefs = enabledPrefs();
  let state = ingestPbuSnapshot(
    createEmptyNotificationState(),
    prefs,
    makePbuPayload(),
    { requestStartedAtMs: 1000, nowMs: Date.parse("2026-12-09T10:01:00Z") },
    PBU_DEPS,
  ).nextState;

  const stagedOne = ingestPbuSnapshot(
    state,
    prefs,
    makePbuPayload({
      latest_cycle: {
        cycle_id: "c2",
        evaluated_at: "2026-12-09T10:05:00Z",
        status: "ok",
        policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
        active_count: 0,
      },
      watchlist_stages: [
        makePbuStage({ symbol: "ONEUSDT", observed_at: "2026-12-09T10:05:00Z", expires_at: "2026-12-09T11:20:00Z" }),
      ],
    }),
    { requestStartedAtMs: 2000, nowMs: Date.parse("2026-12-09T10:06:00Z") },
    PBU_DEPS,
  );
  assert.equal(stagedOne.alerts.length, 1);
  assert.equal(stagedOne.alerts[0].feed, "pbu_staged");
  assert.equal(stagedOne.alerts[0].href, "/watchlist?tab=shadow");

  const pbuBurst = ingestPbuSnapshot(
    stagedOne.nextState,
    prefs,
    makePbuPayload({
      latest_cycle: {
        cycle_id: "c3",
        evaluated_at: "2026-12-09T10:10:00Z",
        status: "ok",
        policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
        active_count: 4,
      },
      active: [
        makePbuEpisode({ episode_id: "pbu-a", symbol: "AUSDT", updated_at: "2026-12-09T10:10:00Z" }),
        makePbuEpisode({ episode_id: "pbu-b", symbol: "BUSDT", updated_at: "2026-12-09T10:10:00Z" }),
        makePbuEpisode({ episode_id: "pbu-c", symbol: "CUSDT", updated_at: "2026-12-09T10:10:00Z" }),
        makePbuEpisode({ episode_id: "pbu-d", symbol: "DUSDT", updated_at: "2026-12-09T10:10:00Z" }),
      ],
      watchlist_stages: [],
    }),
    { requestStartedAtMs: 3000, nowMs: Date.parse("2026-12-09T10:11:00Z") },
    PBU_DEPS,
  );
  const activeAlert = pbuBurst.alerts.find((a) => a.feed === "pbu_active");
  assert.ok(activeAlert);
  assert.equal(activeAlert.href, "/watchlist?tab=shadow");
  assert.equal(activeAlert.symbols.length, 4);

  // Malicious symbols / episode IDs cannot inject javascript: or external URLs
  const secSeed = ingestRadarSnapshot(
    createEmptyNotificationState(),
    prefs,
    makeRadarPayload({ opportunities: [] }),
    { requestStartedAtMs: 1000, nowMs: 1010 },
    RADAR_DEPS,
  ).nextState;
  const secRes = ingestRadarSnapshot(
    secSeed,
    prefs,
    makeRadarPayload({
      timestamp: "2026-12-09T10:01:00Z",
      opportunities: [
        { symbol: "javascript:alert(1)" },
        { symbol: "//evil.com" },
        { symbol: "BTCUSDT" },
      ],
    }),
    { requestStartedAtMs: 2000, nowMs: 2010 },
    RADAR_DEPS,
  );
  assert.deepEqual(secRes.nextState.radar.baseline, ["BTCUSDT"]);
  assert.equal(secRes.alerts.length, 1);
  assert.equal(secRes.alerts[0].href, "/?symbol=BTCUSDT");

  // Malicious Watchlist episode_id falls back safely to /watchlist
  const wlSecSeed = ingestWatchlistSnapshot(
    createEmptyNotificationState(),
    prefs,
    makeWatchlistPayload({ watchlist: [] }),
    { requestStartedAtMs: 1000, nowMs: 1010 },
  ).nextState;
  const wlSecRes = ingestWatchlistSnapshot(
    wlSecSeed,
    prefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:01:00Z",
      watchlist: [{ episode_id: "javascript:alert(1)", symbol: "ETHUSDT", direction: "long" }],
    }),
    { requestStartedAtMs: 2000, nowMs: 2010 },
  );
  assert.equal(wlSecRes.alerts.length, 1);
  assert.equal(wlSecRes.alerts[0].href, "/watchlist");
});

test("event toggles suppress disabled event alerts while keeping baselines up to date, and delayed pre-recovery Watchlist cannot erase Radar recovery", () => {
  const noAddedPrefs = enabledPrefs({ events: { added: false, removed: true } });
  let state = ingestRadarSnapshot(
    createEmptyNotificationState(),
    noAddedPrefs,
    makeRadarPayload({ opportunities: [{ symbol: "BTCUSDT" }] }),
    { requestStartedAtMs: 1000, nowMs: 1010 },
    RADAR_DEPS,
  ).nextState;

  const addedSuppressed = ingestRadarSnapshot(
    state,
    noAddedPrefs,
    makeRadarPayload({
      timestamp: "2026-12-09T10:01:00Z",
      opportunities: [{ symbol: "BTCUSDT" }, { symbol: "ETHUSDT" }],
    }),
    { requestStartedAtMs: 1100, nowMs: 1110 },
    RADAR_DEPS,
  );
  assert.equal(addedSuppressed.accepted, true);
  assert.equal(addedSuppressed.alerts.length, 0);
  assert.deepEqual(addedSuppressed.nextState.radar.baseline, ["BTCUSDT", "ETHUSDT"]);

  // Delayed pre-recovery Watchlist carrying scan_failed arriving after Radar recovery cannot reopen hold
  const fullPrefs = enabledPrefs();
  const recovered = ingestRadarSnapshot(
    createEmptyNotificationState(),
    fullPrefs,
    makeRadarPayload({ timestamp: "2026-12-09T10:05:00Z", opportunities: [] }),
    { requestStartedAtMs: 2000, nowMs: 2050 },
    RADAR_DEPS,
  ).nextState;
  const delayedWl = ingestWatchlistSnapshot(
    recovered,
    fullPrefs,
    makeWatchlistPayload({
      generated_at: "2026-12-09T10:04:00Z",
      radar_publication: { status: "scan_failed", timestamp: "2026-12-09T10:03:50Z", revision: "f" },
    }),
    { requestStartedAtMs: 1500, nowMs: 2100 },
  );
  assert.equal(delayedWl.accepted, false);
  assert.equal(delayedWl.nextState.watchlistHoldPending, false);
  assert.equal(delayedWl.nextState.watchlistHoldClearedClientAtMs, 2050);
});

test("lease helpers enforce ownerToken, LEASE_TTL_MS, FRESH_WINDOW_MS, and stale-token release safety", () => {
  const empty = createEmptyNotificationState();
  assert.equal(shouldSkipFallbackPoll(empty, "radar", 10_000), false);

  // Claim lease for Tab A
  const claimedA = claimPollLease(empty, "radar", "tab-a", 10_000);
  assert.equal(isPollLeaseActive(claimedA, "radar", "tab-a", 10_000), true);
  assert.equal(isPollLeaseActive(claimedA, "radar", "tab-a", 10_000 + LEASE_TTL_MS - 1), true);
  assert.equal(isPollLeaseActive(claimedA, "radar", "tab-a", 10_000 + LEASE_TTL_MS), false);
  assert.equal(isPollLeaseActive(claimedA, "radar", "tab-b", 10_001), false);
  assert.equal(shouldSkipFallbackPoll(claimedA, "radar", 10_001), true);
  assert.equal(shouldSkipFallbackPoll(claimedA, "radar", 10_000 + LEASE_TTL_MS), false);

  // Tab B replaces expired lease; stale Tab A release preserves Tab B's lease
  const claimedB = claimPollLease(claimedA, "radar", "tab-b", 40_000);
  const afterStaleRelease = releasePollLease(claimedB, "radar", "tab-a");
  assert.equal(isPollLeaseActive(afterStaleRelease, "radar", "tab-b", 40_001), true);

  // Matching token release clears lease
  const releasedB = releasePollLease(afterStaleRelease, "radar", "tab-b");
  assert.equal(isPollLeaseActive(releasedB, "radar", "tab-b", 40_001), false);
  assert.equal(shouldSkipFallbackPoll(releasedB, "radar", 40_001), false);

  // Fresh sample window skips within FRESH_WINDOW_MS (65_000ms) and allows at boundary
  const sampled = ingestRadarSnapshot(
    releasedB,
    enabledPrefs(),
    makeRadarPayload({ timestamp: "2026-12-09T10:00:00Z", opportunities: [] }),
    { requestStartedAtMs: 50_000, nowMs: 50_000 },
    RADAR_DEPS,
  ).nextState;
  assert.equal(shouldSkipFallbackPoll(sampled, "radar", 50_000 + FRESH_WINDOW_MS - 1), true);
  assert.equal(shouldSkipFallbackPoll(sampled, "radar", 50_000 + FRESH_WINDOW_MS), false);
});

function createMockStorage() {
  const store = new Map();
  return {
    getItem(key) {
      return store.has(key) ? store.get(key) : null;
    },
    setItem(key, value) {
      store.set(key, String(value));
    },
    removeItem(key) {
      store.delete(key);
    },
  };
}

function createMockLocks() {
  const tails = new Map();
  const events = [];
  return {
    events,
    request(name, callback) {
      const prev = tails.get(name) ?? Promise.resolve();
      let release;
      const next = new Promise((resolve) => {
        release = resolve;
      });
      tails.set(name, next);
      return prev.then(async () => {
        events.push({ type: "acquire", name });
        try {
          return await callback();
        } finally {
          events.push({ type: "release", name });
          release();
          if (tails.get(name) === next) {
            tails.delete(name);
          }
        }
      });
    },
  };
}

function createMockNotificationCtor(options = {}) {
  const notifications = [];
  const callOrder = [];
  let currentPermission = options.permission ?? "granted";
  class MockNotification {
    constructor(title, init = {}) {
      callOrder.push("construct");
      if (options.throwOnConstruct) {
        throw new TypeError("Illegal constructor. Use ServiceWorkerRegistration.showNotification() instead.");
      }
      this.title = title;
      this.body = init.body ?? "";
      this.data = init.data;
      this.onclick = null;
      this.closed = false;
      notifications.push(this);
    }
    close() {
      this.closed = true;
    }
    static get permission() {
      return currentPermission;
    }
    static set permission(next) {
      currentPermission = next;
    }
    static async requestPermission() {
      callOrder.push("requestPermission");
      const result = options.requestPermissionResult ?? "granted";
      currentPermission = result;
      return result;
    }
  }
  return { MockNotification, notifications, callOrder };
}

function createMockWindow({ isSecureContext = true } = {}) {
  const listeners = new Map();
  let focusCalls = 0;
  return {
    isSecureContext,
    get focusCalls() {
      return focusCalls;
    },
    focus() {
      focusCalls += 1;
    },
    addEventListener(type, fn) {
      const list = listeners.get(type) ?? [];
      list.push(fn);
      listeners.set(type, list);
    },
    removeEventListener(type, fn) {
      const list = listeners.get(type) ?? [];
      listeners.set(
        type,
        list.filter((item) => item !== fn),
      );
    },
    dispatchEvent(event) {
      const list = [...(listeners.get(event.type) ?? [])];
      for (const fn of list) {
        fn(event);
      }
    },
    listenerCount(type) {
      return (listeners.get(type) ?? []).length;
    },
  };
}

function createMockBroadcastHub() {
  const channels = new Set();
  return {
    createChannel() {
      const listeners = new Set();
      const ch = {
        onmessage: null,
        addEventListener(type, fn) {
          if (type === "message") listeners.add(fn);
        },
        removeEventListener(type, fn) {
          if (type === "message") listeners.delete(fn);
        },
        postMessage(data) {
          for (const peer of channels) {
            if (peer === ch) continue;
            peer.deliver({ data });
          }
        },
        deliver(ev) {
          if (typeof ch.onmessage === "function") ch.onmessage(ev);
          for (const fn of listeners) fn(ev);
        },
        close() {
          channels.delete(ch);
        },
      };
      channels.add(ch);
      return ch;
    },
  };
}

test("runtime Web Locks serialize concurrent two-tab ingestions into 1 notification and safe click navigation", async (t) => {
  const storage = createMockStorage();
  const locks = createMockLocks();
  const notifEnv = createMockNotificationCtor({ permission: "granted" });
  const win1 = createMockWindow();
  const win2 = createMockWindow();
  const navCalls1 = [];
  const navCalls2 = [];
  let currentNow = 10_000;

  storage.setItem(NOTIF_PREFS_STORAGE_KEY, JSON.stringify(enabledPrefs()));
  const seeded = ingestRadarSnapshot(
    createEmptyNotificationState(),
    enabledPrefs(),
    makeRadarPayload({ timestamp: "2026-12-09T10:00:00Z", opportunities: [] }),
    { requestStartedAtMs: 5_000, nowMs: 5_010 },
    RADAR_DEPS,
  ).nextState;
  storage.setItem(NOTIF_STATE_STORAGE_KEY, JSON.stringify(seeded));

  const runtime1 = createNotificationRuntime({
    storage,
    locks,
    NotificationCtor: notifEnv.MockNotification,
    windowRef: win1,
    broadcastChannel: null,
    now: () => currentNow,
    resolvePublication: screenerPublication,
    buildPbuEpisodeHref: pbuEpisodeHref,
  });
  const runtime2 = createNotificationRuntime({
    storage,
    locks,
    NotificationCtor: notifEnv.MockNotification,
    windowRef: win2,
    broadcastChannel: null,
    now: () => currentNow,
    resolvePublication: screenerPublication,
    buildPbuEpisodeHref: pbuEpisodeHref,
  });

  const stop1 = runtime1.start((href) => navCalls1.push(href));
  const stop2 = runtime2.start((href) => navCalls2.push(href));
  t.after(() => {
    stop1();
    stop2();
  });

  const addPayload = makeRadarPayload({
    timestamp: "2026-12-09T10:01:00Z",
    opportunities: [{ symbol: "BTCUSDT", base_asset: "BTC" }],
  });

  await Promise.all([
    runtime1.ingestSnapshot("radar", addPayload, 9_500),
    runtime2.ingestSnapshot("radar", addPayload, 9_500),
  ]);

  assert.equal(notifEnv.notifications.length, 1);
  assert.equal(notifEnv.notifications[0].title, "5/5 Radar: BTCUSDT added");
  assert.equal(typeof notifEnv.notifications[0].onclick, "function");

  notifEnv.notifications[0].onclick();
  assert.equal(win1.focusCalls, 1);
  assert.equal(notifEnv.notifications[0].closed, true);
  assert.deepEqual(navCalls1, ["/?symbol=BTCUSDT"]);
  assert.deepEqual(navCalls2, []);

  // SNAPSHOT_EVENT_NAME wiring from page polls triggers serialized ingestion as well
  currentNow = 20_000;
  win1.dispatchEvent({
    type: SNAPSHOT_EVENT_NAME,
    detail: {
      endpoint: "radar",
      payload: makeRadarPayload({
        timestamp: "2026-12-09T10:02:00Z",
        opportunities: [{ symbol: "BTCUSDT" }, { symbol: "ETHUSDT" }],
      }),
      requestStartedAtMs: 19_500,
    },
  });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(notifEnv.notifications.length, 2);
  assert.equal(notifEnv.notifications[1].title, "5/5 Radar: ETHUSDT added");
});

test("Review Focus #4: frozen-tab expired/replaced lease is discarded pre-ingest and finally preserves Tab B lease", async () => {
  const storage = createMockStorage();
  const locks = createMockLocks();
  const notifEnv = createMockNotificationCtor({ permission: "granted" });
  const prefs = enabledPrefs({ lists: { radar: true, watchlist: false, pbu: false } });
  storage.setItem(NOTIF_PREFS_STORAGE_KEY, JSON.stringify(prefs));

  const initial = ingestRadarSnapshot(
    createEmptyNotificationState(),
    prefs,
    makeRadarPayload({ timestamp: "2026-12-09T10:00:00Z", opportunities: [] }),
    { requestStartedAtMs: 1_000, nowMs: 1_000 },
    RADAR_DEPS,
  ).nextState;
  storage.setItem(NOTIF_STATE_STORAGE_KEY, JSON.stringify(initial));

  let currentNow = 100_000;
  let seq = 0;
  let resolveTabAFetch;
  let resolveTabBFetch;
  let tabAFetchCount = 0;
  let tabBFetchCount = 0;

  // Simulate frozen tab where setTimeout never fired before wake-up
  const neverFiringTimer = () => 1;
  const noopClear = () => {};

  const tabA = createNotificationRuntime({
    storage,
    locks,
    NotificationCtor: notifEnv.MockNotification,
    windowRef: createMockWindow(),
    broadcastChannel: null,
    now: () => currentNow,
    randomId: () => `tok-${++seq}`,
    setTimeoutImpl: neverFiringTimer,
    clearTimeoutImpl: noopClear,
    fetchImpl: () => {
      tabAFetchCount += 1;
      return new Promise((resolve) => {
        resolveTabAFetch = resolve;
      });
    },
    resolvePublication: screenerPublication,
    buildPbuEpisodeHref: pbuEpisodeHref,
  });

  const tabB = createNotificationRuntime({
    storage,
    locks,
    NotificationCtor: notifEnv.MockNotification,
    windowRef: createMockWindow(),
    broadcastChannel: null,
    now: () => currentNow,
    randomId: () => `tok-${++seq}`,
    setTimeoutImpl: neverFiringTimer,
    clearTimeoutImpl: noopClear,
    fetchImpl: () => {
      tabBFetchCount += 1;
      return new Promise((resolve) => {
        resolveTabBFetch = resolve;
      });
    },
    resolvePublication: screenerPublication,
    buildPbuEpisodeHref: pbuEpisodeHref,
  });

  // Tab A claims lease at t = 100_000 (expires at 125_000) and hangs in fetch
  const tabATick = tabA.runFallbackTick();
  await new Promise((r) => setTimeout(r, 5));
  assert.equal(tabAFetchCount, 1);
  assert.equal(parseNotificationState(storage.getItem(NOTIF_STATE_STORAGE_KEY)).leases.radar?.ownerToken, "tok-1");

  // Advance clock past LEASE_TTL_MS (25_000ms); Tab B claims new lease tok-2
  currentNow = 126_000;
  const tabBTick = tabB.runFallbackTick();
  await new Promise((r) => setTimeout(r, 5));
  assert.equal(tabBFetchCount, 1);
  assert.equal(parseNotificationState(storage.getItem(NOTIF_STATE_STORAGE_KEY)).leases.radar?.ownerToken, "tok-2");

  // While Tab B STILL actively holds tok-2, Tab A's frozen response arrives with stale symbol OLDUSDT
  resolveTabAFetch({
    ok: true,
    json: async () => makeRadarPayload({ timestamp: "2026-12-09T10:01:00Z", opportunities: [{ symbol: "OLDUSDT" }] }),
  });
  await tabATick;

  // Tab A must discard OLDUSDT without mutating baseline or emitting alerts, AND must NOT clear Tab B's lease!
  const midState = parseNotificationState(storage.getItem(NOTIF_STATE_STORAGE_KEY));
  assert.deepEqual(midState.radar.baseline, []);
  assert.equal(notifEnv.notifications.length, 0);
  assert.equal(midState.leases.radar?.ownerToken, "tok-2");

  // Now Tab B resolves with SOLUSDT and emits 1 alert, then clears tok-2
  resolveTabBFetch({
    ok: true,
    json: async () => makeRadarPayload({ timestamp: "2026-12-09T10:02:00Z", opportunities: [{ symbol: "SOLUSDT" }] }),
  });
  await tabBTick;

  const finalState = parseNotificationState(storage.getItem(NOTIF_STATE_STORAGE_KEY));
  assert.deepEqual(finalState.radar.baseline, ["SOLUSDT"]);
  assert.equal(finalState.leases.radar, null);
  assert.equal(notifEnv.notifications.length, 1);
  assert.equal(notifEnv.notifications[0].title, "5/5 Radar: SOLUSDT added");

  // Also verify expired lease without replacement is discarded pre-ingest and cleared by owner's finally
  currentNow = 300_000;
  let resolveAlone;
  const tabAlone = createNotificationRuntime({
    storage,
    locks,
    NotificationCtor: notifEnv.MockNotification,
    windowRef: createMockWindow(),
    broadcastChannel: null,
    now: () => currentNow,
    randomId: () => "tok-alone",
    setTimeoutImpl: neverFiringTimer,
    clearTimeoutImpl: noopClear,
    fetchImpl: () => new Promise((r) => { resolveAlone = r; }),
    resolvePublication: screenerPublication,
    buildPbuEpisodeHref: pbuEpisodeHref,
  });
  const aloneTick = tabAlone.runFallbackTick();
  await new Promise((r) => setTimeout(r, 5));
  assert.equal(parseNotificationState(storage.getItem(NOTIF_STATE_STORAGE_KEY)).leases.radar?.ownerToken, "tok-alone");

  currentNow = 300_000 + LEASE_TTL_MS;
  resolveAlone({
    ok: true,
    json: async () => makeRadarPayload({ timestamp: "2026-12-09T10:05:00Z", opportunities: [{ symbol: "ADAUSDT" }] }),
  });
  await aloneTick;
  const afterAlone = parseNotificationState(storage.getItem(NOTIF_STATE_STORAGE_KEY));
  assert.deepEqual(afterAlone.radar.baseline, ["SOLUSDT"]);
  assert.equal(afterAlone.leases.radar, null);
  assert.equal(notifEnv.notifications.length, 1);
});

test("fallback fetch passes an AbortSignal that aborts at FETCH_ABORT_MS (20_000ms) and releases lease", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const storage = createMockStorage();
  const locks = createMockLocks();
  const notifEnv = createMockNotificationCtor({ permission: "granted" });
  const prefs = enabledPrefs({ lists: { radar: true, watchlist: false, pbu: false } });
  storage.setItem(NOTIF_PREFS_STORAGE_KEY, JSON.stringify(prefs));

  const observedSignals = [];
  const observedUrls = [];
  let rejectFetch;

  const runtime = createNotificationRuntime({
    storage,
    locks,
    NotificationCtor: notifEnv.MockNotification,
    windowRef: createMockWindow(),
    broadcastChannel: null,
    now: () => 200_000,
    randomId: () => "tok-abort",
    fetchImpl: (url, init) => {
      observedUrls.push(url);
      observedSignals.push(init?.signal);
      return new Promise((_resolve, reject) => {
        rejectFetch = reject;
        init?.signal?.addEventListener("abort", () => {
          reject(new Error("Aborted"));
        });
      });
    },
    resolvePublication: screenerPublication,
    buildPbuEpisodeHref: pbuEpisodeHref,
  });

  const tickPromise = runtime.runFallbackTick();
  // Yield microtasks until fetchImpl has been entered
  for (let i = 0; i < 10 && observedSignals.length === 0; i += 1) {
    await Promise.resolve();
  }
  assert.equal(observedSignals.length, 1);
  assert.equal(observedUrls[0], "/api/screener/live");
  assert.ok(!observedUrls[0].includes("refresh=true"));
  assert.ok(observedSignals[0]);
  assert.equal(observedSignals[0].aborted, false);

  t.mock.timers.tick(FETCH_ABORT_MS - 1);
  assert.equal(observedSignals[0].aborted, false);

  t.mock.timers.tick(1);
  assert.equal(observedSignals[0].aborted, true);

  if (typeof rejectFetch === "function") {
    // Signal listener already rejected, wait for tick completion
    await tickPromise;
  }
  const afterState = parseNotificationState(storage.getItem(NOTIF_STATE_STORAGE_KEY));
  assert.equal(afterState.leases.radar, null);
});

test("Review Focus #1 & shared PBU lease: /macro Radar-off fallback recovers Watchlist with 0 Radar alerts and single PBU fetch", async () => {
  const storage = createMockStorage();
  const locks = createMockLocks();
  const notifEnv = createMockNotificationCtor({ permission: "granted" });
  const prefs = enabledPrefs({ lists: { radar: false, watchlist: true, pbu: true } });
  storage.setItem(NOTIF_PREFS_STORAGE_KEY, JSON.stringify(prefs));

  let currentNow = Date.parse("2026-12-09T10:01:00Z");
  let seq = 0;
  const fetchedUrls = [];
  let radarResponse = makeRadarPayload({
    timestamp: "2026-12-09T10:00:00Z",
    opportunities: [{ symbol: "OUSDT" }],
  });
  let watchlistResponse = makeWatchlistPayload({
    generated_at: "2026-12-09T10:00:05Z",
    watchlist: [{ episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" }],
    radar_publication: { status: "current", timestamp: "2026-12-09T10:00:00Z", revision: "s1" },
  });
  let pbuResponse = makePbuPayload({
    active: [makePbuEpisode({ episode_id: "pbu-1", symbol: "ALPHAUSDT" })],
    watchlist_stages: [makePbuStage({ symbol: "STAGEUSDT", observed_at: "2026-12-09T10:00:00Z", expires_at: "2026-12-09T12:00:00Z" })],
  });

  const runtime = createNotificationRuntime({
    storage,
    locks,
    NotificationCtor: notifEnv.MockNotification,
    windowRef: createMockWindow(),
    broadcastChannel: null,
    now: () => currentNow,
    randomId: () => `tok-${++seq}`,
    fetchImpl: async (url) => {
      fetchedUrls.push(url);
      if (url === "/api/screener/live") return { ok: true, json: async () => radarResponse };
      if (url === "/api/watchlist/auto?days=7") return { ok: true, json: async () => watchlistResponse };
      if (url === "/api/screener/pbu-watch") return { ok: true, json: async () => pbuResponse };
      throw new Error(`Unexpected URL: ${url}`);
    },
    resolvePublication: screenerPublication,
    buildPbuEpisodeHref: pbuEpisodeHref,
  });

  // Initial tick seeds radar (silently), watchlist, and single pbu endpoint
  await runtime.runFallbackTick();
  assert.deepEqual(
    [...fetchedUrls].sort(),
    ["/api/screener/live", "/api/screener/pbu-watch", "/api/watchlist/auto?days=7"],
  );
  assert.ok(fetchedUrls.every((u) => !u.includes("refresh=true")));
  assert.equal(notifEnv.notifications.length, 0);

  // Tick 2: Radar degrades to scan_failed while Watchlist exposes OUSDT -> hold engages, 0 alerts
  currentNow += FRESH_WINDOW_MS + 1_000;
  fetchedUrls.length = 0;
  radarResponse = makeRadarPayload({
    timestamp: "2026-12-09T10:02:00Z",
    data_status: "scan_failed",
    opportunities: [],
  });
  watchlistResponse = makeWatchlistPayload({
    generated_at: "2026-12-09T10:02:05Z",
    watchlist: [
      { episode_id: "ep-o", symbol: "OUSDT", direction: "long" },
      { episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" },
    ],
    radar_publication: { status: "scan_failed", timestamp: "2026-12-09T10:01:55Z", revision: "f1" },
  });
  await runtime.runFallbackTick();
  assert.equal(notifEnv.notifications.length, 0);
  assert.equal(parseNotificationState(storage.getItem(NOTIF_STATE_STORAGE_KEY)).watchlistHoldPending, true);

  // Tick 3: Fallback tick samples /api/screener/live silently -> Radar recovers to replace
  currentNow += FRESH_WINDOW_MS + 1_000;
  fetchedUrls.length = 0;
  radarResponse = makeRadarPayload({
    timestamp: "2026-12-09T10:04:00Z",
    opportunities: [{ symbol: "OUSDT" }],
  });
  watchlistResponse = makeWatchlistPayload({
    generated_at: "2026-12-09T10:03:58Z",
    watchlist: [
      { episode_id: "ep-o", symbol: "OUSDT", direction: "long" },
      { episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" },
    ],
    radar_publication: { status: "scan_failed", timestamp: "2026-12-09T10:03:55Z", revision: "f2" },
  });
  await runtime.runFallbackTick();
  assert.equal(fetchedUrls.filter((u) => u === "/api/screener/pbu-watch").length, 1);
  assert.equal(notifEnv.notifications.length, 0);
  assert.equal(parseNotificationState(storage.getItem(NOTIF_STATE_STORAGE_KEY)).radarAuthority.status, "current");

  // Tick 4: Watchlist reconciles after recovery with 0 false alerts
  currentNow += FRESH_WINDOW_MS + 1_000;
  watchlistResponse = makeWatchlistPayload({
    generated_at: "2026-12-09T10:05:05Z",
    watchlist: [{ episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" }],
    radar_publication: { status: "current", timestamp: "2026-12-09T10:04:00Z", revision: "s2" },
  });
  await runtime.runFallbackTick();
  assert.equal(notifEnv.notifications.length, 0);
  const reconciledState = parseNotificationState(storage.getItem(NOTIF_STATE_STORAGE_KEY));
  assert.equal(reconciledState.watchlistHoldPending, false);
  assert.deepEqual(Object.keys(reconciledState.pbu.activeBaseline), ["pbu-1"]);
  assert.deepEqual(Object.keys(reconciledState.pbu.stagedBaseline), ["stage:STAGEUSDT"]);

  // Tick 5: Genuine new Watchlist addition fires Watchlist alert while Radar remains silent
  currentNow += FRESH_WINDOW_MS + 1_000;
  radarResponse = makeRadarPayload({
    timestamp: "2026-12-09T10:07:00Z",
    opportunities: [{ symbol: "OUSDT" }, { symbol: "EXTRAUSDT" }],
  });
  watchlistResponse = makeWatchlistPayload({
    generated_at: "2026-12-09T10:07:05Z",
    watchlist: [
      { episode_id: "ep-def", symbol: "DEFUSDT", direction: "long" },
      { episode_id: "ep-new", symbol: "NEWUSDT", direction: "long" },
    ],
    radar_publication: { status: "current", timestamp: "2026-12-09T10:07:00Z", revision: "s3" },
  });
  await runtime.runFallbackTick();
  assert.equal(notifEnv.notifications.length, 1);
  assert.equal(notifEnv.notifications[0].title, "48h Watchlist: NEWUSDT added");
  assert.deepEqual(notifEnv.notifications[0].data, { href: "/?watchlistEpisode=ep-new" });
});

test("capability degradation: missing navigator.locks, insecure context, and throwing Notification constructor degrade cleanly", async () => {
  const notifEnv = createMockNotificationCtor({ permission: "default" });

  assert.deepEqual(
    detectNotificationSupport({
      locks: null,
      NotificationCtor: notifEnv.MockNotification,
      windowRef: { isSecureContext: true },
    }),
    { supported: false, reason: "no_web_locks", permission: "default" },
  );

  assert.deepEqual(
    detectNotificationSupport({
      locks: createMockLocks(),
      NotificationCtor: notifEnv.MockNotification,
      windowRef: { isSecureContext: false },
    }),
    { supported: false, reason: "insecure_context", permission: "default" },
  );

  assert.deepEqual(
    detectNotificationSupport({
      locks: createMockLocks(),
      NotificationCtor: null,
      windowRef: { isSecureContext: true },
    }),
    { supported: false, reason: "no_notification_api", permission: "unsupported" },
  );

  // Mobile browser simulation: requestPermission succeeds, then new Notification(...) throws
  const storage = createMockStorage();
  const locks = createMockLocks();
  const throwingNotif = createMockNotificationCtor({
    permission: "default",
    requestPermissionResult: "granted",
    throwOnConstruct: true,
  });

  const runtime = createNotificationRuntime({
    storage,
    locks,
    NotificationCtor: throwingNotif.MockNotification,
    windowRef: createMockWindow(),
    broadcastChannel: null,
    now: () => 5_000,
    fetchImpl: async () => {
      throw new Error("Should not fetch after constructor_unsupported");
    },
    resolvePublication: screenerPublication,
    buildPbuEpisodeHref: pbuEpisodeHref,
  });

  let subCalls = 0;
  const unsub = runtime.subscribe(() => {
    subCalls += 1;
  });

  const enableRes = await runtime.enableWithPermission();
  assert.equal(enableRes.ok, false);
  assert.equal(runtime.getPrefs().enabled, false);
  assert.deepEqual(runtime.getSupport(), {
    supported: false,
    reason: "constructor_unsupported",
    permission: "granted",
  });
  assert.ok(subCalls >= 1);

  const testAlertRes = await runtime.sendTestAlert();
  assert.equal(testAlertRes.ok, false);
  assert.equal(testAlertRes.reason, "constructor_unsupported");
  unsub();
});

test("prompt opt-in calls requestPermission before any lock, fires confirmation alert, and runs single-flight baseline fetches immediately", async () => {
  const storage = createMockStorage();
  const locks = createMockLocks();
  const notifEnv = createMockNotificationCtor({
    permission: "default",
    requestPermissionResult: "granted",
  });

  let currentNow = 50_000;
  let seq = 0;
  const fetchStarted = [];
  let resolveRadar;
  let resolveWl;
  let resolvePbu;

  // Pre-seed an old lastSampledAtMs within 65s to prove prompt opt-in clears & samples immediately
  const priorState = {
    ...createEmptyNotificationState(),
    lastSampledAtMs: { radar: 45_000, watchlist: 45_000, pbu: 45_000 },
  };
  storage.setItem(NOTIF_STATE_STORAGE_KEY, JSON.stringify(priorState));

  const makeEnv = () => ({
    storage,
    locks,
    NotificationCtor: notifEnv.MockNotification,
    windowRef: createMockWindow(),
    broadcastChannel: null,
    now: () => currentNow,
    randomId: () => `tok-${++seq}`,
    fetchImpl: (url) => {
      fetchStarted.push(url);
      if (url === "/api/screener/live") return new Promise((r) => { resolveRadar = r; });
      if (url === "/api/watchlist/auto?days=7") return new Promise((r) => { resolveWl = r; });
      if (url === "/api/screener/pbu-watch") return new Promise((r) => { resolvePbu = r; });
      throw new Error(`Unexpected URL ${url}`);
    },
    resolvePublication: screenerPublication,
    buildPbuEpisodeHref: pbuEpisodeHref,
  });

  const runtimeA = createNotificationRuntime(makeEnv());
  const runtimeB = createNotificationRuntime(makeEnv());

  // Verify requestPermission happens before any lock acquisition
  const enablePromise = runtimeA.enableWithPermission();
  assert.equal(notifEnv.callOrder[0], "requestPermission");
  assert.equal(locks.events.length, 0);

  // Wait until the prompt baseline fetches have started
  for (let i = 0; i < 20 && fetchStarted.length < 3; i += 1) {
    await new Promise((r) => setTimeout(r, 2));
  }
  assert.equal(notifEnv.notifications.length, 1);
  assert.equal(notifEnv.notifications[0].title, "Atlas Notifications Enabled");
  assert.deepEqual(
    [...fetchStarted].sort(),
    ["/api/screener/live", "/api/screener/pbu-watch", "/api/watchlist/auto?days=7"],
  );

  // Concurrent second tab trying immediate baseline sampling respects active leases (single-flight: zero extra fetches)
  await runtimeB.runFallbackTick(true);
  assert.equal(fetchStarted.length, 3);

  resolveRadar({ ok: true, json: async () => makeRadarPayload({ opportunities: [{ symbol: "BTCUSDT" }] }) });
  resolveWl({ ok: true, json: async () => makeWatchlistPayload({ watchlist: [{ episode_id: "ep-1", symbol: "SOLUSDT", direction: "long" }] }) });
  resolvePbu({ ok: true, json: async () => makePbuPayload({ active: [makePbuEpisode()] }) });

  const res = await enablePromise;
  assert.equal(res.ok, true);
  assert.equal(runtimeA.getPrefs().enabled, true);

  const stateAfter = parseNotificationState(storage.getItem(NOTIF_STATE_STORAGE_KEY));
  assert.deepEqual(stateAfter.radar.baseline, ["BTCUSDT"]);
  assert.deepEqual(Object.keys(stateAfter.watchlist.baseline), ["SOLUSDT:long"]);
  assert.deepEqual(Object.keys(stateAfter.pbu.activeBaseline), ["pbu-42"]);
  // Confirmation notification only (0 alerts from initial baseline seeding)
  assert.equal(notifEnv.notifications.length, 1);
});

test("cross-tab BroadcastChannel/storage sync, permission change on focus, and href security hygiene", async (t) => {
  const storage = createMockStorage();
  const locks = createMockLocks();
  const notifEnv = createMockNotificationCtor({ permission: "granted" });
  const hub = createMockBroadcastHub();
  const win1 = createMockWindow();
  const win2 = createMockWindow();

  const runtime1 = createNotificationRuntime({
    storage,
    locks,
    NotificationCtor: notifEnv.MockNotification,
    windowRef: win1,
    broadcastChannel: hub.createChannel(),
    now: () => 10_000,
    resolvePublication: screenerPublication,
    buildPbuEpisodeHref: pbuEpisodeHref,
  });
  const runtime2 = createNotificationRuntime({
    storage,
    locks,
    NotificationCtor: notifEnv.MockNotification,
    windowRef: win2,
    broadcastChannel: hub.createChannel(),
    now: () => 10_000,
    resolvePublication: screenerPublication,
    buildPbuEpisodeHref: pbuEpisodeHref,
  });

  const navCalls = [];
  const stop1 = runtime1.start((href) => navCalls.push(href));
  const stop2 = runtime2.start(() => {});
  t.after(() => {
    stop1();
    stop2();
  });

  let sub2Updates = 0;
  const unsub2 = runtime2.subscribe(() => {
    sub2Updates += 1;
  });
  t.after(unsub2);

  await runtime1.setMasterEnabled(true);
  await runtime1.setEventEnabled("removed", false);
  assert.equal(runtime2.getPrefs().enabled, true);
  assert.equal(runtime2.getPrefs().events.removed, false);
  assert.ok(sub2Updates >= 2);

  // External permission revocation updates support state on focus
  notifEnv.MockNotification.permission = "denied";
  win2.dispatchEvent({ type: "focus" });
  assert.equal(runtime2.getSupport().permission, "denied");

  // Restore permission and ensure malicious pbuEpisodeHref return value is sanitized and never passed to onNavigate
  notifEnv.MockNotification.permission = "granted";
  let malNow = Date.parse("2026-12-09T10:00:00Z");
  const maliciousPbuRuntime = createNotificationRuntime({
    storage: createMockStorage(),
    locks: createMockLocks(),
    NotificationCtor: notifEnv.MockNotification,
    windowRef: win1,
    broadcastChannel: null,
    now: () => malNow,
    resolvePublication: screenerPublication,
    buildPbuEpisodeHref: () => "//evil.example/phish",
  });
  const stopMal = maliciousPbuRuntime.start((href) => navCalls.push(href));
  t.after(stopMal);
  await maliciousPbuRuntime.setMasterEnabled(true);
  malNow = Date.parse("2026-12-09T10:02:00Z");
  await maliciousPbuRuntime.ingestSnapshot("pbu", makePbuPayload({ active: [] }), Date.parse("2026-12-09T10:01:00Z"));
  malNow = Date.parse("2026-12-09T10:05:00Z");
  await maliciousPbuRuntime.ingestSnapshot(
    "pbu",
    makePbuPayload({
      latest_cycle: {
        cycle_id: "c2",
        evaluated_at: "2026-12-09T10:04:00Z",
        status: "ok",
        policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
        active_count: 1,
      },
      active: [makePbuEpisode({ episode_id: "pbu-42", symbol: "BTCUSDT", updated_at: "2026-12-09T10:04:00Z" })],
    }),
    Date.parse("2026-12-09T10:04:10Z"),
  );
  const lastNotif = notifEnv.notifications.at(-1);
  assert.ok(lastNotif);
  lastNotif.onclick();
  assert.deepEqual(navCalls, ["/watchlist?tab=shadow"]);
  assert.ok(navCalls.every((href) => href.startsWith("/") && !href.startsWith("//") && !href.startsWith("/\\")));

  // sendTestAlert happy path + toggling watchlist with radar disabled prompts radar & watchlist sampling only
  const testRes = await runtime1.sendTestAlert();
  assert.equal(testRes.ok, true);
  assert.equal(notifEnv.notifications.at(-1)?.title, "Atlas Test Alert");

  const listToggleFetches = [];
  let toggleNow = Date.parse("2026-12-09T10:10:00Z");
  const toggleStorage = createMockStorage();
  toggleStorage.setItem(
    NOTIF_PREFS_STORAGE_KEY,
    JSON.stringify(enabledPrefs({ lists: { radar: false, watchlist: false, pbu: true } })),
  );
  toggleStorage.setItem(
    NOTIF_STATE_STORAGE_KEY,
    JSON.stringify({
      ...createEmptyNotificationState(),
      enabledAtMs: { radar: toggleNow - 10_000, watchlist: toggleNow - 10_000, pbu: toggleNow - 10_000 },
      lastSampledAtMs: { radar: toggleNow - 5_000, watchlist: toggleNow - 5_000, pbu: toggleNow - 5_000 },
      pbu: {
        ...createEmptyNotificationState().pbu,
        lastRequestStartedAtMs: toggleNow - 6_000,
      },
    }),
  );
  const toggleRuntime = createNotificationRuntime({
    storage: toggleStorage,
    locks: createMockLocks(),
    NotificationCtor: notifEnv.MockNotification,
    windowRef: win1,
    broadcastChannel: null,
    now: () => toggleNow,
    fetchImpl: async (url) => {
      listToggleFetches.push(url);
      if (url === "/api/screener/live") {
        return { ok: true, json: async () => makeRadarPayload({ timestamp: "2026-12-09T10:10:00Z" }) };
      }
      if (url === "/api/watchlist/auto?days=7") {
        return { ok: true, json: async () => makeWatchlistPayload({ generated_at: "2026-12-09T10:10:00Z" }) };
      }
      return { ok: true, json: async () => makePbuPayload() };
    },
    resolvePublication: screenerPublication,
    buildPbuEpisodeHref: pbuEpisodeHref,
  });
  await toggleRuntime.setListEnabled("watchlist", true);
  assert.deepEqual([...listToggleFetches].sort(), ["/api/screener/live", "/api/watchlist/auto?days=7"]);
});

test("PBU stage transition (early_watch <-> exhaustion_staging) does not fire false add/remove alerts", () => {
  const prefs = enabledPrefs({ lists: { radar: false, watchlist: false, pbu: true } });
  const baseState = createEmptyNotificationState();
  const deps = { buildPbuEpisodeHref: pbuEpisodeHref };

  // Seed baseline with SOLUSDT in early_watch
  const t1 = Date.parse("2026-12-09T10:00:00Z");
  const seeded = ingestPbuSnapshot(
    baseState,
    prefs,
    makePbuPayload({
      latest_cycle: {
        status: "ok",
        policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
        evaluated_at: "2026-12-09T10:00:00Z",
        active_count: 0,
        enrolled_count: 0,
        resolved_count: 0,
      },
      watchlist_stages: [
        {
          symbol: "SOLUSDT",
          stage: "early_watch",
          observed_at: "2026-12-09T10:00:00Z",
          expires_at: "2026-12-09T11:15:00Z",
        },
      ],
    }),
    { requestStartedAtMs: t1, nowMs: t1 + 1000 },
    deps,
  );
  assert.equal(seeded.accepted, true);
  assert.equal(seeded.alerts.length, 0);
  assert.deepEqual(Object.keys(seeded.nextState.pbu.stagedBaseline), ["stage:SOLUSDT"]);
  assert.equal(seeded.nextState.pbu.stagedBaseline["stage:SOLUSDT"].stage, "early_watch");

  // Promote SOLUSDT from early_watch -> exhaustion_staging: must produce ZERO membership alerts
  const t2 = Date.parse("2026-12-09T10:05:00Z");
  const promoted = ingestPbuSnapshot(
    seeded.nextState,
    prefs,
    makePbuPayload({
      latest_cycle: {
        status: "ok",
        policy_version: "pbu-shadow-watch-v4.1-fast-blowoff",
        evaluated_at: "2026-12-09T10:05:00Z",
        active_count: 0,
        enrolled_count: 0,
        resolved_count: 0,
      },
      watchlist_stages: [
        {
          symbol: "SOLUSDT",
          stage: "exhaustion_staging",
          observed_at: "2026-12-09T10:05:00Z",
          expires_at: "2026-12-09T11:20:00Z",
        },
      ],
    }),
    { requestStartedAtMs: t2, nowMs: t2 + 1000 },
    deps,
  );
  assert.equal(promoted.accepted, true);
  assert.equal(promoted.alerts.length, 0);
  assert.deepEqual(Object.keys(promoted.nextState.pbu.stagedBaseline), ["stage:SOLUSDT"]);
  assert.equal(promoted.nextState.pbu.stagedBaseline["stage:SOLUSDT"].stage, "exhaustion_staging");

  // Legacy persisted key ("early_watch:SOLUSDT") normalizes cleanly to "stage:SOLUSDT" on reload
  const reloaded = parseNotificationState(
    JSON.stringify({
      ...promoted.nextState,
      pbu: {
        ...promoted.nextState.pbu,
        stagedBaseline: {
          "early_watch:SOLUSDT": { symbol: "SOLUSDT", stage: "early_watch" },
        },
      },
    }),
  );
  assert.deepEqual(Object.keys(reloaded.pbu.stagedBaseline), ["stage:SOLUSDT"]);
});

test("runtime suppresses OS notifications and skips fallback fetch when state persistence fails", async () => {
  let currentNow = Date.parse("2026-12-09T10:00:00Z");
  const backing = new Map();
  let failStateWrites = false;
  const flakyStorage = {
    getItem(key) {
      return backing.has(key) ? backing.get(key) : null;
    },
    setItem(key, value) {
      if (failStateWrites && key === NOTIF_STATE_STORAGE_KEY) {
        throw new Error("QuotaExceededError");
      }
      backing.set(key, String(value));
    },
    removeItem(key) {
      backing.delete(key);
    },
  };

  flakyStorage.setItem(NOTIF_PREFS_STORAGE_KEY, JSON.stringify(enabledPrefs()));
  flakyStorage.setItem(NOTIF_STATE_STORAGE_KEY, JSON.stringify(createEmptyNotificationState()));

  const notifEnv = createMockNotificationCtor({ permission: "granted" });
  const win = createMockWindow({ isSecureContext: true });
  const locks = createMockLocks();
  let fetchCalls = 0;

  const runtime = createNotificationRuntime({
    storage: flakyStorage,
    locks,
    NotificationCtor: notifEnv.MockNotification,
    windowRef: win,
    broadcastChannel: null,
    now: () => currentNow,
    fetchImpl: async () => {
      fetchCalls += 1;
      return { ok: true, json: async () => makeRadarPayload({ timestamp: "2026-12-09T10:02:00Z" }) };
    },
    resolvePublication: screenerPublication,
    buildPbuEpisodeHref: pbuEpisodeHref,
  });

  // Seed baseline cleanly while storage works
  const seed = await runtime.ingestSnapshot(
    "radar",
    makeRadarPayload({ timestamp: "2026-12-09T10:00:00Z", opportunities: [{ symbol: "BTCUSDT" }] }),
    currentNow,
  );
  assert.equal(seed.accepted, true);
  assert.equal(notifEnv.notifications.length, 0);

  // Now simulate storage quota failure on baseline update: must reject and emit ZERO notifications
  failStateWrites = true;
  currentNow = Date.parse("2026-12-09T10:01:00Z");
  const failedPersist = await runtime.ingestSnapshot(
    "radar",
    makeRadarPayload({
      timestamp: "2026-12-09T10:01:00Z",
      opportunities: [{ symbol: "BTCUSDT" }, { symbol: "ETHUSDT" }],
    }),
    currentNow,
  );
  assert.equal(failedPersist.accepted, false);
  assert.equal(failedPersist.rejectedReason, "state_persist_failed");
  assert.equal(failedPersist.alerts.length, 0);
  assert.equal(notifEnv.notifications.length, 0);

  // Fallback poll must also skip network fetch if lease claim write fails
  currentNow = Date.parse("2026-12-09T10:05:00Z");
  await runtime.runFallbackTick(true);
  assert.equal(fetchCalls, 0);

  // Once storage recovers, ingesting succeeds and fires exactly ONE notification (no duplicate storm)
  failStateWrites = false;
  const recovered = await runtime.ingestSnapshot(
    "radar",
    makeRadarPayload({
      timestamp: "2026-12-09T10:05:00Z",
      opportunities: [{ symbol: "BTCUSDT" }, { symbol: "ETHUSDT" }],
    }),
    currentNow,
  );
  assert.equal(recovered.accepted, true);
  assert.equal(notifEnv.notifications.length, 1);
  assert.ok(notifEnv.notifications[0].title.includes("ETHUSDT"));
});

test("preserveWatchlistSelectionOnRadarClear preserves linked WATCHLIST_48H episodes while clearing Radar cards", () => {
  const watchlistOpp = { symbol: "SOLUSDT", radar_status: "WATCHLIST_48H" };
  const radarOpp = { symbol: "BTCUSDT", radar_status: "FRESH_COIL" };
  assert.equal(preserveWatchlistSelectionOnRadarClear(watchlistOpp), watchlistOpp);
  assert.equal(preserveWatchlistSelectionOnRadarClear(radarOpp), null);
  assert.equal(preserveWatchlistSelectionOnRadarClear(null), null);
});
