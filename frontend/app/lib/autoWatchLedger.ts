/**
 * Pure presentation & filtering helpers for the 48h Radar Auto-Watch Resolved Ledger.
 *
 * Intentionally contains zero relative imports so both Node native TS tests
 * and Next.js compilation execute this module cleanly.
 */

export type ResolvedLedgerFilter =
  | "EXECUTED"
  | "TARGET_REACHED"
  | "STOP_BREACHED"
  | "EXPIRED_48H"
  | "HARD_INVALIDATED"
  | "STAGING_CANCELLED"
  | "ALL";

export type ActiveWatchFilter = "ARMED" | "ALL" | "MONITORING";

export interface ActiveWatchEpisodeLike {
  radar_presence: string;
  eviction_reason?: string | null;
  radar_status_label?: string | null;
  gates_passed?: number | null;
  gates_total?: number | null;
  checklist?: readonly { status?: string | null; passed?: boolean | null }[] | null;
  watchlist_readiness?: {
    watch_stage?: string | null;
    readiness_blocker?: string | null;
    attention?: string | null;
    low_post_trigger_payoff?: boolean | null;
  } | null;
  leadership_flow?: {
    tier?: string | null;
    score?: number | null;
    computed_at?: string | null;
  } | null;
}

export function isTransientUnknownTelemetryEpisode(ep: ActiveWatchEpisodeLike): boolean {
  if (ep.radar_presence === "ON_RADAR") {
    return false;
  }
  if (
    ep.eviction_reason === "transient_unknown_telemetry_grace"
    || ep.radar_status_label === "DATA GRACE WATCH"
    || ep.watchlist_readiness?.readiness_blocker === "telemetry_unavailable_grace"
  ) {
    return true;
  }
  const checklist = ep.checklist;
  return Boolean(
    checklist
      && checklist.length > 0
      && checklist.every((item) => item?.status === "unknown"),
  );
}

export function formatWatchlistGateBadge(ep: ActiveWatchEpisodeLike): string {
  const total = ep.gates_total ?? 5;
  if (isTransientUnknownTelemetryEpisode(ep)) {
    return `?/${total}`;
  }
  return `${ep.gates_passed ?? 0}/${total}`;
}

/**
 * Display-only Watchlist view classifier (Phase 0):
 * Keeps live 5/5 Radar episodes and ALL Armed G2 coils visible by default —
 * explicitly preserving thin-staging-payoff G2 coils that remain Scout-eligible —
 * while routing non-G2 Monitoring-Only cards (and transient unknown-telemetry grace holds)
 * to the secondary Monitoring tab.
 * Never alters backend admission, Scout eligibility, or 5/5 gates.
 */
export function isArmedOrRadarWatchEpisode(ep: ActiveWatchEpisodeLike): boolean {
  if (ep.radar_presence === "ON_RADAR") {
    return true;
  }
  if (isTransientUnknownTelemetryEpisode(ep)) {
    return false;
  }
  const readiness = ep.watchlist_readiness;
  if (!readiness || !readiness.watch_stage) {
    return true;
  }
  return readiness.watch_stage === "ARMED_G2_CONFIRMATION";
}

export function filterActiveWatchEpisodes<T extends ActiveWatchEpisodeLike>(
  list: readonly T[],
  filter: ActiveWatchFilter,
): T[] {
  if (filter === "ALL") {
    return [...list];
  }
  if (filter === "MONITORING") {
    return list.filter((ep) => !isArmedOrRadarWatchEpisode(ep));
  }
  return list.filter((ep) => isArmedOrRadarWatchEpisode(ep));
}

const FOCUS_WATCH_ATTENTIONS = new Set(["NEAR_VIABLE_TRIGGER", "AWAITING_PULLBACK"]);

export const LEADERSHIP_FLOW_MAX_AGE_HOURS = 6.0;
const ISO_TZ_RE = /(?:Z|[+-]\d{2}:\d{2})$/i;

/**
 * Exact client-side mirror of `algotrader.domain.leadership_flow.is_leadership_flow_fresh`.
 * Returns true ONLY when `computed_at` is an explicit timezone-aware ISO timestamp within
 * `[-60s, maxAgeHours * 3600s]` of `nowMs`. Never treats stale/unverified scores as fresh.
 */
export function isLeadershipFlowFresh(
  lf: { computed_at?: string | null } | null | undefined,
  nowMs: number = Date.now(),
  maxAgeHours: number = LEADERSHIP_FLOW_MAX_AGE_HOURS,
): boolean {
  if (!lf || typeof lf.computed_at !== "string") {
    return false;
  }
  const raw = lf.computed_at.trim();
  if (!raw || !ISO_TZ_RE.test(raw)) {
    return false;
  }
  const computedMs = Date.parse(raw);
  if (!Number.isFinite(computedMs) || !Number.isFinite(nowMs)) {
    return false;
  }
  const ageSec = (nowMs - computedMs) / 1000;
  return ageSec >= -60 && ageSec <= maxAgeHours * 3600;
}

export function isLaggardWatchEpisode(
  ep: ActiveWatchEpisodeLike,
  nowMs: number = Date.now(),
  maxAgeHours: number = LEADERSHIP_FLOW_MAX_AGE_HOURS,
): boolean {
  const lf = ep.leadership_flow;
  if (!lf || !isLeadershipFlowFresh(lf, nowMs, maxAgeHours)) {
    return false;
  }
  if (typeof lf.tier === "string" && lf.tier.toUpperCase().trim() === "LAGGARD") {
    return true;
  }
  return typeof lf.score === "number" && Number.isFinite(lf.score) && lf.score < 45;
}

/**
 * Pure UI focus classifier for Armed Watchlist cards (zero backend/Scout mutation):
 * Surfaces actionable near-trigger / pullback-watch non-LAGGARD coils in the primary
 * Focus list while routing far `BUILDING_BASE` coils and fresh (`<= 6h`) `LAGGARD (<45)`
 * coils into the secondary `Base Watch & Laggards` drawer. Stale (>6h) flow labels never
 * demote an otherwise near-trigger coil out of Focus.
 */
export function isFocusWatchlistEpisode(
  ep: ActiveWatchEpisodeLike,
  nowMs: number = Date.now(),
  maxAgeHours: number = LEADERSHIP_FLOW_MAX_AGE_HOURS,
): boolean {
  if (!isArmedOrRadarWatchEpisode(ep)) {
    return false;
  }
  if (ep.radar_presence === "ON_RADAR") {
    return true;
  }
  if (isLaggardWatchEpisode(ep, nowMs, maxAgeHours)) {
    return false;
  }
  const att = ep.watchlist_readiness?.attention;
  if (!att) {
    return true;
  }
  return FOCUS_WATCH_ATTENTIONS.has(att);
}

export function partitionWatchlistFocus<T extends ActiveWatchEpisodeLike>(
  armedList: readonly T[],
  nowMs: number = Date.now(),
  maxAgeHours: number = LEADERSHIP_FLOW_MAX_AGE_HOURS,
): { focus: T[]; secondary: T[] } {
  const focus: T[] = [];
  const secondary: T[] = [];
  for (const ep of armedList) {
    if (isFocusWatchlistEpisode(ep, nowMs, maxAgeHours)) {
      focus.push(ep);
    } else {
      secondary.push(ep);
    }
  }
  return { focus, secondary };
}

export interface ResolvedEpisodeLike {
  status: string;
  radar_presence: string;
  execution_mode?: string;
  retest_touched?: boolean;
  breakout_touched?: boolean;
  graduation_count?: number;
  origin_lane?: string | null;
  is_untriggered_watchlist_cancellation?: boolean;
  radar_lineage?: string | null;
  resolution_reason?: string | null;
  measurement_status?: string | null;
  invalidation_category?: string | null;
}

export interface OutcomeDisplay {
  label: string;
  sublabel: string | null;
  tone: "green" | "red" | "yellow" | "muted";
  muteReturn: boolean;
}

export interface RadarLineageDisplay {
  label: string;
  tone: "green" | "cyan" | "amber" | "muted";
}

const BREAKOUT_ONLY_MODES = new Set([
  "CEILING_BREAKOUT",
  "BREAKOUT_TRIGGER",
  "BREAKDOWN_TRIGGER",
  "BREAKOUT_EXPANSION",
  "BREAKDOWN_EXPANSION",
]);

export function isBreakoutOnlyMode(executionMode: string | undefined): boolean {
  if (!executionMode) return false;
  return BREAKOUT_ONLY_MODES.has(executionMode.toUpperCase().trim());
}

export function isUntriggeredWatchlistCancellation(ep: ResolvedEpisodeLike): boolean {
  if (typeof ep.is_untriggered_watchlist_cancellation === "boolean") {
    return ep.is_untriggered_watchlist_cancellation;
  }
  const triggered =
    Boolean(ep.breakout_touched) ||
    (!isBreakoutOnlyMode(ep.execution_mode) && Boolean(ep.retest_touched));
  return (
    ep.origin_lane === "WATCHLIST_COIL" &&
    (ep.graduation_count ?? 0) === 0 &&
    !triggered &&
    ep.status !== "TARGET_REACHED"
  );
}

export function resolveRadarLineage(ep: ResolvedEpisodeLike): RadarLineageDisplay {
  if (ep.radar_presence === "ON_RADAR") {
    return { label: "On 5/5", tone: "green" };
  }
  if (ep.radar_lineage === "DIRECT_FROM_WATCHLIST") {
    return { label: "Promoted (Direct)", tone: "amber" };
  }
  if (ep.radar_lineage === "GRADUATED_G2" || (ep.graduation_count ?? 0) >= 1) {
    return { label: "Graduated (G2)", tone: "cyan" };
  }
  if (
    ep.radar_lineage === "WATCHLIST_STAGED" ||
    (ep.origin_lane === "WATCHLIST_COIL" && (ep.graduation_count ?? 0) === 0)
  ) {
    return { label: "Watchlist Coil", tone: "amber" };
  }
  return { label: "Evicted", tone: "muted" };
}

export function resolveOutcomeDisplay(ep: ResolvedEpisodeLike): OutcomeDisplay {
  if (isUntriggeredWatchlistCancellation(ep)) {
    return {
      label: "STAGING CANCELLED",
      sublabel: "untriggered coil",
      tone: "muted",
      muteReturn: true,
    };
  }
  if (ep.status === "EXPIRED_48H" && ep.resolution_reason === "max_retention_age_exceeded") {
    return {
      label: "TIME EXIT",
      sublabel: ep.measurement_status === "retention_exit_measured" ? null : "exit price unverified",
      tone: "yellow",
      muteReturn: ep.measurement_status !== "retention_exit_measured",
    };
  }
  if (ep.status === "TARGET_REACHED") {
    return { label: "TARGET REACHED", sublabel: null, tone: "green", muteReturn: false };
  }
  if (ep.status === "STOP_BREACHED") {
    return { label: "STOP BREACHED", sublabel: null, tone: "red", muteReturn: false };
  }
  if (ep.status === "EXPIRED_48H") {
    return { label: "EXPIRED 48H", sublabel: null, tone: "yellow", muteReturn: false };
  }
  if (ep.status === "HARD_INVALIDATED") {
    return {
      label: "HARD INVALIDATED",
      sublabel: ep.invalidation_category ? ep.invalidation_category.replaceAll("_", " ") : null,
      tone: "red",
      muteReturn: false,
    };
  }
  return {
    label: ep.status.replace(/_/g, " "),
    sublabel: null,
    tone: "muted",
    muteReturn: false,
  };
}

export function filterResolvedEpisodes<T extends ResolvedEpisodeLike>(
  list: readonly T[],
  filter: ResolvedLedgerFilter,
): T[] {
  if (filter === "ALL") {
    return [...list];
  }
  if (filter === "STAGING_CANCELLED") {
    return list.filter((ep) => isUntriggeredWatchlistCancellation(ep));
  }
  if (filter === "EXECUTED") {
    return list.filter((ep) => !isUntriggeredWatchlistCancellation(ep));
  }
  return list.filter(
    (ep) => !isUntriggeredWatchlistCancellation(ep) && ep.status === filter,
  );
}

