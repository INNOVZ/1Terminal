export interface RadarQuote {
  price: string | number;
  bid?: string | number;
  ask?: string | number;
  observed_at: string;
  source?: string;
}
export interface RadarSignal {
  version: number;
  episode_id: string;
  published_at: string;
  scan_id?: string | null;
  route?: string | null;
  price: string | null;
  quote_observed_at: string | null;
}

export const DIRECT_LONG_ASK_FRICTION_RATE = 0.0024; // 24 bps round-trip modeled friction

export interface DirectLongAskPayoffT1 {
  ask: number;
  stop: number;
  t1: number;
  netRrT1: number;
  grossRewardPct: number;
  grossRiskPct: number;
  tier: "thin" | "tight" | "healthy";
  observedAt: string;
}

export function timestamp(value?: string | null): number | null {
  // Require an explicit timezone; never silently interpret local timestamps as UTC.
  if (!value || !/(Z|[+-]\d\d:\d\d)$/.test(value)) return null;
  const n = Date.parse(value);
  return Number.isFinite(n) ? n : null;
}

export function radarInsights(
  opportunity: {
    direction: string; radar_signal?: RadarSignal; radar_quote?: RadarQuote | null;
    radar_triggered_at?: string; radar_trigger_basis?: string;
    radar_trigger_entry?: string; radar_trigger_stop?: string;
  },
  liveQuote: RadarQuote | undefined,
  now: number,
) {
  const sign = opportunity.direction.toLowerCase() === "short" ? -1 : 1;
  const quote = [opportunity.radar_quote, liveQuote]
    .filter((q): q is RadarQuote => !!q && timestamp(q.observed_at) !== null
      && Number.isFinite(Number(q.price)) && Number(q.price) > 0)
    .sort((a, b) => timestamp(b.observed_at)! - timestamp(a.observed_at)!)[0];
  const observed = timestamp(quote?.observed_at);
  const fresh = observed !== null && now - observed >= -5000 && now - observed <= 60000;
  const price = quote ? Number(quote.price) : null;
  const signal = opportunity.radar_signal;
  const published = timestamp(signal?.published_at);
  const baselineTime = timestamp(signal?.quote_observed_at);
  const baseline = Number(signal?.price);
  const validSignal = signal?.version === 1 && published !== null && published <= now
    && baselineTime !== null && baselineTime <= now + 5000
    && published - baselineTime >= -5000 && published - baselineTime <= 60000
    && Number.isFinite(baseline) && baseline > 0;
  const signalChange = fresh && price !== null && validSignal && observed! >= baselineTime!
    ? (price / baseline - 1) * 100 : null;
  const triggered = timestamp(opportunity.radar_triggered_at);
  const entry = Number(opportunity.radar_trigger_entry);
  const stop = Number(opportunity.radar_trigger_stop);
  const validTrigger = triggered !== null && triggered <= now
    && ["breakout", "retest"].includes(opportunity.radar_trigger_basis || "")
    && Number.isFinite(entry) && entry > 0 && Number.isFinite(stop) && stop > 0
    && sign * (entry - stop) > 0;
  const triggerChange = fresh && price !== null && validTrigger && observed! >= triggered!
    ? sign * (price / entry - 1) * 100 : null;
  return { quote, fresh, price, signalChange, directionalChange: signalChange === null ? null : sign * signalChange,
    validTrigger, triggerChange, entry, stop, triggered,
    riskMultiple: triggerChange === null || price === null ? null : sign * (price - entry) / Math.abs(entry - stop) };
}

/** The server quote adapter uses the same bid/ask midpoint, never last-trade price. */
export function bookQuote(bid: unknown, ask: unknown, time: unknown, now: number): RadarQuote | null {
  const b = Number(bid), a = Number(ask);
  if (!Number.isFinite(b) || !Number.isFinite(a) || b <= 0 || a < b
    || typeof time !== "number" || !Number.isFinite(time) || now - time < -5000 || now - time > 60000) return null;
  return { price: (b + a) / 2, bid: b, ask: a, observed_at: new Date(time).toISOString(), source: "binance_usdm_bid_ask_midpoint" };
}

/** Missing exchange time is unknown; browser receipt time cannot manufacture freshness. */
export function bookEventQuote(event: { b?: unknown; a?: unknown; E?: unknown; T?: unknown }, now: number): RadarQuote | null {
  return bookQuote(event.b, event.a, event.E ?? event.T, now);
}

/**
 * Display-only T1 net reward-to-risk at current live ask (24 bps friction) for Direct Core Long Radar cards.
 * Never alters admission, ranking, or 5/5 Radar gates.
 *
 * Requires positive Direct Core provenance (version-1 radar_signal with non-scout scan_id and non-scout route),
 * excludes G2 graduations / Scout / requalification promotions, requires a complete non-future book
 * (both bid and ask present, 0 <= now - observed <= 60s, bid > 0, ask >= bid), and suppresses output
 * whenever the live exit bid is at or below the active stop.
 */
export function directLongAskPayoffT1(
  opportunity: {
    direction: string;
    suggested_stop?: string | number | null;
    suggested_targets?: (string | number)[] | null;
    radar_trigger_stop?: string | number | null;
    radar_status_label?: string | null;
    origin_scan_id?: string | null;
    radar_signal?: RadarSignal | null;
    radar_quote?: RadarQuote | null;
    coil_graduation_evidence?: { verified?: boolean } | null;
    coil_trigger_evidence?: Record<string, unknown> | null;
    requalification_evidence?: Record<string, unknown> | null;
  },
  liveQuote: RadarQuote | undefined,
  now: number,
): DirectLongAskPayoffT1 | null {
  if (opportunity.direction.toLowerCase() !== "long") return null;
  if (opportunity.coil_graduation_evidence?.verified === true) return null;
  if (opportunity.coil_trigger_evidence != null) return null;
  if (opportunity.requalification_evidence != null) return null;
  if (opportunity.radar_status_label === "KINETIC BREAKOUT") return null;
  if (
    typeof opportunity.origin_scan_id === "string" &&
    opportunity.origin_scan_id.trim().toLowerCase().startsWith("scout-")
  ) {
    return null;
  }

  // Positive Direct Core provenance: require version-1 radar_signal from a non-scout scan_id
  const signal = opportunity.radar_signal;
  if (!signal || signal.version !== 1) return null;
  const signalScanId = typeof signal.scan_id === "string" ? signal.scan_id.trim() : "";
  if (!signalScanId || signalScanId.toLowerCase().startsWith("scout-")) return null;
  if (typeof signal.route === "string" && signal.route.trim().length > 0 && signal.route !== "direct_core") {
    return null;
  }

  const stop = Number(opportunity.suggested_stop);
  const t1 = Number(opportunity.suggested_targets?.[0]);
  if (!Number.isFinite(stop) || stop <= 0 || !Number.isFinite(t1) || t1 <= 0) return null;
  const triggerStop = Number(opportunity.radar_trigger_stop);
  const effectiveStop =
    Number.isFinite(triggerStop) && triggerStop > 0 ? Math.max(stop, triggerStop) : stop;

  const freshCompleteBook = [opportunity.radar_quote, liveQuote]
    .filter((q): q is RadarQuote => {
      if (!q) return false;
      const observed = timestamp(q.observed_at);
      if (observed === null || now - observed < 0 || now - observed > 60000) return false;
      if (q.bid === undefined || q.bid === null || q.bid === "") return false;
      if (q.ask === undefined || q.ask === null || q.ask === "") return false;
      const bid = Number(q.bid);
      const ask = Number(q.ask);
      if (!Number.isFinite(bid) || !Number.isFinite(ask) || bid <= 0 || ask < bid) return false;
      return true;
    })
    .sort((a, b) => timestamp(b.observed_at)! - timestamp(a.observed_at)!)[0];

  if (!freshCompleteBook) return null;
  const bid = Number(freshCompleteBook.bid);
  const ask = Number(freshCompleteBook.ask);
  // Stop-breach guard: for a Long exit, bid <= stop (which also catches midpoint <= stop and ask <= stop)
  if (bid <= effectiveStop || ask <= effectiveStop) return null;

  const grossReward = (t1 - ask) / ask;
  const grossRisk = (ask - stop) / ask;
  const netReward = grossReward - DIRECT_LONG_ASK_FRICTION_RATE;
  const netRisk = grossRisk + DIRECT_LONG_ASK_FRICTION_RATE;
  if (!(netRisk > 0)) return null;

  const netRrT1 = Math.round((netReward / netRisk) * 100) / 100;
  const tier: "thin" | "tight" | "healthy" =
    netRrT1 < 0.75 ? "thin" : netRrT1 < 1.0 ? "tight" : "healthy";

  return {
    ask,
    stop,
    t1,
    netRrT1,
    grossRewardPct: grossReward * 100,
    grossRiskPct: grossRisk * 100,
    tier,
    observedAt: freshCompleteBook.observed_at,
  };
}
