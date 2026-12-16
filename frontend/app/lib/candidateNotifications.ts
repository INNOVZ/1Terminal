/**
 * Pure notification state schema, snapshot authority guards, diff reducers,
 * URL helpers, and fallback lease helpers for candidate alerts.
 *
 * Intentionally contains zero relative imports so both Node 24 native TS tests
 * and Next.js compilation execute this module cleanly.
 */

export const NOTIF_PREFS_STORAGE_KEY = "atlas_notif_prefs_v1";
export const NOTIF_STATE_STORAGE_KEY = "atlas_notif_state_v1";
export const SNAPSHOT_EVENT_NAME = "atlas:candidates-snapshot";
export const NOTIF_STATE_LOCK_NAME = "atlas-candidate-notifications-state";
export const NOTIF_POLL_LOCK_NAME = "atlas-candidate-notifications-poll";
export const NOTIF_BROADCAST_CHANNEL = "atlas-candidate-notifications";
export const FALLBACK_TICK_INTERVAL_MS = 15_000;
export const LEASE_TTL_MS = 25_000;
export const FETCH_ABORT_MS = 20_000;
export const FRESH_WINDOW_MS = 65_000;
export const BURST_INDIVIDUAL_LIMIT = 3;

export type NotificationEndpoint = "radar" | "watchlist" | "pbu";
export type NotificationFeed = "radar" | "watchlist" | "pbu_active" | "pbu_staged";
export type NotificationEventType = "added" | "removed";
export type WatchlistTab = "auto" | "st2" | "shadow" | "personal";
export type RadarAuthorityStatus = "unknown" | "current" | "withheld" | "progress";
export type PbuStageKind = "early_watch" | "exhaustion_staging";

export interface NotificationPrefs {
  enabled: boolean;
  lists: {
    radar: boolean;
    watchlist: boolean;
    pbu: boolean;
  };
  events: {
    added: boolean;
    removed: boolean;
  };
}

export const DEFAULT_NOTIFICATION_PREFS: NotificationPrefs = {
  enabled: false,
  lists: {
    radar: true,
    watchlist: true,
    pbu: true,
  },
  events: {
    added: true,
    removed: true,
  },
};

export interface WatchlistBaselineEntry {
  symbol: string;
  direction: string;
  episodeId: string | null;
}

export interface PbuActiveBaselineEntry {
  episodeId: string;
  symbol: string;
}

export interface PbuStagedBaselineEntry {
  symbol: string;
  stage: PbuStageKind;
}

export interface PollLeaseRecord {
  ownerToken: string;
  expiresAtMs: number;
}

export interface RadarAuthorityState {
  status: RadarAuthorityStatus;
  recoveredClientAtMs: number | null;
  lastCurrentServerTsMs: number | null;
}

export interface NotificationState {
  version: 1;
  masterGeneration: number;
  listGeneration: {
    radar: number;
    watchlist: number;
    pbu: number;
  };
  enabledAtMs: {
    radar: number;
    watchlist: number;
    pbu: number;
  };
  radarAuthority: RadarAuthorityState;
  watchlistHoldPending: boolean;
  watchlistHoldClearedClientAtMs: number | null;
  radar: {
    baseline: string[] | null;
    lastServerTsMs: number | null;
    lastRequestStartedAtMs: number | null;
  };
  watchlist: {
    baseline: Record<string, WatchlistBaselineEntry> | null;
    lastServerTsMs: number | null;
    lastRequestStartedAtMs: number | null;
  };
  pbu: {
    cycleEvaluatedAtMs: number | null;
    episodeWatermarkMs: number | null;
    lastRequestStartedAtMs: number | null;
    activeBaseline: Record<string, PbuActiveBaselineEntry> | null;
    stagedBaseline: Record<string, PbuStagedBaselineEntry> | null;
  };
  leases: Record<NotificationEndpoint, PollLeaseRecord | null>;
  lastSampledAtMs: Record<NotificationEndpoint, number | null>;
}

export interface NotificationAlert {
  id: string;
  feed: NotificationFeed;
  eventType: NotificationEventType;
  title: string;
  body: string;
  href: string;
  symbols: string[];
}

export interface SnapshotIngestMeta {
  requestStartedAtMs: number;
  nowMs: number;
  capturedMasterGeneration?: number;
  capturedListGeneration?: number;
}

export interface IngestResult {
  nextState: NotificationState;
  alerts: NotificationAlert[];
  accepted: boolean;
  rejectedReason: string | null;
}

export interface RadarPublicationEnvelope {
  is_scanning?: boolean;
  scan_source?: string;
  data_status?: string;
  stale?: boolean;
  macro_narrative?: string;
  last_scan_error?: string;
  opportunities?: readonly unknown[];
}

export interface RadarNotificationDeps {
  resolvePublication: (envelope: RadarPublicationEnvelope) => {
    action: "replace" | "withhold" | "progress";
    status: string;
    detail: string | null;
  };
}

export interface PbuNotificationDeps {
  buildPbuEpisodeHref: (episodeId: string) => string;
}

const FORBIDDEN_RECORD_KEYS = new Set(["__proto__", "constructor", "prototype"]);
const SYMBOL_RE = /^[A-Z0-9_-]{2,32}$/;
const PBU_STAGE_SYMBOL_RE = /^[A-Z0-9]{2,24}$/;
const EPISODE_ID_RE = /^[A-Za-z0-9._-]{1,128}$/;
const ENDPOINTS: readonly NotificationEndpoint[] = ["radar", "watchlist", "pbu"];

function isPlainObject(value: unknown): value is Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    return false;
  }
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
}

function setSafeProp<T>(target: Record<string, T>, key: string, value: T): void {
  if (FORBIDDEN_RECORD_KEYS.has(key)) return;
  Object.defineProperty(target, key, {
    value,
    enumerable: true,
    writable: true,
    configurable: true,
  });
}

function parseJsonObjectInput(raw: unknown): Record<string, unknown> | null {
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    if (!trimmed) return null;
    try {
      const parsed: unknown = JSON.parse(trimmed);
      return isPlainObject(parsed) ? parsed : null;
    } catch {
      return null;
    }
  }
  return isPlainObject(raw) ? raw : null;
}

function nullableFiniteNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function nonNegInt(value: unknown, fallback = 0): number {
  return typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : fallback;
}

function nonNegFinite(value: unknown, fallback = 0): number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : fallback;
}

function parseUtcTimestampMs(value: unknown): number | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed || !/(?:Z|[+-]\d{2}:?\d{2})$/.test(trimmed)) return null;
  const parsed = Date.parse(trimmed);
  return Number.isFinite(parsed) ? parsed : null;
}

function normalizeSymbol(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const upper = value.trim().toUpperCase();
  return SYMBOL_RE.test(upper) ? upper : null;
}

function normalizeDirection(value: unknown): string {
  if (typeof value !== "string") return "unknown";
  const lower = value.trim().toLowerCase();
  return /^[a-z_]{1,16}$/.test(lower) ? lower : "unknown";
}

function normalizeEpisodeId(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return EPISODE_ID_RE.test(trimmed) ? trimmed : null;
}

export function isSafeInternalHref(href: unknown): href is string {
  if (typeof href !== "string") return false;
  const trimmed = href.trim();
  if (!trimmed) return false;
  if (!trimmed.startsWith("/") || trimmed.startsWith("//") || trimmed.startsWith("/\\")) {
    return false;
  }
  if (/[\x00-\x1f\x7f]/.test(trimmed)) {
    return false;
  }
  return true;
}

function sanitizeInternalHref(href: unknown, fallback: string): string {
  if (!isSafeInternalHref(href)) {
    return fallback;
  }
  return href.trim();
}

function cloneDefaultPrefs(): NotificationPrefs {
  return {
    enabled: DEFAULT_NOTIFICATION_PREFS.enabled,
    lists: { ...DEFAULT_NOTIFICATION_PREFS.lists },
    events: { ...DEFAULT_NOTIFICATION_PREFS.events },
  };
}

/** Return a clean, unseeded shared notification state. */
export function createEmptyNotificationState(): NotificationState {
  return {
    version: 1,
    masterGeneration: 0,
    listGeneration: {
      radar: 0,
      watchlist: 0,
      pbu: 0,
    },
    enabledAtMs: {
      radar: 0,
      watchlist: 0,
      pbu: 0,
    },
    radarAuthority: {
      status: "unknown",
      recoveredClientAtMs: null,
      lastCurrentServerTsMs: null,
    },
    watchlistHoldPending: false,
    watchlistHoldClearedClientAtMs: null,
    radar: {
      baseline: null,
      lastServerTsMs: null,
      lastRequestStartedAtMs: null,
    },
    watchlist: {
      baseline: null,
      lastServerTsMs: null,
      lastRequestStartedAtMs: null,
    },
    pbu: {
      cycleEvaluatedAtMs: null,
      episodeWatermarkMs: null,
      lastRequestStartedAtMs: null,
      activeBaseline: null,
      stagedBaseline: null,
    },
    leases: {
      radar: null,
      watchlist: null,
      pbu: null,
    },
    lastSampledAtMs: {
      radar: null,
      watchlist: null,
      pbu: null,
    },
  };
}

/** Safely parse user notification preferences from localStorage JSON or object input. */
export function parseNotificationPrefs(raw: unknown): NotificationPrefs {
  const defaults = cloneDefaultPrefs();
  const obj = parseJsonObjectInput(raw);
  if (!obj) return defaults;

  const listsObj = isPlainObject(obj.lists) ? obj.lists : null;
  const eventsObj = isPlainObject(obj.events) ? obj.events : null;

  return {
    enabled: typeof obj.enabled === "boolean" ? obj.enabled : defaults.enabled,
    lists: {
      radar: listsObj && typeof listsObj.radar === "boolean" ? listsObj.radar : defaults.lists.radar,
      watchlist:
        listsObj && typeof listsObj.watchlist === "boolean"
          ? listsObj.watchlist
          : defaults.lists.watchlist,
      pbu: listsObj && typeof listsObj.pbu === "boolean" ? listsObj.pbu : defaults.lists.pbu,
    },
    events: {
      added:
        eventsObj && typeof eventsObj.added === "boolean"
          ? eventsObj.added
          : defaults.events.added,
      removed:
        eventsObj && typeof eventsObj.removed === "boolean"
          ? eventsObj.removed
          : defaults.events.removed,
    },
  };
}

/** Safely parse persisted notification state from localStorage without prototype pollution. */
export function parseNotificationState(raw: unknown): NotificationState {
  const empty = createEmptyNotificationState();
  const obj = parseJsonObjectInput(raw);
  if (!obj) return empty;
  if (obj.version !== undefined && obj.version !== 1) return empty;

  const listGenObj = isPlainObject(obj.listGeneration) ? obj.listGeneration : null;
  const enabledAtObj = isPlainObject(obj.enabledAtMs) ? obj.enabledAtMs : null;
  const authorityObj = isPlainObject(obj.radarAuthority) ? obj.radarAuthority : null;
  const radarObj = isPlainObject(obj.radar) ? obj.radar : null;
  const wlObj = isPlainObject(obj.watchlist) ? obj.watchlist : null;
  const pbuObj = isPlainObject(obj.pbu) ? obj.pbu : null;
  const leasesObj = isPlainObject(obj.leases) ? obj.leases : null;
  const sampledObj = isPlainObject(obj.lastSampledAtMs) ? obj.lastSampledAtMs : null;

  const authStatus: RadarAuthorityStatus =
    authorityObj &&
    (authorityObj.status === "unknown" ||
      authorityObj.status === "current" ||
      authorityObj.status === "withheld" ||
      authorityObj.status === "progress")
      ? authorityObj.status
      : "unknown";

  let radarBaseline: string[] | null = null;
  if (radarObj && Array.isArray(radarObj.baseline)) {
    const seen = new Set<string>();
    const valid: string[] = [];
    for (const item of radarObj.baseline) {
      const sym = normalizeSymbol(item);
      if (sym && !seen.has(sym)) {
        seen.add(sym);
        valid.push(sym);
      }
    }
    radarBaseline = valid;
  }

  let wlBaseline: Record<string, WatchlistBaselineEntry> | null = null;
  if (wlObj && isPlainObject(wlObj.baseline)) {
    const nextMap: Record<string, WatchlistBaselineEntry> = {};
    for (const key of Object.keys(wlObj.baseline)) {
      if (FORBIDDEN_RECORD_KEYS.has(key)) continue;
      const entry = wlObj.baseline[key];
      if (!isPlainObject(entry)) continue;
      const sym = normalizeSymbol(entry.symbol);
      if (!sym) continue;
      const direction = normalizeDirection(entry.direction);
      const episodeId = normalizeEpisodeId(entry.episodeId);
      setSafeProp(nextMap, `${sym}:${direction}`, { symbol: sym, direction, episodeId });
    }
    wlBaseline = nextMap;
  }

  let pbuActiveBaseline: Record<string, PbuActiveBaselineEntry> | null = null;
  if (pbuObj && isPlainObject(pbuObj.activeBaseline)) {
    const nextActive: Record<string, PbuActiveBaselineEntry> = {};
    for (const key of Object.keys(pbuObj.activeBaseline)) {
      if (FORBIDDEN_RECORD_KEYS.has(key)) continue;
      const entry = pbuObj.activeBaseline[key];
      if (!isPlainObject(entry)) continue;
      const episodeId = normalizeEpisodeId(entry.episodeId);
      const symbol = normalizeSymbol(entry.symbol);
      if (!episodeId || !symbol) continue;
      setSafeProp(nextActive, episodeId, { episodeId, symbol });
    }
    pbuActiveBaseline = nextActive;
  }

  let pbuStagedBaseline: Record<string, PbuStagedBaselineEntry> | null = null;
  if (pbuObj && isPlainObject(pbuObj.stagedBaseline)) {
    const nextStaged: Record<string, PbuStagedBaselineEntry> = {};
    for (const key of Object.keys(pbuObj.stagedBaseline)) {
      if (FORBIDDEN_RECORD_KEYS.has(key)) continue;
      const entry = pbuObj.stagedBaseline[key];
      if (!isPlainObject(entry)) continue;
      const symbol = typeof entry.symbol === "string" ? entry.symbol.trim().toUpperCase() : "";
      const stage = entry.stage;
      if (
        !PBU_STAGE_SYMBOL_RE.test(symbol) ||
        (stage !== "early_watch" && stage !== "exhaustion_staging")
      ) {
        continue;
      }
      setSafeProp(nextStaged, `stage:${symbol}`, { symbol, stage });
    }
    pbuStagedBaseline = nextStaged;
  }

  const leases: Record<NotificationEndpoint, PollLeaseRecord | null> = {
    radar: null,
    watchlist: null,
    pbu: null,
  };
  const lastSampledAtMs: Record<NotificationEndpoint, number | null> = {
    radar: null,
    watchlist: null,
    pbu: null,
  };
  for (const endpoint of ENDPOINTS) {
    const rawLease = leasesObj ? leasesObj[endpoint] : null;
    if (
      isPlainObject(rawLease) &&
      typeof rawLease.ownerToken === "string" &&
      rawLease.ownerToken.trim().length > 0 &&
      typeof rawLease.expiresAtMs === "number" &&
      Number.isFinite(rawLease.expiresAtMs)
    ) {
      leases[endpoint] = {
        ownerToken: rawLease.ownerToken,
        expiresAtMs: rawLease.expiresAtMs,
      };
    }
    lastSampledAtMs[endpoint] = sampledObj ? nullableFiniteNumber(sampledObj[endpoint]) : null;
  }

  return {
    version: 1,
    masterGeneration: nonNegInt(obj.masterGeneration, 0),
    listGeneration: {
      radar: listGenObj ? nonNegInt(listGenObj.radar, 0) : 0,
      watchlist: listGenObj ? nonNegInt(listGenObj.watchlist, 0) : 0,
      pbu: listGenObj ? nonNegInt(listGenObj.pbu, 0) : 0,
    },
    enabledAtMs: {
      radar: enabledAtObj ? nonNegFinite(enabledAtObj.radar, 0) : 0,
      watchlist: enabledAtObj ? nonNegFinite(enabledAtObj.watchlist, 0) : 0,
      pbu: enabledAtObj ? nonNegFinite(enabledAtObj.pbu, 0) : 0,
    },
    radarAuthority: {
      status: authStatus,
      recoveredClientAtMs: authorityObj
        ? nullableFiniteNumber(authorityObj.recoveredClientAtMs)
        : null,
      lastCurrentServerTsMs: authorityObj
        ? nullableFiniteNumber(authorityObj.lastCurrentServerTsMs)
        : null,
    },
    watchlistHoldPending:
      typeof obj.watchlistHoldPending === "boolean" ? obj.watchlistHoldPending : false,
    watchlistHoldClearedClientAtMs: nullableFiniteNumber(obj.watchlistHoldClearedClientAtMs),
    radar: {
      baseline: radarBaseline,
      lastServerTsMs: radarObj ? nullableFiniteNumber(radarObj.lastServerTsMs) : null,
      lastRequestStartedAtMs: radarObj
        ? nullableFiniteNumber(radarObj.lastRequestStartedAtMs)
        : null,
    },
    watchlist: {
      baseline: wlBaseline,
      lastServerTsMs: wlObj ? nullableFiniteNumber(wlObj.lastServerTsMs) : null,
      lastRequestStartedAtMs: wlObj ? nullableFiniteNumber(wlObj.lastRequestStartedAtMs) : null,
    },
    pbu: {
      cycleEvaluatedAtMs: pbuObj ? nullableFiniteNumber(pbuObj.cycleEvaluatedAtMs) : null,
      episodeWatermarkMs: pbuObj ? nullableFiniteNumber(pbuObj.episodeWatermarkMs) : null,
      lastRequestStartedAtMs: pbuObj ? nullableFiniteNumber(pbuObj.lastRequestStartedAtMs) : null,
      activeBaseline: pbuActiveBaseline,
      stagedBaseline: pbuStagedBaseline,
    },
    leases,
    lastSampledAtMs,
  };
}

/** Parse URL `?tab=` parameter into a canonical WatchlistTab. */
export function parseWatchlistTab(raw: string | null | undefined): WatchlistTab {
  if (raw === "st2") return "st2";
  if (raw === "shadow") return "shadow";
  if (raw === "personal") return "personal";
  return "auto";
}

/** Build the authoritative `/watchlist` route URL for a given WatchlistTab. */
export function watchlistTabHref(tab: WatchlistTab): string {
  if (tab === "st2") return "/watchlist?tab=st2";
  if (tab === "shadow") return "/watchlist?tab=shadow";
  if (tab === "personal") return "/watchlist?tab=personal";
  return "/watchlist";
}

export function preserveWatchlistSelectionOnRadarClear<
  T extends { radar_status?: string | null },
>(prev: T | null): T | null {
  return prev?.radar_status === "WATCHLIST_48H" ? prev : null;
}

/** Return the endpoints that must be sampled for the given user preferences. */
export function requiredEndpointsForPrefs(prefs: NotificationPrefs): NotificationEndpoint[] {
  if (!prefs.enabled) return [];
  const required: NotificationEndpoint[] = [];
  if (prefs.lists.radar || prefs.lists.watchlist) {
    required.push("radar");
  }
  if (prefs.lists.watchlist) {
    required.push("watchlist");
  }
  if (prefs.lists.pbu) {
    required.push("pbu");
  }
  return required;
}

/** Transition state when toggling master browser notifications off or on. */
export function applyMasterToggle(
  state: NotificationState,
  prefs: NotificationPrefs,
  enabled: boolean,
  nowMs: number,
): NotificationState {
  const ts = nonNegFinite(nowMs, 0);
  if (!enabled) {
    return {
      ...state,
      masterGeneration: state.masterGeneration + 1,
      enabledAtMs: { radar: 0, watchlist: 0, pbu: 0 },
      radarAuthority: {
        status: "unknown",
        recoveredClientAtMs: null,
        lastCurrentServerTsMs: null,
      },
      watchlistHoldPending: false,
      watchlistHoldClearedClientAtMs: null,
      radar: {
        ...state.radar,
        baseline: null,
      },
      watchlist: {
        ...state.watchlist,
        baseline: null,
      },
      pbu: {
        ...state.pbu,
        activeBaseline: null,
        stagedBaseline: null,
      },
      lastSampledAtMs: { radar: null, watchlist: null, pbu: null },
    };
  }

  return {
    ...state,
    masterGeneration: state.masterGeneration + 1,
    enabledAtMs: {
      radar: prefs.lists.radar || prefs.lists.watchlist ? ts : 0,
      watchlist: prefs.lists.watchlist ? ts : 0,
      pbu: prefs.lists.pbu ? ts : 0,
    },
    radar: {
      ...state.radar,
      baseline: null,
    },
    watchlist: {
      ...state.watchlist,
      baseline: null,
    },
    pbu: {
      ...state.pbu,
      activeBaseline: null,
      stagedBaseline: null,
    },
    lastSampledAtMs: { radar: null, watchlist: null, pbu: null },
  };
}

/** Transition state when toggling a single list on or off without disturbing other lists. */
export function applyListToggle(
  state: NotificationState,
  prefs: NotificationPrefs,
  list: NotificationEndpoint,
  enabled: boolean,
  nowMs: number,
): NotificationState {
  const ts = nonNegFinite(nowMs, 0);
  const nextListGeneration = {
    ...state.listGeneration,
    [list]: state.listGeneration[list] + 1,
  };
  const nextEnabledAtMs = {
    ...state.enabledAtMs,
    [list]: ts,
  };
  const nextLastSampled = {
    ...state.lastSampledAtMs,
    [list]: null,
  };

  if (list === "watchlist" && enabled && !prefs.lists.radar) {
    nextEnabledAtMs.radar = ts;
    nextLastSampled.radar = null;
  }

  if (list === "radar") {
    return {
      ...state,
      listGeneration: nextListGeneration,
      enabledAtMs: nextEnabledAtMs,
      lastSampledAtMs: nextLastSampled,
      radar: {
        ...state.radar,
        baseline: null,
      },
    };
  }

  if (list === "watchlist") {
    return {
      ...state,
      listGeneration: nextListGeneration,
      enabledAtMs: nextEnabledAtMs,
      lastSampledAtMs: nextLastSampled,
      watchlist: {
        ...state.watchlist,
        baseline: null,
      },
    };
  }

  return {
    ...state,
    listGeneration: nextListGeneration,
    enabledAtMs: nextEnabledAtMs,
    lastSampledAtMs: nextLastSampled,
    pbu: {
      ...state.pbu,
      activeBaseline: null,
      stagedBaseline: null,
    },
  };
}

function rejectResult(state: NotificationState, reason: string): IngestResult {
  return {
    nextState: state,
    alerts: [],
    accepted: false,
    rejectedReason: reason,
  };
}

function checkCommonGate(
  state: NotificationState,
  prefs: NotificationPrefs,
  endpoint: NotificationEndpoint,
  meta: SnapshotIngestMeta,
): string | null {
  if (!Number.isFinite(meta.requestStartedAtMs) || !Number.isFinite(meta.nowMs)) {
    return "invalid_meta";
  }
  if (!prefs.enabled) {
    return "alerts_disabled";
  }
  const endpointActive =
    endpoint === "radar"
      ? prefs.lists.radar || prefs.lists.watchlist
      : prefs.lists[endpoint];
  if (!endpointActive) {
    return "list_disabled";
  }
  if (
    meta.capturedMasterGeneration !== undefined &&
    meta.capturedMasterGeneration !== state.masterGeneration
  ) {
    return "stale_master_generation";
  }
  if (
    meta.capturedListGeneration !== undefined &&
    meta.capturedListGeneration !== state.listGeneration[endpoint]
  ) {
    return "stale_list_generation";
  }
  if (meta.requestStartedAtMs < state.enabledAtMs[endpoint]) {
    return "pre_enable_snapshot";
  }
  return null;
}

function isOutOfOrderServerRequest(
  lastServerTsMs: number | null,
  lastRequestStartedAtMs: number | null,
  serverTsMs: number,
  requestStartedAtMs: number,
): boolean {
  if (lastServerTsMs === null) return false;
  if (serverTsMs < lastServerTsMs) return true;
  if (
    serverTsMs === lastServerTsMs &&
    lastRequestStartedAtMs !== null &&
    requestStartedAtMs < lastRequestStartedAtMs
  ) {
    return true;
  }
  return false;
}

interface AlertItemDescriptor {
  symbol: string;
  title: string;
  body: string;
  href: string;
}

function coalesceFeedAlerts(
  feed: NotificationFeed,
  eventType: NotificationEventType,
  items: readonly AlertItemDescriptor[],
  summaryTitle: (count: number) => string,
  summaryBody: (items: readonly AlertItemDescriptor[]) => string,
  summaryHref: string,
  nowMs: number,
): NotificationAlert[] {
  if (items.length === 0) return [];
  if (items.length <= BURST_INDIVIDUAL_LIMIT) {
    return items.map((item, idx) => ({
      id: `${feed}:${eventType}:${item.symbol}:${nowMs}:${idx}`,
      feed,
      eventType,
      title: item.title,
      body: item.body,
      href: sanitizeInternalHref(item.href, "/"),
      symbols: [item.symbol],
    }));
  }
  const symbols = items.map((item) => item.symbol);
  return [
    {
      id: `${feed}:${eventType}:summary:${symbols.length}:${nowMs}`,
      feed,
      eventType,
      title: summaryTitle(items.length),
      body: summaryBody(items),
      href: sanitizeInternalHref(summaryHref, "/"),
      symbols,
    },
  ];
}

function formatSymbolPreview(items: readonly AlertItemDescriptor[]): string {
  const head = items
    .slice(0, BURST_INDIVIDUAL_LIMIT)
    .map((item) => item.symbol)
    .join(", ");
  const extra = items.length - BURST_INDIVIDUAL_LIMIT;
  return extra > 0 ? `${head} +${extra} more` : head;
}

function toRadarEnvelope(payload: Record<string, unknown>): RadarPublicationEnvelope {
  return {
    is_scanning: typeof payload.is_scanning === "boolean" ? payload.is_scanning : undefined,
    scan_source: typeof payload.scan_source === "string" ? payload.scan_source : undefined,
    data_status: typeof payload.data_status === "string" ? payload.data_status : undefined,
    stale: typeof payload.stale === "boolean" ? payload.stale : undefined,
    macro_narrative:
      typeof payload.macro_narrative === "string" ? payload.macro_narrative : undefined,
    last_scan_error:
      typeof payload.last_scan_error === "string" ? payload.last_scan_error : undefined,
    opportunities: Array.isArray(payload.opportunities) ? payload.opportunities : undefined,
  };
}

/** Ingest a `/api/screener/live` snapshot with strict ordering before authority transitions. */
export function ingestRadarSnapshot(
  state: NotificationState,
  prefs: NotificationPrefs,
  payload: unknown,
  meta: SnapshotIngestMeta,
  deps: RadarNotificationDeps,
): IngestResult {
  const gateFailure = checkCommonGate(state, prefs, "radar", meta);
  if (gateFailure) return rejectResult(state, gateFailure);
  if (!isPlainObject(payload)) return rejectResult(state, "invalid_payload");

  const publication = deps.resolvePublication(toRadarEnvelope(payload));
  const serverTsMs = parseUtcTimestampMs(payload.timestamp);

  if (publication.action === "replace") {
    if (!Array.isArray(payload.opportunities) || serverTsMs === null) {
      return rejectResult(state, "invalid_radar_payload");
    }
    if (
      isOutOfOrderServerRequest(
        state.radar.lastServerTsMs,
        state.radar.lastRequestStartedAtMs,
        serverTsMs,
        meta.requestStartedAtMs,
      )
    ) {
      return rejectResult(state, "out_of_order_radar_response");
    }

    // Client-side base-asset deduplication matching frontend/app/page.tsx.
    const seenBases = new Set<string>();
    const canonicalSymbols: string[] = [];
    for (const rawItem of payload.opportunities) {
      if (!isPlainObject(rawItem)) continue;
      const sym = normalizeSymbol(rawItem.symbol);
      if (!sym) continue;
      const rawBase =
        typeof rawItem.base_asset === "string" && rawItem.base_asset.trim()
          ? rawItem.base_asset.trim()
          : sym.replace(/USDT$/, "").replace(/USDC$/, "");
      const baseKey = rawBase.toUpperCase();
      if (baseKey && !seenBases.has(baseKey)) {
        seenBases.add(baseKey);
        canonicalSymbols.push(sym);
      }
    }

    const wasNotCurrent =
      state.radarAuthority.status !== "current" || state.watchlistHoldClearedClientAtMs === null;
    const recoveredClientAtMs = wasNotCurrent
      ? meta.nowMs
      : (state.radarAuthority.recoveredClientAtMs ?? meta.nowMs);
    const nextHoldClearedAtMs = wasNotCurrent
      ? meta.nowMs
      : (state.watchlistHoldClearedClientAtMs ?? recoveredClientAtMs);

    let nextBaseline = state.radar.baseline;
    const alerts: NotificationAlert[] = [];

    if (prefs.lists.radar) {
      if (state.radar.baseline === null) {
        nextBaseline = canonicalSymbols;
      } else {
        const prevSet = new Set(state.radar.baseline);
        const nextSet = new Set(canonicalSymbols);
        const added = canonicalSymbols.filter((sym) => !prevSet.has(sym));
        const removed = state.radar.baseline.filter((sym) => !nextSet.has(sym));
        nextBaseline = canonicalSymbols;

        if (prefs.events.added && added.length > 0) {
          alerts.push(
            ...coalesceFeedAlerts(
              "radar",
              "added",
              added.map((sym) => ({
                symbol: sym,
                title: `5/5 Radar: ${sym} added`,
                body: `${sym} qualified on 5/5 Live Radar.`,
                href: `/?symbol=${encodeURIComponent(sym)}`,
              })),
              (count) => `5/5 Radar: ${count} candidates added`,
              (items) => `${formatSymbolPreview(items)} qualified on Live Radar.`,
              "/",
              meta.nowMs,
            ),
          );
        }

        if (prefs.events.removed && removed.length > 0) {
          alerts.push(
            ...coalesceFeedAlerts(
              "radar",
              "removed",
              removed.map((sym) => ({
                symbol: sym,
                title: `5/5 Radar: ${sym} removed`,
                body: `${sym} left 5/5 Live Radar.`,
                href: `/?symbol=${encodeURIComponent(sym)}`,
              })),
              (count) => `5/5 Radar: ${count} candidates removed`,
              (items) => `${formatSymbolPreview(items)} left Live Radar.`,
              "/",
              meta.nowMs,
            ),
          );
        }
      }
    }

    return {
      nextState: {
        ...state,
        radarAuthority: {
          status: "current",
          recoveredClientAtMs,
          lastCurrentServerTsMs: serverTsMs,
        },
        watchlistHoldClearedClientAtMs: nextHoldClearedAtMs,
        radar: {
          baseline: nextBaseline,
          lastServerTsMs: serverTsMs,
          lastRequestStartedAtMs: meta.requestStartedAtMs,
        },
        lastSampledAtMs: {
          ...state.lastSampledAtMs,
          radar: meta.nowMs,
        },
      },
      alerts,
      accepted: true,
      rejectedReason: null,
    };
  }

  // Ordering must run BEFORE progress/withhold mutates radarAuthority or watchlistHoldPending.
  if (
    serverTsMs !== null &&
    state.radar.lastServerTsMs !== null &&
    serverTsMs < state.radar.lastServerTsMs
  ) {
    return rejectResult(state, "stale_server_timestamp");
  }
  if (
    state.radar.lastRequestStartedAtMs !== null &&
    meta.requestStartedAtMs < state.radar.lastRequestStartedAtMs
  ) {
    return rejectResult(state, "out_of_order_radar_response");
  }

  const nextLastServerTsMs =
    publication.action === "withhold" &&
    serverTsMs !== null &&
    (state.radar.lastServerTsMs === null || serverTsMs > state.radar.lastServerTsMs)
      ? serverTsMs
      : state.radar.lastServerTsMs;

  return {
    nextState: {
      ...state,
      radarAuthority: {
        status: publication.action === "withhold" ? "withheld" : "progress",
        recoveredClientAtMs: null,
        lastCurrentServerTsMs: state.radarAuthority.lastCurrentServerTsMs,
      },
      watchlistHoldPending: true,
      watchlistHoldClearedClientAtMs: null,
      radar: {
        ...state.radar,
        lastServerTsMs: nextLastServerTsMs,
        lastRequestStartedAtMs: meta.requestStartedAtMs,
      },
      lastSampledAtMs: {
        ...state.lastSampledAtMs,
        radar: meta.nowMs,
      },
    },
    alerts: [],
    accepted: true,
    rejectedReason: null,
  };
}

/** Ingest a `/api/watchlist/auto` snapshot with Radar cross-feed and same-clock recovery guards. */
export function ingestWatchlistSnapshot(
  state: NotificationState,
  prefs: NotificationPrefs,
  payload: unknown,
  meta: SnapshotIngestMeta,
): IngestResult {
  const gateFailure = checkCommonGate(state, prefs, "watchlist", meta);
  if (gateFailure) return rejectResult(state, gateFailure);
  if (!isPlainObject(payload) || !Array.isArray(payload.watchlist)) {
    return rejectResult(state, "invalid_watchlist_payload");
  }

  const serverTsMs = parseUtcTimestampMs(payload.generated_at);
  if (serverTsMs === null) {
    return rejectResult(state, "invalid_watchlist_timestamp");
  }

  if (
    isOutOfOrderServerRequest(
      state.watchlist.lastServerTsMs,
      state.watchlist.lastRequestStartedAtMs,
      serverTsMs,
      meta.requestStartedAtMs,
    )
  ) {
    return rejectResult(state, "out_of_order_watchlist_response");
  }

  if (
    (typeof payload.refresh_warning === "string" && payload.refresh_warning.trim().length > 0) ||
    (payload.refresh_warning !== undefined &&
      payload.refresh_warning !== null &&
      typeof payload.refresh_warning !== "string" &&
      Boolean(payload.refresh_warning))
  ) {
    return rejectResult(state, "refresh_warning");
  }

  const radarPub = isPlainObject(payload.radar_publication) ? payload.radar_publication : null;
  const radarPubStatus = radarPub && typeof radarPub.status === "string" ? radarPub.status : null;
  const radarPubTsMs = radarPub ? parseUtcTimestampMs(radarPub.timestamp) : null;

  if (!radarPub || radarPubStatus !== "current" || radarPubTsMs === null) {
    // Do not let a delayed pre-recovery Watchlist response reopen or erase an already-recorded recovery.
    const supersededByRadarRecovery =
      state.radarAuthority.status === "current" &&
      ((state.radarAuthority.recoveredClientAtMs !== null &&
        meta.requestStartedAtMs < state.radarAuthority.recoveredClientAtMs) ||
        (radarPubTsMs !== null &&
          state.radarAuthority.lastCurrentServerTsMs !== null &&
          radarPubTsMs < state.radarAuthority.lastCurrentServerTsMs));
    if (supersededByRadarRecovery) {
      return rejectResult(state, "pre_recovery_watchlist_response");
    }
    return {
      nextState: {
        ...state,
        watchlistHoldPending: true,
        watchlistHoldClearedClientAtMs: null,
        watchlist: {
          ...state.watchlist,
          lastServerTsMs: serverTsMs,
          lastRequestStartedAtMs: meta.requestStartedAtMs,
        },
        lastSampledAtMs: {
          ...state.lastSampledAtMs,
          watchlist: meta.nowMs,
        },
      },
      alerts: [],
      accepted: false,
      rejectedReason:
        radarPubStatus === "progress" ? "radar_publication_progress" : "radar_publication_withheld",
    };
  }

  if (
    state.radarAuthority.status === "withheld" ||
    state.radarAuthority.status === "progress"
  ) {
    return {
      nextState: {
        ...state,
        watchlistHoldPending: true,
        watchlistHoldClearedClientAtMs: null,
        watchlist: {
          ...state.watchlist,
          lastServerTsMs: serverTsMs,
          lastRequestStartedAtMs: meta.requestStartedAtMs,
        },
        lastSampledAtMs: {
          ...state.lastSampledAtMs,
          watchlist: meta.nowMs,
        },
      },
      alerts: [],
      accepted: false,
      rejectedReason: "radar_authority_not_current",
    };
  }

  if (state.watchlistHoldPending) {
    const clientCleared =
      state.watchlistHoldClearedClientAtMs !== null &&
      meta.requestStartedAtMs >= state.watchlistHoldClearedClientAtMs;
    const serverCleared =
      state.radarAuthority.lastCurrentServerTsMs === null ||
      radarPubTsMs >= state.radarAuthority.lastCurrentServerTsMs;

    if (!clientCleared || !serverCleared) {
      return rejectResult(state, "watchlist_hold_recovery_boundary");
    }
  }

  const nextEntries: Record<string, WatchlistBaselineEntry> = {};
  for (const row of payload.watchlist) {
    if (!isPlainObject(row)) continue;
    const sym = normalizeSymbol(row.symbol);
    if (!sym) continue;
    const direction = normalizeDirection(row.direction);
    const key = `${sym}:${direction}`;
    if (Object.hasOwn(nextEntries, key)) continue;
    const episodeId = normalizeEpisodeId(row.episode_id);
    setSafeProp(nextEntries, key, {
      symbol: sym,
      direction,
      episodeId,
    });
  }

  const alerts: NotificationAlert[] = [];
  if (state.watchlist.baseline !== null) {
    const prevMap = state.watchlist.baseline;
    const addedEntries: WatchlistBaselineEntry[] = [];
    const removedEntries: WatchlistBaselineEntry[] = [];

    for (const key of Object.keys(nextEntries)) {
      if (!Object.hasOwn(prevMap, key)) {
        addedEntries.push(nextEntries[key]);
      }
    }
    for (const key of Object.keys(prevMap)) {
      if (!Object.hasOwn(nextEntries, key)) {
        removedEntries.push(prevMap[key]);
      }
    }

    if (prefs.events.added && addedEntries.length > 0) {
      alerts.push(
        ...coalesceFeedAlerts(
          "watchlist",
          "added",
          addedEntries.map((entry) => ({
            symbol: entry.symbol,
            title: `48h Watchlist: ${entry.symbol} added`,
            body: `${entry.symbol} (${entry.direction.toUpperCase()}) entered 48h Auto-Watchlist.`,
            href: entry.episodeId
              ? `/?watchlistEpisode=${encodeURIComponent(entry.episodeId)}`
              : "/watchlist",
          })),
          (count) => `48h Watchlist: ${count} candidates added`,
          (items) => `${formatSymbolPreview(items)} entered 48h Auto-Watchlist.`,
          "/watchlist",
          meta.nowMs,
        ),
      );
    }

    if (prefs.events.removed && removedEntries.length > 0) {
      alerts.push(
        ...coalesceFeedAlerts(
          "watchlist",
          "removed",
          removedEntries.map((entry) => ({
            symbol: entry.symbol,
            title: `48h Watchlist: ${entry.symbol} removed`,
            body: `${entry.symbol} (${entry.direction.toUpperCase()}) left 48h Auto-Watchlist.`,
            href: "/watchlist",
          })),
          (count) => `48h Watchlist: ${count} candidates removed`,
          (items) => `${formatSymbolPreview(items)} left 48h Auto-Watchlist.`,
          "/watchlist",
          meta.nowMs,
        ),
      );
    }
  }

  return {
    nextState: {
      ...state,
      watchlistHoldPending: false,
      watchlist: {
        baseline: nextEntries,
        lastServerTsMs: serverTsMs,
        lastRequestStartedAtMs: meta.requestStartedAtMs,
      },
      lastSampledAtMs: {
        ...state.lastSampledAtMs,
        watchlist: meta.nowMs,
      },
    },
    alerts,
    accepted: true,
    rejectedReason: null,
  };
}

function computePbuEpisodeWatermarkMs(payload: Record<string, unknown>): number | null {
  let maxTs: number | null = null;
  const updateMax = (ts: number | null) => {
    if (ts !== null && (maxTs === null || ts > maxTs)) {
      maxTs = ts;
    }
  };

  if (Array.isArray(payload.active)) {
    for (const ep of payload.active) {
      if (!isPlainObject(ep)) continue;
      updateMax(parseUtcTimestampMs(ep.updated_at));
      updateMax(parseUtcTimestampMs(ep.enrolled_at));
    }
  }

  if (Array.isArray(payload.resolved)) {
    for (const ep of payload.resolved) {
      if (!isPlainObject(ep)) continue;
      updateMax(parseUtcTimestampMs(ep.resolved_at));
      updateMax(parseUtcTimestampMs(ep.updated_at));
    }
  }

  return maxTs;
}

/** Ingest a `/api/screener/pbu-watch` snapshot for `pbu_active` and `pbu_staged`. */
export function ingestPbuSnapshot(
  state: NotificationState,
  prefs: NotificationPrefs,
  payload: unknown,
  meta: SnapshotIngestMeta,
  deps: PbuNotificationDeps,
): IngestResult {
  const gateFailure = checkCommonGate(state, prefs, "pbu", meta);
  if (gateFailure) return rejectResult(state, gateFailure);

  if (!isPlainObject(payload) || typeof payload.enabled !== "boolean") {
    return rejectResult(state, "invalid_pbu_payload");
  }

  const latestCycle = isPlainObject(payload.latest_cycle) ? payload.latest_cycle : null;
  const cycleEvaluatedAtMs = latestCycle ? parseUtcTimestampMs(latestCycle.evaluated_at) : null;
  const episodeWatermarkMs = computePbuEpisodeWatermarkMs(payload);

  // Reject out-of-order responses using strictly separate server watermarks and client request ordering.
  if (
    cycleEvaluatedAtMs !== null &&
    state.pbu.cycleEvaluatedAtMs !== null &&
    cycleEvaluatedAtMs < state.pbu.cycleEvaluatedAtMs
  ) {
    return rejectResult(state, "stale_pbu_cycle_watermark");
  }
  if (
    episodeWatermarkMs !== null &&
    state.pbu.episodeWatermarkMs !== null &&
    episodeWatermarkMs < state.pbu.episodeWatermarkMs
  ) {
    return rejectResult(state, "stale_pbu_episode_watermark");
  }

  const hasNewerCycle =
    cycleEvaluatedAtMs !== null &&
    (state.pbu.cycleEvaluatedAtMs === null || cycleEvaluatedAtMs > state.pbu.cycleEvaluatedAtMs);
  const hasNewerEpisode =
    episodeWatermarkMs !== null &&
    (state.pbu.episodeWatermarkMs === null || episodeWatermarkMs > state.pbu.episodeWatermarkMs);

  if (
    !hasNewerCycle &&
    !hasNewerEpisode &&
    state.pbu.lastRequestStartedAtMs !== null &&
    meta.requestStartedAtMs < state.pbu.lastRequestStartedAtMs
  ) {
    return rejectResult(state, "out_of_order_pbu_response");
  }

  const nextCycleWatermark =
    cycleEvaluatedAtMs !== null
      ? Math.max(cycleEvaluatedAtMs, state.pbu.cycleEvaluatedAtMs ?? cycleEvaluatedAtMs)
      : state.pbu.cycleEvaluatedAtMs;
  const nextEpisodeWatermark =
    episodeWatermarkMs !== null
      ? Math.max(episodeWatermarkMs, state.pbu.episodeWatermarkMs ?? episodeWatermarkMs)
      : state.pbu.episodeWatermarkMs;

  if (payload.enabled === false) {
    return {
      nextState: {
        ...state,
        pbu: {
          cycleEvaluatedAtMs: nextCycleWatermark,
          episodeWatermarkMs: nextEpisodeWatermark,
          lastRequestStartedAtMs: meta.requestStartedAtMs,
          activeBaseline: null,
          stagedBaseline: null,
        },
        lastSampledAtMs: {
          ...state.lastSampledAtMs,
          pbu: meta.nowMs,
        },
      },
      alerts: [],
      accepted: true,
      rejectedReason: null,
    };
  }

  if (!Array.isArray(payload.active)) {
    return rejectResult(state, "invalid_pbu_active_array");
  }

  const nextActiveEntries: Record<string, PbuActiveBaselineEntry> = {};
  for (const rawEp of payload.active) {
    if (!isPlainObject(rawEp)) continue;
    if (
      rawEp.shadow_only !== true ||
      rawEp.direction !== "short" ||
      rawEp.state !== "watching"
    ) {
      continue;
    }
    const episodeId = normalizeEpisodeId(rawEp.episode_id);
    const symbol = normalizeSymbol(rawEp.symbol);
    if (!episodeId || !symbol) continue;
    if (!Object.hasOwn(nextActiveEntries, episodeId)) {
      setSafeProp(nextActiveEntries, episodeId, { episodeId, symbol });
    }
  }

  const validActiveCount = Object.keys(nextActiveEntries).length;
  if (
    latestCycle &&
    latestCycle.status === "ok" &&
    typeof latestCycle.active_count === "number" &&
    validActiveCount !== latestCycle.active_count
  ) {
    return rejectResult(state, "active_count_mismatch");
  }

  const activeSymbols = new Set<string>(
    Object.values(nextActiveEntries).map((entry) => entry.symbol),
  );
  const alerts: NotificationAlert[] = [];

  if (state.pbu.activeBaseline !== null) {
    const prevActive = state.pbu.activeBaseline;
    const addedActive: PbuActiveBaselineEntry[] = [];
    const removedActive: PbuActiveBaselineEntry[] = [];

    for (const key of Object.keys(nextActiveEntries)) {
      if (!Object.hasOwn(prevActive, key)) {
        addedActive.push(nextActiveEntries[key]);
      }
    }
    for (const key of Object.keys(prevActive)) {
      if (!Object.hasOwn(nextActiveEntries, key)) {
        removedActive.push(prevActive[key]);
      }
    }

    if (prefs.events.added && addedActive.length > 0) {
      alerts.push(
        ...coalesceFeedAlerts(
          "pbu_active",
          "added",
          addedActive.map((ep) => ({
            symbol: ep.symbol,
            title: `PBU Shadow Short: ${ep.symbol} active`,
            body: `${ep.symbol} enrolled in PBU Shadow Shorts.`,
            href: sanitizeInternalHref(
              deps.buildPbuEpisodeHref(ep.episodeId),
              "/watchlist?tab=shadow",
            ),
          })),
          (count) => `PBU Shadow Shorts: ${count} active added`,
          (items) => `${formatSymbolPreview(items)} enrolled in PBU Shadow Shorts.`,
          "/watchlist?tab=shadow",
          meta.nowMs,
        ),
      );
    }

    if (prefs.events.removed && removedActive.length > 0) {
      alerts.push(
        ...coalesceFeedAlerts(
          "pbu_active",
          "removed",
          removedActive.map((ep) => ({
            symbol: ep.symbol,
            title: `PBU Shadow Short: ${ep.symbol} removed`,
            body: `${ep.symbol} exited active PBU Shadow Shorts.`,
            href: sanitizeInternalHref(
              deps.buildPbuEpisodeHref(ep.episodeId),
              "/watchlist?tab=shadow",
            ),
          })),
          (count) => `PBU Shadow Shorts: ${count} active removed`,
          (items) => `${formatSymbolPreview(items)} exited active PBU Shadow Shorts.`,
          "/watchlist?tab=shadow",
          meta.nowMs,
        ),
      );
    }
  }

  let nextStagedBaseline = state.pbu.stagedBaseline;

  const stagedPolicyMatch =
    latestCycle !== null &&
    latestCycle.status === "ok" &&
    typeof payload.policy_version === "string" &&
    payload.policy_version.length > 0 &&
    latestCycle.policy_version === payload.policy_version;

  if (Array.isArray(payload.watchlist_stages) && stagedPolicyMatch) {
    const nextStagedEntries: Record<string, PbuStagedBaselineEntry> = {};
    let expiredNonActiveStageRows = 0;

    for (const rawRow of payload.watchlist_stages) {
      if (!isPlainObject(rawRow)) continue;
      if (typeof rawRow.symbol !== "string" || !PBU_STAGE_SYMBOL_RE.test(rawRow.symbol)) continue;
      if (rawRow.stage !== "early_watch" && rawRow.stage !== "exhaustion_staging") continue;
      const sym = rawRow.symbol.toUpperCase();
      if (activeSymbols.has(sym)) continue;

      const observedAtMs = parseUtcTimestampMs(rawRow.observed_at);
      const expiresAtMs = parseUtcTimestampMs(rawRow.expires_at);
      if (observedAtMs === null || expiresAtMs === null) continue;
      if (observedAtMs > meta.nowMs) continue;
      if (expiresAtMs <= meta.nowMs) {
        expiredNonActiveStageRows += 1;
        continue;
      }

      const key = `stage:${sym}`;
      if (!Object.hasOwn(nextStagedEntries, key)) {
        setSafeProp(nextStagedEntries, key, { symbol: sym, stage: rawRow.stage });
      }
    }

    let stagedAuthoritative = true;
    if (Object.keys(nextStagedEntries).length === 0) {
      const hasNonActiveCandidate = (rows: unknown): boolean => {
        if (!Array.isArray(rows)) return false;
        for (const row of rows) {
          if (!isPlainObject(row)) continue;
          const sym = typeof row.symbol === "string" ? row.symbol.trim().toUpperCase() : "";
          if (!PBU_STAGE_SYMBOL_RE.test(sym)) continue;
          if (!activeSymbols.has(sym)) return true;
        }
        return false;
      };

      const isSameSeenCycle =
        state.pbu.cycleEvaluatedAtMs !== null &&
        cycleEvaluatedAtMs !== null &&
        cycleEvaluatedAtMs === state.pbu.cycleEvaluatedAtMs;

      const hasVanishedNonGraduatedPrior =
        state.pbu.stagedBaseline !== null &&
        Object.values(state.pbu.stagedBaseline).some((entry) => !activeSymbols.has(entry.symbol));

      const isClientClockExpiryOfSeenCycle =
        isSameSeenCycle && (expiredNonActiveStageRows > 0 || hasVanishedNonGraduatedPrior);

      if (
        hasNonActiveCandidate(payload.staging) ||
        hasNonActiveCandidate(payload.early_watch) ||
        isClientClockExpiryOfSeenCycle
      ) {
        stagedAuthoritative = false;
      }
    }

    if (stagedAuthoritative) {
      if (state.pbu.stagedBaseline !== null) {
        const prevStaged = state.pbu.stagedBaseline;
        const addedStaged: PbuStagedBaselineEntry[] = [];
        const removedStaged: PbuStagedBaselineEntry[] = [];

        for (const key of Object.keys(nextStagedEntries)) {
          if (!Object.hasOwn(prevStaged, key)) {
            addedStaged.push(nextStagedEntries[key]);
          }
        }
        for (const key of Object.keys(prevStaged)) {
          if (!Object.hasOwn(nextStagedEntries, key)) {
            const prevEntry = prevStaged[key];
            // Suppress redundant staged-removal alerts when the symbol graduated to pbu_active.
            if (!activeSymbols.has(prevEntry.symbol)) {
              removedStaged.push(prevEntry);
            }
          }
        }

        if (prefs.events.added && addedStaged.length > 0) {
          alerts.push(
            ...coalesceFeedAlerts(
              "pbu_staged",
              "added",
              addedStaged.map((entry) => ({
                symbol: entry.symbol,
                title: `PBU Staged: ${entry.symbol} added`,
                body: `${entry.symbol} (${entry.stage === "exhaustion_staging" ? "Exhaustion Staging" : "Early Watch"}) staged for PBU Shadow Shorts.`,
                href: "/watchlist?tab=shadow",
              })),
              (count) => `PBU Staged: ${count} candidates added`,
              (items) => `${formatSymbolPreview(items)} staged for PBU Shadow Shorts.`,
              "/watchlist?tab=shadow",
              meta.nowMs,
            ),
          );
        }

        if (prefs.events.removed && removedStaged.length > 0) {
          alerts.push(
            ...coalesceFeedAlerts(
              "pbu_staged",
              "removed",
              removedStaged.map((entry) => ({
                symbol: entry.symbol,
                title: `PBU Staged: ${entry.symbol} removed`,
                body: `${entry.symbol} left PBU Shadow Shorts staging.`,
                href: "/watchlist?tab=shadow",
              })),
              (count) => `PBU Staged: ${count} candidates removed`,
              (items) => `${formatSymbolPreview(items)} left PBU Shadow Shorts staging.`,
              "/watchlist?tab=shadow",
              meta.nowMs,
            ),
          );
        }
      }
      nextStagedBaseline = nextStagedEntries;
    }
  }

  return {
    nextState: {
      ...state,
      pbu: {
        cycleEvaluatedAtMs: nextCycleWatermark,
        episodeWatermarkMs: nextEpisodeWatermark,
        lastRequestStartedAtMs: meta.requestStartedAtMs,
        activeBaseline: nextActiveEntries,
        stagedBaseline: nextStagedBaseline,
      },
      lastSampledAtMs: {
        ...state.lastSampledAtMs,
        pbu: meta.nowMs,
      },
    },
    alerts,
    accepted: true,
    rejectedReason: null,
  };
}

/** Determine whether fallback polling should skip due to fresh page data or an active lease. */
export function shouldSkipFallbackPoll(
  state: NotificationState,
  endpoint: NotificationEndpoint,
  nowMs: number,
): boolean {
  if (!Number.isFinite(nowMs)) return true;
  const lastSampled = state.lastSampledAtMs[endpoint];
  if (lastSampled !== null && nowMs - lastSampled < FRESH_WINDOW_MS) {
    return true;
  }
  const lease = state.leases[endpoint];
  if (lease !== null && lease.expiresAtMs > nowMs) {
    return true;
  }
  return false;
}

/** Record an owner-token fallback poll lease expiring after LEASE_TTL_MS. */
export function claimPollLease(
  state: NotificationState,
  endpoint: NotificationEndpoint,
  ownerToken: string,
  nowMs: number,
): NotificationState {
  if (!ownerToken.trim() || !Number.isFinite(nowMs)) {
    return state;
  }
  return {
    ...state,
    leases: {
      ...state.leases,
      [endpoint]: {
        ownerToken,
        expiresAtMs: nowMs + LEASE_TTL_MS,
      },
    },
  };
}

/** Check whether the given ownerToken currently holds an unexpired fallback lease. */
export function isPollLeaseActive(
  state: NotificationState,
  endpoint: NotificationEndpoint,
  ownerToken: string,
  nowMs: number,
): boolean {
  if (!ownerToken.trim() || !Number.isFinite(nowMs)) return false;
  const lease = state.leases[endpoint];
  if (lease === null) return false;
  return lease.ownerToken === ownerToken && lease.expiresAtMs > nowMs;
}

/** Release the endpoint fallback lease only if ownerToken still matches the active holder. */
export function releasePollLease(
  state: NotificationState,
  endpoint: NotificationEndpoint,
  ownerToken: string,
): NotificationState {
  if (state.leases[endpoint]?.ownerToken !== ownerToken) {
    return state;
  }
  return {
    ...state,
    leases: {
      ...state.leases,
      [endpoint]: null,
    },
  };
}

export type NotificationSupportReason =
  | "insecure_context"
  | "no_notification_api"
  | "no_web_locks"
  | "constructor_unsupported";

export interface NotificationSupportStatus {
  supported: boolean;
  reason?: NotificationSupportReason;
  permission: NotificationPermission | "unsupported";
}

export interface CandidateSnapshotEventDetail {
  endpoint: NotificationEndpoint;
  payload: unknown;
  requestStartedAtMs: number;
}

export interface StorageLike {
  getItem: (key: string) => string | null;
  setItem: (key: string, value: string) => void;
  removeItem?: (key: string) => void;
}

export interface WebLocksLike {
  request: <T>(name: string, callback: () => Promise<T> | T) => Promise<T>;
}

export interface FetchResponseLike {
  ok: boolean;
  json: () => Promise<unknown>;
}

export type FetchLike = (
  input: string,
  init?: { cache?: RequestCache; credentials?: RequestCredentials; signal?: AbortSignal },
) => Promise<FetchResponseLike>;

export interface NotificationInstanceLike {
  close?: () => void;
  onclick?: unknown;
}

export interface NotificationCtorLike {
  new (title: string, options?: { body?: string; data?: unknown }): NotificationInstanceLike;
  readonly permission?: NotificationPermission;
  requestPermission?: () => Promise<NotificationPermission>;
}

export interface BroadcastChannelLike {
  postMessage: (message: unknown) => void;
  onmessage?: unknown;
  addEventListener?: (type: "message", listener: (event: { data: unknown }) => void) => void;
  removeEventListener?: (type: "message", listener: (event: { data: unknown }) => void) => void;
  close?: () => void;
}

export interface WindowLike {
  isSecureContext?: boolean;
  navigator?: { locks?: WebLocksLike | null } | null;
  focus?: () => void;
  addEventListener?: (type: string, listener: (event: unknown) => void) => void;
  removeEventListener?: (type: string, listener: (event: unknown) => void) => void;
}

export interface DocumentLike {
  addEventListener?: (type: string, listener: (event: unknown) => void) => void;
  removeEventListener?: (type: string, listener: (event: unknown) => void) => void;
}

export interface DetectNotificationSupportEnv {
  isSecureContext?: boolean;
  windowRef?: WindowLike | null;
  locks?: WebLocksLike | null;
  NotificationCtor?: NotificationCtorLike | null;
  constructorUnsupported?: boolean;
}

export interface NotificationRuntimeEnv extends DetectNotificationSupportEnv {
  storage?: StorageLike | null;
  fetchImpl?: FetchLike | null;
  broadcastChannel?: BroadcastChannelLike | null;
  BroadcastChannelCtor?: (new (name: string) => BroadcastChannelLike) | null;
  documentRef?: DocumentLike | null;
  now?: () => number;
  randomId?: () => string;
  setTimeoutImpl?: (callback: () => void, ms: number) => unknown;
  clearTimeoutImpl?: (id: unknown) => void;
  setIntervalImpl?: (callback: () => void, ms: number) => unknown;
  clearIntervalImpl?: (id: unknown) => void;
  onNavigate?: (href: string) => void;
  resolvePublication?: RadarNotificationDeps["resolvePublication"];
  buildPbuEpisodeHref?: PbuNotificationDeps["buildPbuEpisodeHref"];
}

export interface NotificationRuntimeSnapshot {
  prefs: NotificationPrefs;
  support: NotificationSupportStatus;
}

export interface IngestLeaseCheck {
  ownerToken: string;
  capturedMasterGeneration?: number;
  capturedListGeneration?: number;
}

export interface EnableNotificationsResult {
  ok: boolean;
  permission: NotificationPermission | "unsupported";
  support: NotificationSupportStatus;
}

export interface SendTestAlertResult {
  ok: boolean;
  reason?: string;
  support: NotificationSupportStatus;
}

export interface NotificationRuntime {
  getPrefs: () => NotificationPrefs;
  getSupport: () => NotificationSupportStatus;
  subscribe: (listener: (snapshot: NotificationRuntimeSnapshot) => void) => () => void;
  enableWithPermission: () => Promise<EnableNotificationsResult>;
  setMasterEnabled: (enabled: boolean) => Promise<NotificationPrefs>;
  setListEnabled: (list: NotificationEndpoint, enabled: boolean) => Promise<NotificationPrefs>;
  setEventEnabled: (eventType: NotificationEventType, enabled: boolean) => Promise<NotificationPrefs>;
  sendTestAlert: () => Promise<SendTestAlertResult>;
  ingestSnapshot: (
    endpoint: NotificationEndpoint,
    payload: unknown,
    requestStartedAtMs: number,
    leaseCheck?: IngestLeaseCheck,
  ) => Promise<IngestResult>;
  runFallbackTick: (forceImmediateForUnbaselined?: boolean) => Promise<void>;
  start: (onNavigate: (href: string) => void) => () => void;
  stop: () => void;
}

function readValidPermission(
  notifCtor: NotificationCtorLike | null | undefined,
): NotificationPermission | "unsupported" {
  const perm = notifCtor?.permission;
  if (perm === "default" || perm === "denied" || perm === "granted") {
    return perm;
  }
  return "unsupported";
}

/** Detect whether secure context, Notification constructor, and Web Locks are supported. */
export function detectNotificationSupport(
  env?: DetectNotificationSupportEnv,
): NotificationSupportStatus {
  const hasGlobalWindow = typeof window !== "undefined";
  const win =
    env && env.windowRef !== undefined
      ? env.windowRef
      : hasGlobalWindow
        ? (window as unknown as WindowLike)
        : null;

  let isSecure: boolean;
  if (env && env.isSecureContext !== undefined) {
    isSecure = Boolean(env.isSecureContext);
  } else if (env && env.windowRef !== undefined) {
    if (env.windowRef === null) {
      isSecure = false;
    } else if (typeof env.windowRef.isSecureContext === "boolean") {
      isSecure = env.windowRef.isSecureContext;
    } else {
      isSecure = true;
    }
  } else if (hasGlobalWindow) {
    isSecure = window.isSecureContext === true;
  } else {
    isSecure = env !== undefined;
  }

  let notifCtor: NotificationCtorLike | null = null;
  if (env && env.NotificationCtor !== undefined) {
    notifCtor = env.NotificationCtor;
  } else if (win && "Notification" in (win as unknown as Record<string, unknown>)) {
    const candidate = (win as unknown as { Notification?: unknown }).Notification;
    notifCtor = typeof candidate === "function" ? (candidate as NotificationCtorLike) : null;
  } else if (!env && typeof Notification === "function") {
    notifCtor = Notification as unknown as NotificationCtorLike;
  }

  let locks: WebLocksLike | null = null;
  if (env && env.locks !== undefined) {
    locks = env.locks;
  } else if (win?.navigator && "locks" in win.navigator) {
    locks = win.navigator.locks ?? null;
  } else if ((!env || env.windowRef === undefined) && typeof navigator !== "undefined") {
    locks = ((navigator as unknown as { locks?: WebLocksLike | null }).locks) ?? null;
  }

  const permission = readValidPermission(notifCtor);

  if (!isSecure) {
    return { supported: false, reason: "insecure_context", permission };
  }
  if (typeof notifCtor !== "function") {
    return { supported: false, reason: "no_notification_api", permission: "unsupported" };
  }
  if (!locks || typeof locks.request !== "function") {
    return { supported: false, reason: "no_web_locks", permission };
  }
  if (env?.constructorUnsupported === true) {
    return { supported: false, reason: "constructor_unsupported", permission };
  }

  return { supported: true, permission };
}

function fallbackUrlForEndpoint(endpoint: NotificationEndpoint): string {
  if (endpoint === "radar") return "/api/screener/live";
  if (endpoint === "watchlist") return "/api/watchlist/auto?days=7";
  return "/api/screener/pbu-watch";
}

function isEndpointUnbaselined(
  state: NotificationState,
  prefs: NotificationPrefs,
  endpoint: NotificationEndpoint,
): boolean {
  if (endpoint === "radar") {
    return (
      state.lastSampledAtMs.radar === null ||
      (state.radar.lastRequestStartedAtMs ?? -1) < state.enabledAtMs.radar ||
      (prefs.lists.radar && state.radar.baseline === null) ||
      state.radarAuthority.status === "unknown" ||
      state.watchlistHoldPending
    );
  }
  if (endpoint === "watchlist") {
    return (
      state.lastSampledAtMs.watchlist === null ||
      (state.watchlist.lastRequestStartedAtMs ?? -1) < state.enabledAtMs.watchlist ||
      state.watchlist.baseline === null
    );
  }
  return (
    state.lastSampledAtMs.pbu === null ||
    (state.pbu.lastRequestStartedAtMs ?? -1) < state.enabledAtMs.pbu
  );
}

/** Create an injectable cross-tab notification coordinator and lease-guarded fallback poller. */
export function createNotificationRuntime(
  envOverrides: NotificationRuntimeEnv = {},
): NotificationRuntime {
  let fallbackCounter = 0;
  let constructorUnsupported = Boolean(envOverrides.constructorUnsupported);
  let navigateHandler: ((href: string) => void) | undefined = envOverrides.onNavigate;
  const listeners = new Set<(snapshot: NotificationRuntimeSnapshot) => void>();
  let activeCleanup: (() => void) | null = null;

  const hasWindow = typeof window !== "undefined";
  const windowRef: WindowLike | null =
    envOverrides.windowRef !== undefined
      ? envOverrides.windowRef
      : hasWindow
        ? (window as unknown as WindowLike)
        : null;
  const documentRef: DocumentLike | null =
    envOverrides.documentRef !== undefined
      ? envOverrides.documentRef
      : typeof document !== "undefined"
        ? (document as unknown as DocumentLike)
        : null;

  const resolveStorage = (): StorageLike | null => {
    if (envOverrides.storage !== undefined) return envOverrides.storage;
    if (!hasWindow) return null;
    try {
      return window.localStorage;
    } catch {
      return null;
    }
  };

  const resolveLocks = (): WebLocksLike | null => {
    if (envOverrides.locks !== undefined) return envOverrides.locks;
    if (windowRef?.navigator && "locks" in windowRef.navigator) {
      return windowRef.navigator.locks ?? null;
    }
    if (typeof navigator !== "undefined") {
      return ((navigator as unknown as { locks?: WebLocksLike | null }).locks) ?? null;
    }
    return null;
  };

  const resolveNotificationCtor = (): NotificationCtorLike | null => {
    if (envOverrides.NotificationCtor !== undefined) return envOverrides.NotificationCtor;
    if (windowRef && "Notification" in (windowRef as unknown as Record<string, unknown>)) {
      const candidate = (windowRef as unknown as { Notification?: unknown }).Notification;
      return typeof candidate === "function" ? (candidate as NotificationCtorLike) : null;
    }
    if (hasWindow && "Notification" in window) {
      return window.Notification as unknown as NotificationCtorLike;
    }
    return null;
  };

  const resolveFetch = (): FetchLike | null => {
    if (envOverrides.fetchImpl !== undefined) return envOverrides.fetchImpl;
    if (hasWindow && typeof window.fetch === "function") {
      return window.fetch.bind(window) as FetchLike;
    }
    if (typeof globalThis.fetch === "function") {
      return globalThis.fetch.bind(globalThis) as FetchLike;
    }
    return null;
  };

  const now = (): number => {
    if (typeof envOverrides.now === "function") return envOverrides.now();
    return Date.now();
  };

  const randomId = (): string => {
    if (typeof envOverrides.randomId === "function") return envOverrides.randomId();
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
      return crypto.randomUUID();
    }
    fallbackCounter += 1;
    return `notif-${now()}-${fallbackCounter}-${Math.random().toString(36).slice(2, 10)}`;
  };

  const scheduleTimeout = (cb: () => void, ms: number): unknown => {
    if (typeof envOverrides.setTimeoutImpl === "function") {
      return envOverrides.setTimeoutImpl(cb, ms);
    }
    return globalThis.setTimeout(cb, ms);
  };

  const clearScheduledTimeout = (id: unknown): void => {
    if (typeof envOverrides.clearTimeoutImpl === "function") {
      envOverrides.clearTimeoutImpl(id);
      return;
    }
    globalThis.clearTimeout(id as ReturnType<typeof setTimeout>);
  };

  const scheduleInterval = (cb: () => void, ms: number): unknown => {
    if (typeof envOverrides.setIntervalImpl === "function") {
      return envOverrides.setIntervalImpl(cb, ms);
    }
    return globalThis.setInterval(cb, ms);
  };

  const clearScheduledInterval = (id: unknown): void => {
    if (typeof envOverrides.clearIntervalImpl === "function") {
      envOverrides.clearIntervalImpl(id);
      return;
    }
    globalThis.clearInterval(id as ReturnType<typeof setInterval>);
  };

  const readPrefs = (): NotificationPrefs => {
    const store = resolveStorage();
    if (!store) return cloneDefaultPrefs();
    try {
      return parseNotificationPrefs(store.getItem(NOTIF_PREFS_STORAGE_KEY));
    } catch {
      return cloneDefaultPrefs();
    }
  };

  const writePrefs = (prefs: NotificationPrefs): void => {
    const store = resolveStorage();
    if (!store) return;
    try {
      store.setItem(NOTIF_PREFS_STORAGE_KEY, JSON.stringify(prefs));
    } catch {
      // ignore storage quota/privacy failures
    }
  };

  const readState = (): NotificationState => {
    const store = resolveStorage();
    if (!store) return createEmptyNotificationState();
    try {
      return parseNotificationState(store.getItem(NOTIF_STATE_STORAGE_KEY));
    } catch {
      return createEmptyNotificationState();
    }
  };

  const writeState = (state: NotificationState): boolean => {
    const store = resolveStorage();
    if (!store) return false;
    try {
      store.setItem(NOTIF_STATE_STORAGE_KEY, JSON.stringify(state));
      return true;
    } catch {
      return false;
    }
  };

  const getSupport = (): NotificationSupportStatus =>
    detectNotificationSupport({
      isSecureContext: envOverrides.isSecureContext,
      windowRef,
      locks: resolveLocks(),
      NotificationCtor: resolveNotificationCtor(),
      constructorUnsupported,
    });

  const getPrefs = (): NotificationPrefs => readPrefs();

  const notifySubscribers = (): void => {
    const snapshot: NotificationRuntimeSnapshot = {
      prefs: getPrefs(),
      support: getSupport(),
    };
    for (const listener of [...listeners]) {
      try {
        listener(snapshot);
      } catch {
        // isolate subscriber errors
      }
    }
  };

  let activeChannel: BroadcastChannelLike | null =
    envOverrides.broadcastChannel !== undefined ? envOverrides.broadcastChannel : null;

  const postSync = (): void => {
    const ch = activeChannel;
    if (!ch) return;
    try {
      ch.postMessage({ type: "sync", at: now() });
    } catch {
      // ignore closed/unavailable channel errors
    }
  };

  const dispatchOsNotification = (alert: NotificationAlert): boolean => {
    const support = getSupport();
    const NotifCtor = resolveNotificationCtor();
    if (!support.supported || support.permission !== "granted" || !NotifCtor) {
      return false;
    }

    const safeHref = sanitizeInternalHref(alert.href, "/");
    try {
      const notification = new NotifCtor(alert.title, {
        body: alert.body,
        data: { href: safeHref },
      });
      notification.onclick = () => {
        try {
          windowRef?.focus?.();
        } catch {
          // ignore window focus errors
        }
        try {
          notification.close?.();
        } catch {
          // ignore close errors
        }
        if (navigateHandler && isSafeInternalHref(safeHref)) {
          navigateHandler(safeHref);
        }
      };
      return true;
    } catch {
      constructorUnsupported = true;
      notifySubscribers();
      return false;
    }
  };

  const withStateLock = async <T>(fn: () => Promise<T> | T): Promise<T> => {
    const locks = resolveLocks();
    if (!locks || typeof locks.request !== "function") {
      throw new Error("Web Locks API is unavailable");
    }
    return await locks.request(NOTIF_STATE_LOCK_NAME, fn);
  };

  const withPollThenStateLock = async <T>(fn: () => Promise<T> | T): Promise<T> => {
    const locks = resolveLocks();
    if (!locks || typeof locks.request !== "function") {
      throw new Error("Web Locks API is unavailable");
    }
    return await locks.request(NOTIF_POLL_LOCK_NAME, async () => {
      return await locks.request(NOTIF_STATE_LOCK_NAME, fn);
    });
  };

  const ingestSnapshot = async (
    endpoint: NotificationEndpoint,
    payload: unknown,
    requestStartedAtMs: number,
    leaseCheck?: IngestLeaseCheck,
  ): Promise<IngestResult> => {
    const preSupport = getSupport();
    if (!preSupport.supported || preSupport.permission !== "granted") {
      return rejectResult(
        readState(),
        preSupport.supported ? "permission_not_granted" : (preSupport.reason ?? "unsupported"),
      );
    }

    try {
      return await withStateLock(() => {
        const nowMs = now();
        const prefs = readPrefs();
        const state = readState();

        if (leaseCheck && !isPollLeaseActive(state, endpoint, leaseCheck.ownerToken, nowMs)) {
          return rejectResult(state, "expired_or_replaced_lease");
        }

        const meta: SnapshotIngestMeta = {
          requestStartedAtMs,
          nowMs,
          capturedMasterGeneration: leaseCheck?.capturedMasterGeneration,
          capturedListGeneration: leaseCheck?.capturedListGeneration,
        };

        let result: IngestResult;
        if (endpoint === "radar") {
          if (typeof envOverrides.resolvePublication !== "function") {
            return rejectResult(state, "missing_resolve_publication");
          }
          result = ingestRadarSnapshot(state, prefs, payload, meta, {
            resolvePublication: envOverrides.resolvePublication,
          });
        } else if (endpoint === "watchlist") {
          result = ingestWatchlistSnapshot(state, prefs, payload, meta);
        } else {
          if (typeof envOverrides.buildPbuEpisodeHref !== "function") {
            return rejectResult(state, "missing_build_pbu_episode_href");
          }
          result = ingestPbuSnapshot(state, prefs, payload, meta, {
            buildPbuEpisodeHref: envOverrides.buildPbuEpisodeHref,
          });
        }

        if (result.nextState !== state) {
          if (!writeState(result.nextState)) {
            return rejectResult(state, "state_persist_failed");
          }
        }

        for (const alert of result.alerts) {
          if (!dispatchOsNotification(alert)) {
            break;
          }
        }

        return result;
      });
    } catch {
      return rejectResult(readState(), "lock_failed");
    }
  };

  const pollEndpoint = async (
    endpoint: NotificationEndpoint,
    forceImmediateForUnbaselined: boolean,
  ): Promise<void> => {
    const preSupport = getSupport();
    const fetchImpl = resolveFetch();
    if (!preSupport.supported || preSupport.permission !== "granted" || !fetchImpl) {
      return;
    }

    let claimedToken: string | null = null;
    let capturedMasterGeneration = 0;
    let capturedListGeneration = 0;

    try {
      await withPollThenStateLock(() => {
        const nowMs = now();
        const prefs = readPrefs();
        const state = readState();
        const required = requiredEndpointsForPrefs(prefs);
        if (!required.includes(endpoint)) {
          return;
        }
        const activeLease = state.leases[endpoint];
        if (activeLease !== null && activeLease.expiresAtMs > nowMs) {
          return;
        }
        if (shouldSkipFallbackPoll(state, endpoint, nowMs)) {
          const canBypassFresh =
            forceImmediateForUnbaselined && isEndpointUnbaselined(state, prefs, endpoint);
          if (!canBypassFresh) {
            return;
          }
        }

        const ownerToken = randomId();
        capturedMasterGeneration = state.masterGeneration;
        capturedListGeneration = state.listGeneration[endpoint];
        const claimed = claimPollLease(state, endpoint, ownerToken, nowMs);
        if (claimed !== state && writeState(claimed)) {
          claimedToken = ownerToken;
        }
      });
    } catch {
      return;
    }

    if (!claimedToken) {
      return;
    }

    const ownerToken = claimedToken;
    const url = fallbackUrlForEndpoint(endpoint);
    const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
    const abortTimer = controller
      ? scheduleTimeout(() => {
          controller.abort();
        }, FETCH_ABORT_MS)
      : null;

    try {
      const requestStartedAtMs = now();
      const res = await fetchImpl(url, {
        cache: "no-store",
        credentials: "same-origin",
        signal: controller ? controller.signal : undefined,
      });
      if (!res || !res.ok) {
        return;
      }
      const payload: unknown = await res.json();
      await ingestSnapshot(endpoint, payload, requestStartedAtMs, {
        ownerToken,
        capturedMasterGeneration,
        capturedListGeneration,
      });
    } catch {
      // Ignore network, JSON, and abort errors in best-effort fallback polling
    } finally {
      if (abortTimer !== null) {
        clearScheduledTimeout(abortTimer);
      }
      try {
        await withPollThenStateLock(() => {
          const current = readState();
          const released = releasePollLease(current, endpoint, ownerToken);
          if (released !== current) {
            writeState(released);
          }
        });
      } catch {
        // Ignore cleanup failures
      }
    }
  };

  const runFallbackTick = async (forceImmediateForUnbaselined = false): Promise<void> => {
    const support = getSupport();
    if (!support.supported || support.permission !== "granted") {
      return;
    }
    const prefs = readPrefs();
    if (!prefs.enabled) {
      return;
    }
    const required = requiredEndpointsForPrefs(prefs);
    if (required.length === 0) {
      return;
    }
    await Promise.all(
      required.map((endpoint) => pollEndpoint(endpoint, forceImmediateForUnbaselined)),
    );
  };

  const enableWithPermission = async (): Promise<EnableNotificationsResult> => {
    const initialSupport = getSupport();
    const NotifCtor = resolveNotificationCtor();
    if (!initialSupport.supported || !NotifCtor) {
      return {
        ok: false,
        permission: initialSupport.permission,
        support: initialSupport,
      };
    }

    // Call requestPermission() synchronously in the user gesture before awaiting any lock.
    let permission: NotificationPermission | "unsupported" = initialSupport.permission;
    if (typeof NotifCtor.requestPermission === "function") {
      try {
        permission = await NotifCtor.requestPermission();
      } catch {
        const nextSupport = getSupport();
        notifySubscribers();
        return {
          ok: false,
          permission: nextSupport.permission,
          support: nextSupport,
        };
      }
    }

    if (permission !== "granted") {
      notifySubscribers();
      return {
        ok: false,
        permission,
        support: getSupport(),
      };
    }

    try {
      await withStateLock(() => {
        const nowMs = now();
        const curPrefs = readPrefs();
        const curState = readState();
        const nextPrefs: NotificationPrefs = {
          ...curPrefs,
          enabled: true,
        };
        const nextState = applyMasterToggle(curState, nextPrefs, true, nowMs);
        writePrefs(nextPrefs);
        writeState(nextState);
      });
    } catch {
      const nextSupport = getSupport();
      notifySubscribers();
      return { ok: false, permission, support: nextSupport };
    }

    postSync();
    notifySubscribers();

    const confirmed = dispatchOsNotification({
      id: `confirm:${now()}`,
      feed: "radar",
      eventType: "added",
      title: "Atlas Notifications Enabled",
      body: "Desktop alerts are active for Radar, Auto-Watchlist, and PBU Shadow Shorts.",
      href: "/",
      symbols: [],
    });
    if (!confirmed) {
      try {
        await withStateLock(() => {
          const curPrefs = readPrefs();
          const curState = readState();
          const revertedPrefs: NotificationPrefs = {
            ...curPrefs,
            enabled: false,
          };
          const revertedState = applyMasterToggle(curState, revertedPrefs, false, now());
          writePrefs(revertedPrefs);
          writeState(revertedState);
        });
      } catch {
        // ignore revert lock failures
      }
      postSync();
      notifySubscribers();
      return {
        ok: false,
        permission,
        support: getSupport(),
      };
    }

    await runFallbackTick(true);
    return {
      ok: true,
      permission,
      support: getSupport(),
    };
  };

  const setMasterEnabled = async (enabled: boolean): Promise<NotificationPrefs> => {
    const support = getSupport();
    if (!support.supported || (enabled && support.permission !== "granted")) {
      return readPrefs();
    }

    let nextPrefs = readPrefs();
    try {
      await withStateLock(() => {
        const nowMs = now();
        const curPrefs = readPrefs();
        const curState = readState();
        nextPrefs = { ...curPrefs, enabled: Boolean(enabled) };
        const nextState = applyMasterToggle(curState, nextPrefs, Boolean(enabled), nowMs);
        writePrefs(nextPrefs);
        writeState(nextState);
      });
    } catch {
      return readPrefs();
    }

    postSync();
    notifySubscribers();

    if (Boolean(enabled) && getSupport().supported && getSupport().permission === "granted") {
      await runFallbackTick(true);
    }
    return nextPrefs;
  };

  const setListEnabled = async (
    list: NotificationEndpoint,
    enabled: boolean,
  ): Promise<NotificationPrefs> => {
    const support = getSupport();
    if (!support.supported) {
      return readPrefs();
    }

    let nextPrefs = readPrefs();
    try {
      await withStateLock(() => {
        const nowMs = now();
        const curPrefs = readPrefs();
        const curState = readState();
        nextPrefs = {
          ...curPrefs,
          lists: {
            ...curPrefs.lists,
            [list]: Boolean(enabled),
          },
        };
        const nextState = applyListToggle(curState, nextPrefs, list, Boolean(enabled), nowMs);
        writePrefs(nextPrefs);
        writeState(nextState);
      });
    } catch {
      return readPrefs();
    }

    postSync();
    notifySubscribers();

    if (
      Boolean(enabled) &&
      nextPrefs.enabled &&
      getSupport().supported &&
      getSupport().permission === "granted"
    ) {
      await runFallbackTick(true);
    }
    return nextPrefs;
  };

  const setEventEnabled = async (
    eventType: NotificationEventType,
    enabled: boolean,
  ): Promise<NotificationPrefs> => {
    const support = getSupport();
    if (!support.supported) {
      return readPrefs();
    }

    let nextPrefs = readPrefs();
    try {
      await withStateLock(() => {
        const curPrefs = readPrefs();
        nextPrefs = {
          ...curPrefs,
          events: {
            ...curPrefs.events,
            [eventType]: Boolean(enabled),
          },
        };
        writePrefs(nextPrefs);
      });
    } catch {
      return readPrefs();
    }

    postSync();
    notifySubscribers();
    return nextPrefs;
  };

  const sendTestAlert = async (): Promise<SendTestAlertResult> => {
    const support = getSupport();
    if (!support.supported || support.permission !== "granted") {
      return {
        ok: false,
        reason: support.reason ?? "permission_not_granted",
        support,
      };
    }

    const ok = dispatchOsNotification({
      id: `test:${now()}`,
      feed: "radar",
      eventType: "added",
      title: "Atlas Test Alert",
      body: "Desktop browser notifications are active.",
      href: "/",
      symbols: [],
    });

    const nextSupport = getSupport();
    return {
      ok,
      reason: ok ? undefined : (nextSupport.reason ?? "notification_failed"),
      support: nextSupport,
    };
  };

  const subscribe = (listener: (snapshot: NotificationRuntimeSnapshot) => void): (() => void) => {
    listeners.add(listener);
    return () => {
      listeners.delete(listener);
    };
  };

  const stop = (): void => {
    if (activeCleanup) {
      activeCleanup();
      activeCleanup = null;
    }
  };

  const start = (onNavigate: (href: string) => void): (() => void) => {
    stop();
    navigateHandler = onNavigate;

    let lastSupportKey = JSON.stringify(getSupport());

    const onSnapshotEvent = (event: unknown): void => {
      const detail = (event as { detail?: unknown } | null)?.detail;
      if (!detail || typeof detail !== "object") return;
      const d = detail as {
        endpoint?: unknown;
        payload?: unknown;
        requestStartedAtMs?: unknown;
      };
      if (d.endpoint !== "radar" && d.endpoint !== "watchlist" && d.endpoint !== "pbu") {
        return;
      }
      if (typeof d.requestStartedAtMs !== "number" || !Number.isFinite(d.requestStartedAtMs)) {
        return;
      }
      void ingestSnapshot(d.endpoint, d.payload, d.requestStartedAtMs);
    };

    const onStorageEvent = (event: unknown): void => {
      const key = (event as { key?: string | null } | null)?.key;
      if (
        key === undefined ||
        key === null ||
        key === NOTIF_PREFS_STORAGE_KEY ||
        key === NOTIF_STATE_STORAGE_KEY
      ) {
        notifySubscribers();
      }
    };

    const onPermissionCheck = (): void => {
      const nextKey = JSON.stringify(getSupport());
      if (nextKey !== lastSupportKey) {
        lastSupportKey = nextKey;
        notifySubscribers();
      }
    };

    const onChannelMessage = (): void => {
      notifySubscribers();
    };

    let ownedChannel: BroadcastChannelLike | null = null;
    if (envOverrides.broadcastChannel !== undefined) {
      activeChannel = envOverrides.broadcastChannel;
    } else {
      const Ctor =
        envOverrides.BroadcastChannelCtor !== undefined
          ? envOverrides.BroadcastChannelCtor
          : typeof BroadcastChannel === "function"
            ? (BroadcastChannel as unknown as new (name: string) => BroadcastChannelLike)
            : null;
      if (Ctor) {
        try {
          ownedChannel = new Ctor(NOTIF_BROADCAST_CHANNEL);
          activeChannel = ownedChannel;
        } catch {
          activeChannel = null;
        }
      } else {
        activeChannel = null;
      }
    }

    if (activeChannel) {
      if (typeof activeChannel.addEventListener === "function") {
        activeChannel.addEventListener("message", onChannelMessage);
      } else {
        activeChannel.onmessage = onChannelMessage;
      }
    }

    windowRef?.addEventListener?.(SNAPSHOT_EVENT_NAME, onSnapshotEvent);
    windowRef?.addEventListener?.("storage", onStorageEvent);
    windowRef?.addEventListener?.("focus", onPermissionCheck);
    if (documentRef?.addEventListener) {
      documentRef.addEventListener("visibilitychange", onPermissionCheck);
    } else {
      windowRef?.addEventListener?.("visibilitychange", onPermissionCheck);
    }

    const intervalId = scheduleInterval(() => {
      void runFallbackTick(false);
    }, FALLBACK_TICK_INTERVAL_MS);

    const cleanup = (): void => {
      clearScheduledInterval(intervalId);
      windowRef?.removeEventListener?.(SNAPSHOT_EVENT_NAME, onSnapshotEvent);
      windowRef?.removeEventListener?.("storage", onStorageEvent);
      windowRef?.removeEventListener?.("focus", onPermissionCheck);
      if (documentRef?.removeEventListener) {
        documentRef.removeEventListener("visibilitychange", onPermissionCheck);
      } else {
        windowRef?.removeEventListener?.("visibilitychange", onPermissionCheck);
      }
      if (activeChannel) {
        if (typeof activeChannel.removeEventListener === "function") {
          activeChannel.removeEventListener("message", onChannelMessage);
        } else if (activeChannel.onmessage === onChannelMessage) {
          activeChannel.onmessage = null;
        }
      }
      if (ownedChannel) {
        try {
          ownedChannel.close?.();
        } catch {
          // ignore close errors
        }
        if (activeChannel === ownedChannel) {
          activeChannel = null;
        }
      }
      if (activeCleanup === cleanup) {
        activeCleanup = null;
      }
    };

    activeCleanup = cleanup;
    return cleanup;
  };

  return {
    getPrefs,
    getSupport,
    subscribe,
    enableWithPermission,
    setMasterEnabled,
    setListEnabled,
    setEventEnabled,
    sendTestAlert,
    ingestSnapshot,
    runFallbackTick,
    start,
    stop,
  };
}
