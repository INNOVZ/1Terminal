export interface PbuShadowEpisode {
  episode_id: string;
  symbol: string;
  base_asset: string;
  direction: string;
  shadow_only: boolean;
  track: string;
  state: string;
  watchlist_status?: string;
  enrolled_at: string;
  expires_at: string;
  updated_at: string;
  entry_price: number;
  stop_price: number;
  target_price: number;
  risk_pct: number;
  breakdown_rvol_12h: number | null;
  peak_price: number;
  hours_since_peak: number;
  pre_peak_pump_pct: number;
  volume_decay_ratio: number | null;
  rsi_1h: number | null;
  conviction_tier: "tier_a" | "tier_b" | string;
  rel_ret_6h_vs_btc: number | null;
  below_ema80: boolean | null;
  prior_staging_cycles: number;
  be_stop_armed: boolean;
  be_simulated_r: number | null;
  drawdown_from_peak_pct: number;
  quote_volume_24h: number;
  latest_price: number;
  current_return_pct: number;
  peak_mfe_pct: number;
  worst_mae_pct: number;
  resolved_at: string | null;
  resolved_price_as_of?: string | null;
  minute_expiry_pending?: boolean;
  resolved_price: number | null;
  resolved_return_pct: number | null;
  realized_r: number | null;
  resolution_reason: string | null;
  coverage_complete: boolean;
  coverage_gap_reason: string | null;
  policy_version: string;
  breakdown_trigger?: {
    price: string;
    price_tick: string;
    retest_ema20: string;
    frozen_at: string;
    rule_version: string;
    source_bars: { opened_at: string; closed_at: string; open: string; high: string; low: string; close: string }[];
  } | null;
  breakdown_observation?: {
    bar_closed_at: string;
    observed_at: string;
    close_price: string;
  } | null;
}

export interface PbuEpisodeView {
  record_kind: "pbu_shadow_episode";
  current_policy_version: string;
  episode: PbuShadowEpisode;
}

export function pbuEpisodeHref(episodeId: string): string {
  return `/?pbuEpisode=${encodeURIComponent(episodeId)}`;
}

export interface PbuWatchlistStage {
  symbol: string;
  stage: "exhaustion_staging" | "early_watch";
  reason: string;
  observed_at: string;
  expires_at: string;
}

const watchlistStatusLabels: Readonly<Record<string, string>> = {
  resolved: "Resolved shadow episode",
  outcome_pending: "Expiry evidence pending",
  window_ended: "Observation window ended",
  prior_policy: "Prior policy",
  evidence_unavailable: "Evidence incomplete",
  observation_stale: "Observation stale",
  no_recorded_trigger: "No recorded trigger",
  awaiting_breakdown: "Awaiting closed-bar breakdown",
  handoff_window_ended: "Shadow recheck window ended",
  eligible_for_shadow_recheck: "Breakdown observed · eligible for shadow recheck",
  breakdown_observed: "Breakdown observed",
};

export function pbuWatchlistStatusLabel(status?: string): string {
  return (status && Object.hasOwn(watchlistStatusLabels, status) && watchlistStatusLabels[status])
    || "Shadow observation";
}
