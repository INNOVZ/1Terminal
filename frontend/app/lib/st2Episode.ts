/**
 * Shared types and pure URL / disjointness helpers for ST2 Relative-Strength Momentum (Beta)
 * episodes displayed in the main `/` Watchlist sidebar and `/watchlist?tab=st2`.
 *
 * Intentionally contains zero relative imports so Node native TS tests and Next.js
 * both execute this module directly.
 */

export interface ST2Episode {
  episode_id: string;
  scan_id: string;
  slot: number;
  symbol: string;
  direction: "long";
  decision_at: string;
  expires_at: string;
  remaining_seconds: number;
  entry_price: number;
  stop_price: number;
  target_price: number;
  stop_distance_pct: number;
  target_r_multiple: number;
  rs6_pp: number;
  delta_rs6_3h_pp: number | null;
  return_6h_pct: number;
  turnover_acceleration: number | null;
  pool_size: number;
  core_lane_in_scan: string | null;
  status: "ACTIVE" | "TARGET_REACHED" | "STOP_BREACHED" | "EXPIRED_24H" | "EXPIRED_PENDING_SCAN" | string;
  last_price: number;
  last_observed_at: string;
  current_return_pct: number;
  peak_mfe_pct: number;
  worst_mae_pct: number;
  resolved_at: string | null;
  resolved_price: number | null;
  resolved_return_pct: number | null;
  realized_net_r: number | null;
  resolution_reason: string | null;
  coverage_note: string | null;
}

export function st2EpisodeHref(episodeId: string): string {
  return `/?st2Episode=${encodeURIComponent(episodeId)}`;
}

/**
 * Filter active ST2 episodes strictly disjoint from live 5/5 Radar symbols
 * and expired episodes so ST2 never duplicates live Radar cards.
 */
export function filterDisjointActiveSt2Episodes(
  episodes: readonly ST2Episode[],
  radarSymbols: readonly string[],
  nowMs: number = Date.now(),
): ST2Episode[] {
  const radarSet = new Set(radarSymbols.map((s) => s.toUpperCase()));
  const seen = new Set<string>();
  const out: ST2Episode[] = [];
  for (const ep of episodes) {
    if (ep.status !== "ACTIVE") continue;
    const sym = ep.symbol.toUpperCase();
    if (!/^[A-Z0-9]{2,24}$/.test(sym)) continue;
    if (radarSet.has(sym) || seen.has(sym)) continue;
    const expMs = Date.parse(ep.expires_at);
    if (Number.isFinite(expMs) && expMs <= nowMs) continue;
    seen.add(sym);
    out.push(ep);
  }
  return out;
}

export function formatSt2Remaining(expiresIso: string, fallbackSeconds: number, nowMs: number = Date.now()): string {
  const expMs = Date.parse(expiresIso);
  const diffSec = Number.isFinite(expMs)
    ? Math.max(0, Math.floor((expMs - nowMs) / 1000))
    : Math.max(0, Math.floor(fallbackSeconds));
  if (diffSec <= 0) return "0m";
  const hrs = Math.floor(diffSec / 3600);
  const mins = Math.floor((diffSec % 3600) / 60);
  return hrs > 0 ? `${hrs}h ${mins}m` : `${mins}m`;
}
