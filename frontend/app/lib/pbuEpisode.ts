export interface PbuChecklistItem {
  title: string;
  passed: boolean;
  status?: "passed" | "failed" | "unknown";
  detail: string;
}

export interface PbuShadowEpisode {
  episode_id: string;
  symbol: string;
  base_asset: string;
  direction: string;
  shadow_only: boolean;
  track: string;
  state: string;
  watchlist_status?: string;
  radar_lane?: "ON_RADAR" | "WATCHLIST" | "SHADOW_ONLY" | "RESOLVED" | string;
  graduation_reason?: string | null;
  remaining_net_rr?: number | null;
  enrolled_at: string;
  expires_at: string;
  updated_at: string;
  entry_price: number;
  stop_price: number;
  target_price: number;
  targets?: number[];
  risk_reward_ratio?: number;
  risk_pct: number;
  breakdown_rvol_12h: number | null;
  peak_price: number;
  hours_since_peak: number;
  pre_peak_pump_pct: number;
  net_pump_vs_72h_open_pct?: number | null;
  peak_vs_98h_high_ratio?: number | null;
  true_net_pump_ge_15?: boolean | null;
  dist_below_1h_ema20_pct?: number | null;
  ema20_dist_le_6?: boolean | null;
  htf_pump_14d_pct?: number | null;
  htf_dd_14d_pct?: number | null;
  htf_pos_14d?: number | null;
  volume_decay_ratio: number | null;
  rsi_1h: number | null;
  conviction_tier: "tier_a" | "tier_b" | string;
  conviction_score_raw?: number | null;
  conviction_score_max?: number;
  rel_ret_6h_vs_btc: number | null;
  below_ema80: boolean | null;
  prior_staging_cycles: number;
  be_stop_armed: boolean;
  be_simulated_r: number | null;
  partial_t1_armed?: boolean;
  partial_t1_be_simulated_r?: number | null;
  partial_t1_075r_armed?: boolean;
  partial_t1_075r_be_simulated_r?: number | null;
  range_48h_pct?: number;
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
  checklist?: PbuChecklistItem[];
  gates_passed?: number;
  gates_total?: number;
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
  enrollment_derivatives?: {
    schema: string;
    captured_at: string | null;
    snapshot_observed_at: string | null;
    funding_rate: number | null;
    basis_rate: number | null;
    open_interest_change_1h: number | null;
    open_interest_change_4h: number | null;
    open_interest_change_24h: number | null;
    taker_buy_sell_ratio_1h: number | null;
    taker_buy_sell_ratio_4h: number | null;
    ratio_metric_name: string;
    degraded_telemetry: boolean;
    missing_reason: string | null;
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
  radar_lane?: "WATCHLIST" | string;
  last_price?: number | null;
  tick_size?: string | null;
  projected_entry?: number | null;
  projected_stop?: number | null;
  projected_trigger?: number | null;
  projected_targets?: number[] | null;
  risk_pct?: number | null;
  risk_reward_ratio?: number | null;
  conviction_tier?: "tier_a" | "tier_b" | string | null;
  pre_peak_pump_pct?: number | null;
  net_pump_vs_72h_open_pct?: number | null;
  peak_vs_98h_high_ratio?: number | null;
  true_net_pump_ge_15?: boolean | null;
  dist_below_1h_ema20_pct?: number | null;
  ema20_dist_le_6?: boolean | null;
  htf_pump_14d_pct?: number | null;
  htf_dd_14d_pct?: number | null;
  htf_pos_14d?: number | null;
  drawdown_from_peak_pct?: number | null;
  range_48h_pct?: number | null;
  rsi_1h?: number | null;
  rel_ret_6h_vs_btc?: number | null;
  volume_decay_ratio?: number | null;
  below_ema80?: boolean | null;
  ema20_1h?: number | null;
  ema50_1h?: number | null;
  vwap_24h?: number | null;
  checklist?: PbuChecklistItem[];
  gates_passed?: number;
  gates_total?: number;
}

function isDeadCatBounceBelowNet72hPump(netPump72h?: number | null): boolean {
  return typeof netPump72h === "number" && Number.isFinite(netPump72h) && netPump72h < 15;
}

function isStaleLowerHighBelow98hPeak(peakRatio98h?: number | null): boolean {
  return typeof peakRatio98h === "number" && Number.isFinite(peakRatio98h) && peakRatio98h < 0.9;
}

function isPreT1RunningPbuWinner(episode: PbuShadowEpisode): boolean {
  if (
    episode.radar_lane !== "SHADOW_ONLY" ||
    episode.graduation_reason !== "remaining_net_rr_below_1_25"
  ) {
    return false;
  }
  if (episode.partial_t1_armed === true) return false;
  const entry = Number(episode.entry_price);
  const stop = Number(episode.stop_price);
  const latest = Number(episode.latest_price);
  if (
    !Number.isFinite(entry) ||
    !Number.isFinite(stop) ||
    !Number.isFinite(latest) ||
    entry <= 0 ||
    stop <= entry ||
    latest <= 0
  ) {
    return false;
  }
  const t1 = pbuEffectiveTargets(episode)[0] ?? (entry - (stop - entry));
  return Number.isFinite(t1) && t1 > 0 && t1 < entry && latest < entry && latest > t1 * (1 + 1e-9);
}

export function isPbuMainWatchlistEpisode(episode: PbuShadowEpisode): boolean {
  if (isDeadCatBounceBelowNet72hPump(episode.net_pump_vs_72h_open_pct)) return false;
  if (isStaleLowerHighBelow98hPeak(episode.peak_vs_98h_high_ratio)) return false;
  return episode.state === "watching" && episode.direction === "short"
    && episode.shadow_only === true && episode.coverage_complete === true
    && (episode.radar_lane === "WATCHLIST" || isPreT1RunningPbuWinner(episode));
}

function hasVerifiedPbuPriorPump(pump72h?: number | null): pump72h is number {
  return typeof pump72h === "number" && Number.isFinite(pump72h) && pump72h >= 20;
}

export function isPbuMainWatchlistStage(stage: PbuWatchlistStage): boolean {
  if (stage.radar_lane !== "WATCHLIST") return false;
  if (stage.stage !== "exhaustion_staging") return false;
  if (stage.reason !== "awaiting_ordered_ema20_retest") return false;
  if (!hasVerifiedPbuPriorPump(stage.pre_peak_pump_pct)) return false;
  if (isDeadCatBounceBelowNet72hPump(stage.net_pump_vs_72h_open_pct)) return false;
  if (isStaleLowerHighBelow98hPeak(stage.peak_vs_98h_high_ratio)) return false;
  if (typeof stage.rsi_1h === "number" && stage.rsi_1h < 30) return false;
  if (typeof stage.drawdown_from_peak_pct === "number" && stage.drawdown_from_peak_pct < -50) return false;
  if (typeof stage.rel_ret_6h_vs_btc === "number" && stage.rel_ret_6h_vs_btc >= 3) return false;
  if (
    typeof stage.last_price === "number" &&
    typeof stage.ema20_1h === "number" &&
    stage.last_price > 0 &&
    stage.ema20_1h > 0
  ) {
    const maxBelow = stage.pre_peak_pump_pct >= 60 ? 10 : 8;
    if (((stage.ema20_1h - stage.last_price) / stage.ema20_1h) * 100 > maxBelow) return false;
  }
  return true;
}

export function pbuEffectiveTargets(episode: {
  entry_price: number;
  stop_price: number;
  target_price: number;
  targets?: number[] | null;
}): number[] {
  if (Array.isArray(episode.targets) && episode.targets.length > 0) {
    return episode.targets.filter((t) => Number.isFinite(t) && t > 0);
  }
  const entry = Number(episode.entry_price);
  const stop = Number(episode.stop_price);
  const t2 = Number(episode.target_price);
  if (!Number.isFinite(entry) || !Number.isFinite(stop) || !Number.isFinite(t2) || entry <= 0 || stop <= entry) {
    return Number.isFinite(t2) && t2 > 0 ? [t2] : [];
  }
  const risk = stop - entry;
  const t1 = entry - risk;
  const t3 = entry - 3 * risk;
  const out: number[] = [];
  if (t1 < entry && t1 > t2) out.push(t1);
  if (t2 > 0 && t2 < entry) out.push(t2);
  if (t3 > 0 && t3 < t2) out.push(t3);
  return out;
}

export function pbuBreakdownLevel(episode?: PbuShadowEpisode, stage?: PbuWatchlistStage | null): number | undefined {
  const level = Number(episode ? episode.breakdown_trigger?.price : stage?.projected_trigger);
  return Number.isFinite(level) && level > 0 ? level : undefined;
}

export type PbuWatchlistCard =
  | { kind: "active"; symbol: string; episode: PbuShadowEpisode }
  | { kind: "staged"; symbol: string; stage: PbuWatchlistStage };

export function rankPbuWatchlistCards(
  episodes: readonly PbuShadowEpisode[],
  stages: readonly PbuWatchlistStage[],
  occupiedSymbols: readonly string[],
  now = Date.now(),
): PbuWatchlistCard[] {
  const active = episodes.filter((episode) => isPbuMainWatchlistEpisode(episode)
    && Date.parse(episode.enrolled_at) <= now && now < Date.parse(episode.expires_at))
    .sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at) || a.episode_id.localeCompare(b.episode_id));
  const staged = stages.filter((stage) => isPbuMainWatchlistStage(stage)
    && Date.parse(stage.observed_at) <= now && now < Date.parse(stage.expires_at))
    .sort((a, b) => Date.parse(b.observed_at) - Date.parse(a.observed_at) || a.symbol.localeCompare(b.symbol));
  const cards: PbuWatchlistCard[] = [
    ...active.filter((episode) => pbuBreakdownLevel(episode) !== undefined)
      .map((episode) => ({ kind: "active" as const, symbol: episode.symbol, episode })),
    ...staged.map((stage) => ({ kind: "staged" as const, symbol: stage.symbol, stage })),
    ...active.filter((episode) => pbuBreakdownLevel(episode) === undefined)
      .map((episode) => ({ kind: "active" as const, symbol: episode.symbol, episode })),
  ];
  const seen = new Set(occupiedSymbols.map((symbol) => symbol.toUpperCase()));
  return cards.filter(({ symbol }) => {
    const key = symbol.toUpperCase();
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

export function pbuEffectiveChecklist(episode: PbuShadowEpisode, currentPolicyVersion?: string): PbuChecklistItem[] {
  if (Array.isArray(episode.checklist) && episode.checklist.length > 0) {
    return episode.checklist;
  }
  const policyMatch = !currentPolicyVersion || episode.policy_version === currentPolicyVersion;
  const hasTrigger = Boolean(episode.breakdown_trigger);
  const hasObs = Boolean(episode.breakdown_observation);
  return [
    {
      title: "HTF Bearish Structure",
      passed: policyMatch,
      status: policyMatch ? "passed" : "unknown",
      detail: `${episode.track.replaceAll("_", " ")} · Peak DD ${episode.drawdown_from_peak_pct.toFixed(1)}%`,
    },
    {
      title: "Ordered EMA20 Retest",
      passed: true,
      status: "passed",
      detail: `Green bounce touched 1H EMA20 + red rejection · 1H RSI ${episode.rsi_1h?.toFixed(1) ?? "N/A"}`,
    },
    {
      title: "Recent Blow-Off & Conviction",
      passed:
        hasVerifiedPbuPriorPump(episode.pre_peak_pump_pct)
        && !isDeadCatBounceBelowNet72hPump(episode.net_pump_vs_72h_open_pct)
        && !isStaleLowerHighBelow98hPeak(episode.peak_vs_98h_high_ratio),
      status: episode.pre_peak_pump_pct == null ? "unknown"
        : (
            hasVerifiedPbuPriorPump(episode.pre_peak_pump_pct)
            && !isDeadCatBounceBelowNet72hPump(episode.net_pump_vs_72h_open_pct)
            && !isStaleLowerHighBelow98hPeak(episode.peak_vs_98h_high_ratio)
          ) ? "passed" : "failed",
      detail: `${episode.conviction_tier === "tier_a" ? "TIER A" : "TIER B"} · 6h vs BTC ${episode.rel_ret_6h_vs_btc === null ? "N/A" : `${episode.rel_ret_6h_vs_btc > 0 ? "+" : ""}${episode.rel_ret_6h_vs_btc} pp`}`,
    },
    {
      title: "Frozen Trigger & Bracket",
      passed: hasTrigger,
      status: hasTrigger ? "passed" : "unknown",
      detail: hasTrigger
        ? `1H Breakdown Trigger $${episode.breakdown_trigger!.price} · Risk ${episode.risk_pct.toFixed(1)}%`
        : `Legacy pre-trigger episode · Risk ${episode.risk_pct.toFixed(1)}%`,
    },
    {
      title: "Independent Radar Qualification",
      passed: false,
      status: "unknown",
      detail: hasObs
        ? `Breakdown observed at $${episode.breakdown_observation!.close_price} · Radar qualification pending`
        : hasTrigger
          ? `Awaiting a closed 1H breakdown at or below $${episode.breakdown_trigger!.price}`
          : "No frozen 1H trigger on this legacy record",
    },
  ];
}

export function pbuStageChecklist(stage: PbuWatchlistStage): PbuChecklistItem[] {
  if (Array.isArray(stage.checklist) && stage.checklist.length > 0) {
    return stage.checklist.map((item) => item.title === "Radar Unwind Graduation" ? {
      title: "Independent Radar Qualification",
      passed: false,
      status: "unknown",
      detail: "Staging is still in progress. Shorts Radar requires a separate qualification check.",
    } : item);
  }
  const isStaging = stage.stage === "exhaustion_staging";
  const reason = stage.reason.replaceAll("_", " ");
  return [
    {
      title: "HTF Bearish Structure",
      passed: isStaging,
      status: isStaging ? "passed" : "failed",
      detail: isStaging
        ? "Below 1H EMA20/EMA50 & 24h VWAP"
        : `Early Watch · ${reason}`,
    },
    {
      title: "Ordered EMA20 Retest",
      passed: false,
      status: "failed",
      detail: `Pending (${reason})`,
    },
    {
      title: "Recent Blow-Off & Conviction",
      passed: isPbuMainWatchlistStage(stage),
      status: stage.pre_peak_pump_pct == null ? "unknown"
        : isPbuMainWatchlistStage(stage) ? "passed" : "failed",
      detail: "Monitoring volume exhaustion and the recent 72h pump",
    },
    {
      title: "Trigger & Risk Bracket",
      passed: false,
      status: stage.projected_trigger ? "unknown" : "failed",
      detail: stage.projected_trigger
        ? `Projected 1H shelf trigger $${stage.projected_trigger} (freezes on EMA20 rejection)`
        : "Bracket freezes once ordered EMA20 retest & rejection confirm",
    },
    {
      title: "Independent Radar Qualification",
      passed: false,
      status: "unknown",
      detail: "Awaiting an EMA20 rejection and independent short qualification",
    },
  ];
}

const watchlistStatusLabels: Readonly<Record<string, string>> = {
  resolved: "Resolved episode",
  outcome_pending: "Expiry evidence pending",
  window_ended: "Observation window ended",
  prior_policy: "Prior policy",
  evidence_unavailable: "Evidence incomplete",
  observation_stale: "Observation stale",
  no_recorded_trigger: "Legacy record · awaiting new trigger cycle",
  awaiting_breakdown: "Awaiting 1H breakdown trigger",
  handoff_window_ended: "Breakdown observed · recheck window ended",
  eligible_for_shadow_recheck: "1H breakdown confirmed · Radar qualification pending",
  breakdown_observed: "1H breakdown observed",
};

export function pbuWatchlistStatusLabel(status?: string): string {
  return (status && Object.hasOwn(watchlistStatusLabels, status) && watchlistStatusLabels[status])
    || "PBU Watchlist";
}
