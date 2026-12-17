import test from "node:test";
import assert from "node:assert/strict";
import {
  filterDisjointActiveSt2Episodes,
  formatSt2Remaining,
  st2EpisodeHref,
} from "../app/lib/st2Episode.ts";

function makeEpisode(overrides = {}) {
  return {
    episode_id: "ranked-st2-observer-v2:rs6:62411:GENIUSUSDT",
    scan_id: "scan-1",
    slot: 62411,
    symbol: "GENIUSUSDT",
    direction: "long",
    decision_at: "2026-12-16T19:01:00+00:00",
    expires_at: "2026-12-17T19:01:00+00:00",
    remaining_seconds: 36000,
    entry_price: 1.0,
    stop_price: 0.95,
    target_price: 1.075,
    stop_distance_pct: 5.0,
    target_r_multiple: 1.5,
    rs6_pp: 5.2,
    delta_rs6_3h_pp: 1.1,
    return_6h_pct: 4.5,
    turnover_acceleration: 3.2,
    pool_size: 4,
    core_lane_in_scan: null,
    status: "ACTIVE",
    last_price: 1.02,
    last_observed_at: "2026-12-17T02:01:00+00:00",
    current_return_pct: 2.0,
    peak_mfe_pct: 2.5,
    worst_mae_pct: -0.5,
    resolved_at: null,
    resolved_price: null,
    resolved_return_pct: null,
    realized_net_r: null,
    resolution_reason: null,
    coverage_note: null,
    ...overrides,
  };
}

test("filterDisjointActiveSt2Episodes excludes live Radar symbols, resolved rows, expired rows, and duplicates", () => {
  const nowMs = Date.parse("2026-12-17T03:00:00Z");
  const rows = [
    makeEpisode({ symbol: "GENIUSUSDT", episode_id: "ep-1" }),
    makeEpisode({ symbol: "GENIUSUSDT", episode_id: "ep-dup" }),
    makeEpisode({ symbol: "1000PEPEUSDT", episode_id: "ep-on-radar" }),
    makeEpisode({ symbol: "OPGUSDT", episode_id: "ep-stopped", status: "STOP_BREACHED" }),
    makeEpisode({ symbol: "OLDUSDT", episode_id: "ep-expired", expires_at: "2026-12-17T02:00:00+00:00" }),
    makeEpisode({ symbol: "USELESSUSDT", episode_id: "ep-2" }),
  ];

  const out = filterDisjointActiveSt2Episodes(rows, ["1000PEPEUSDT"], nowMs);
  assert.deepEqual(
    out.map((e) => e.symbol),
    ["GENIUSUSDT", "USELESSUSDT"],
  );
});

test("st2EpisodeHref encodes episode IDs and formatSt2Remaining formats countdown cleanly", () => {
  assert.equal(
    st2EpisodeHref("ranked-st2-observer-v2:rs6:62411:GENIUSUSDT"),
    "/?st2Episode=ranked-st2-observer-v2%3Ars6%3A62411%3AGENIUSUSDT",
  );
  const nowMs = Date.parse("2026-12-17T03:00:00Z");
  assert.equal(formatSt2Remaining("2026-12-17T19:30:00+00:00", 0, nowMs), "16h 30m");
  assert.equal(formatSt2Remaining("2026-12-17T03:45:00+00:00", 0, nowMs), "45m");
  assert.equal(formatSt2Remaining("2026-12-17T02:00:00+00:00", 0, nowMs), "0m");
});
