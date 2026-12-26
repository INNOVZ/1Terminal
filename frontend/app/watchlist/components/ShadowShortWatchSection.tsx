"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import {
  Activity,
  ExternalLink,
  FlaskConical,
  RefreshCw,
  ShieldAlert,
  Timer,
  TrendingDown,
} from "lucide-react";
import { formatCandidatePrice } from "../../components/CandidateSidebar";

import { pbuEpisodeHref, type PbuShadowEpisode } from "../../lib/pbuEpisode";
import { emitCandidateSnapshot } from "../../lib/candidateNotificationRuntime";

export interface PbuStageCandidate {
  symbol: string;
  base_asset: string;
  stage: string;
  reason: string;
  last_price: number;
  peak_price: number;
  hours_since_peak: number;
  pre_peak_pump_pct: number;
  drawdown_from_peak_pct: number;
  range_48h_pct: number;
  quote_volume_24h: number;
  rsi_1h: number | null;
  volume_decay_ratio: number | null;
  rel_ret_6h_vs_btc: number | null;
  below_ema80: boolean | null;
  conviction_tier: string | null;
}

interface PbuOverlaySummary {
  measured_count: number;
  positive_resolved: number;
  breakeven_resolved: number;
  positive_rate_pct: number | null;
  mean_r: number | null;
  cumulative_r: number;
  profit_factor: number | null;
}

interface PbuTierSummary {
  active_count: number;
  resolved_count: number;
  measured_count: number;
  positive_resolved: number;
  positive_rate_pct: number | null;
  total_realized_r?: number;
  cumulative_realized_r?: number;
  mean_realized_r: number | null;
  profit_factor?: number | null;
  be_075r?: PbuOverlaySummary;
  partial50_t1_be?: PbuOverlaySummary;
  partial33_t1_075r_be?: PbuOverlaySummary;
}

interface PbuGraduationReadiness {
  cohort: string;
  criteria: string;
  min_required_measured: number;
  min_positive_rate_pct: number;
  min_profit_factor: number;
  measured_count: number;
  remaining_for_sample: number;
  paired_measured_count?: number;
  remaining_for_paired_sample?: number;
  baseline_eligible?: boolean;
  exit_comparison_ready?: boolean;
  baseline_positive_rate_pct: number | null;
  baseline_profit_factor: number | null;
  be_075r_profit_factor: number | null;
  partial50_t1_be_positive_rate_pct: number | null;
  partial50_t1_be_profit_factor: number | null;
  partial33_t1_075r_be_positive_rate_pct?: number | null;
  partial33_t1_075r_be_profit_factor?: number | null;
  ready_for_dedicated_radar_arm: boolean;
  status: string;
}

interface PbuSummary extends PbuTierSummary {
  target_reached: number;
  stop_breached: number;
  expired_24h: number;
  invalidated: number;
  be_total_r?: number | null;
  by_tier?: Record<string, PbuTierSummary>;
  by_quality?: Record<string, PbuTierSummary>;
  graduation_readiness?: PbuGraduationReadiness;
}

interface PbuLatestCycle {
  cycle_id?: string;
  evaluated_at?: string;
  status?: string;
  btc_ret_6h_pct?: number | null;
  market_breadth_24h_pct?: number | null;
  active_count?: number;
  enrolled_count?: number;
  staging_count?: number;
  early_watch_count?: number;
  rejection_counts?: Record<string, number>;
}

interface PbuWatchPayload {
  enabled: boolean;
  shadow_only: boolean;
  live_radar_unaffected: boolean;
  policy_version: string;
  latest_cycle: PbuLatestCycle | null;
  summary: PbuSummary;
  summary_all_versions?: PbuSummary;
  early_watch: PbuStageCandidate[];
  staging: PbuStageCandidate[];
  active: PbuShadowEpisode[];
  resolved: PbuShadowEpisode[];
}

function formatTrack(track: string): string {
  if (track === "pre_loser_trend_break") return "Pre-Loser Break";
  if (track === "fast_blowoff_failure") return "Fast Blow-Off";
  if (track === "htf_downtrend_failed_retest") return "HTF Failed Retest";
  return track.replace(/_/g, " ");
}

function formatReason(reason: string): string {
  const labels: Record<string, string> = {
    oversold_awaiting_bounce: "Oversold (RSI<30) · awaiting bounce",
    awaiting_ordered_ema20_retest: "Awaiting green EMA20 bounce -> red",
    early_watch_above_htf_trend: "Above HTF trend / EMA20>EMA50",
    broad_market_rally_guard: "Blocked by rally breadth guard",
    market_breadth_unavailable: "Breadth unavailable",
    btc_above_1h_ema20_headwind: "BTC >= 1H EMA20 headwind",
    btc_1h_ema20_unavailable: "BTC 1H EMA20 unavailable",
    mtf_rsi_gate_failed: "Blocked by 1W/1D MTF RSI gate",
    mtf_rsi_unavailable: "1W/1D MTF RSI unavailable",
    pre_loser_macd_1h_not_falling: "Awaiting 1H MACD rollover",
    volume_not_decayed_above_060: "Volume not decayed (>0.60x)",
  };
  return labels[reason] ?? reason.replace(/_/g, " ");
}

function formatRemaining(expiresIso: string, nowMs: number): string {
  const exp = Date.parse(expiresIso);
  if (!Number.isFinite(exp)) return "—";
  const diffSec = Math.max(0, Math.floor((exp - nowMs) / 1000));
  const hrs = Math.floor(diffSec / 3600);
  const mins = Math.floor((diffSec % 3600) / 60);
  return `${hrs}h ${mins}m left`;
}

function formatUsdCompact(val: number): string {
  if (!Number.isFinite(val)) return "—";
  if (val >= 1e9) return `$${(val / 1e9).toFixed(2)}B`;
  if (val >= 1e6) return `$${(val / 1e6).toFixed(1)}M`;
  return `$${Math.round(val).toLocaleString()}`;
}

export default function ShadowShortWatchSection() {
  const [data, setData] = useState<PbuWatchPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [subTab, setSubTab] = useState<"staging" | "early_watch" | "resolved">("staging");
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  const fetchPbu = useCallback(async (showSpinner = false) => {
    if (showSpinner) setLoading(true);
    try {
      const requestStartedAtMs = Date.now();
      const res = await fetch("/api/screener/pbu-watch", { cache: "no-store" });
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`);
      }
      const payload = (await res.json()) as PbuWatchPayload;
      emitCandidateSnapshot("pbu", payload, requestStartedAtMs);
      setData(payload);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load PBU shadow watch");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    const init = setTimeout(() => {
      void fetchPbu(false);
    }, 0);
    const poll = setInterval(() => {
      void fetchPbu(false);
    }, 60000);
    const clock = setInterval(() => setNowMs(Date.now()), 30000);
    return () => {
      clearTimeout(init);
      clearInterval(poll);
      clearInterval(clock);
    };
  }, [fetchPbu]);

  const active = useMemo(() => data?.active ?? [], [data]);
  const staging = useMemo(() => data?.staging ?? [], [data]);
  const earlyWatch = useMemo(() => data?.early_watch ?? [], [data]);
  const resolved = useMemo(() => data?.resolved ?? [], [data]);
  const stats = data?.summary;
  const tierA = stats?.by_tier?.tier_a;
  const tierB = stats?.by_tier?.tier_b;
  const tierABlowoff = stats?.by_quality?.tier_a_blowoff;
  const grad = stats?.graduation_readiness;
  const latest = data?.latest_cycle;

  const avgActiveRet = useMemo(() => {
    if (active.length === 0) return null;
    const sum = active.reduce((acc, ep) => acc + Number(ep.current_return_pct || 0), 0);
    return sum / active.length;
  }, [active]);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "18px" }}>
      {/* Isolation & Live Cycle Banner */}
      <div
        style={{
          padding: "14px 16px",
          borderRadius: "12px",
          background:
            "linear-gradient(135deg, rgba(139, 92, 246, 0.14), rgba(239, 68, 68, 0.08))",
          border: "1px solid rgba(167, 139, 250, 0.35)",
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          flexWrap: "wrap",
          gap: "12px",
        }}
      >
        <div style={{ display: "flex", flexDirection: "column", gap: "4px" }}>
          <div style={{ display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
            <FlaskConical size={16} style={{ color: "#c4b5fd" }} />
            <span
              style={{
                fontSize: "12.5px",
                fontWeight: 800,
                letterSpacing: "0.04em",
                color: "#e9d5ff",
              }}
            >
              SHADOW SHORT WATCH (PBU) · RESEARCH ONLY
            </span>
            <span
              style={{
                fontSize: "10px",
                fontWeight: 800,
                padding: "2px 7px",
                borderRadius: "999px",
                background: data?.enabled ? "rgba(16, 185, 129, 0.16)" : "rgba(239, 68, 68, 0.16)",
                color: data?.enabled ? "#34d399" : "#f87171",
                border: `1px solid ${data?.enabled ? "rgba(16, 185, 129, 0.35)" : "rgba(239, 68, 68, 0.35)"}`,
              }}
            >
              {data?.enabled ? "SHADOW ACTIVE" : "SHADOW DISABLED"}
            </span>
            <span
              style={{
                fontSize: "10px",
                fontWeight: 700,
                padding: "2px 7px",
                borderRadius: "999px",
                background: "rgba(255, 255, 255, 0.06)",
                color: "var(--text-secondary)",
              }}
            >
              Shadow strategy
            </span>
          </div>
          <Link href="/?shorts=1" className="short-candidate-link">
            Open Shorts workspace
          </Link>
          <div style={{ fontSize: "11.5px", color: "var(--text-secondary)", display: "flex", gap: "14px", flexWrap: "wrap" }}>
            <span>Policy: <strong>{data?.policy_version ?? "—"}</strong></span>
            <span>
              BTC 6h:{" "}
              <strong
                style={{
                  color:
                    latest?.btc_ret_6h_pct == null
                      ? "var(--text-secondary)"
                      : latest.btc_ret_6h_pct <= 0
                      ? "#f87171"
                      : "#34d399",
                }}
              >
                {latest?.btc_ret_6h_pct != null
                  ? `${latest.btc_ret_6h_pct >= 0 ? "+" : ""}${latest.btc_ret_6h_pct.toFixed(2)}%`
                  : "—"}
              </strong>
            </span>
            <span>
              24h Breadth:{" "}
              <strong>
                {latest?.market_breadth_24h_pct != null
                  ? `${latest.market_breadth_24h_pct.toFixed(1)}%`
                  : "—"}
              </strong>
            </span>
            {latest?.evaluated_at && (
              <span>
                Last cycle: {new Date(latest.evaluated_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
              </span>
            )}
          </div>
        </div>

        <button
          type="button"
          onClick={() => void fetchPbu(true)}
          disabled={loading}
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: "6px",
            padding: "7px 12px",
            borderRadius: "8px",
            border: "1px solid rgba(167, 139, 250, 0.4)",
            background: "rgba(139, 92, 246, 0.14)",
            color: "#e9d5ff",
            fontSize: "12px",
            fontWeight: 700,
            cursor: "pointer",
          }}
        >
          <RefreshCw size={13} style={{ animation: loading ? "spin 1s linear infinite" : undefined }} />
          Refresh
        </button>
      </div>

      {error && (
        <div
          style={{
            padding: "12px 14px",
            borderRadius: "10px",
            border: "1px solid rgba(239, 68, 68, 0.35)",
            background: "rgba(239, 68, 68, 0.08)",
            color: "#fca5a5",
            fontSize: "12.5px",
            display: "flex",
            alignItems: "center",
            gap: "8px",
          }}
        >
          <ShieldAlert size={15} />
          Could not load `/api/screener/pbu-watch`: {error}
        </div>
      )}

      {/* KPI Strip */}
      <div
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit, minmax(175px, 1fr))",
          gap: "12px",
        }}
      >
        <div style={{ padding: "14px", borderRadius: "10px", background: "rgba(255,255,255,0.03)", border: "1px solid var(--border-subtle)" }}>
          <div style={{ fontSize: "10.5px", color: "var(--text-muted)", fontWeight: 700, textTransform: "uppercase" }}>Active Shadow Shorts</div>
          <div style={{ fontSize: "24px", fontWeight: 800, color: "#f87171", marginTop: "4px" }}>{active.length}</div>
          <div style={{ fontSize: "11px", color: "var(--text-secondary)", marginTop: "2px" }}>
            Avg open return:{" "}
            <strong style={{ color: avgActiveRet != null && avgActiveRet >= 0 ? "#34d399" : "#f87171" }}>
              {avgActiveRet != null ? `${avgActiveRet >= 0 ? "+" : ""}${avgActiveRet.toFixed(2)}%` : "—"}
            </strong>
          </div>
        </div>

        <div style={{ padding: "14px", borderRadius: "10px", background: "rgba(255,255,255,0.03)", border: "1px solid var(--border-subtle)" }}>
          <div style={{ fontSize: "10.5px", color: "var(--text-muted)", fontWeight: 700, textTransform: "uppercase" }}>Watchlist Funnel</div>
          <div style={{ fontSize: "24px", fontWeight: 800, color: "#facc15", marginTop: "4px" }}>
            {staging.length} <span style={{ fontSize: "13px", color: "var(--text-muted)", fontWeight: 600 }}>staged</span>
          </div>
          <div style={{ fontSize: "11px", color: "var(--text-secondary)", marginTop: "2px" }}>
            +{earlyWatch.length} early watch gainers
          </div>
        </div>

        <div style={{ padding: "14px", borderRadius: "10px", background: "rgba(255,255,255,0.03)", border: "1px solid var(--border-subtle)" }}>
          <div style={{ fontSize: "10.5px", color: "var(--text-muted)", fontWeight: 700, textTransform: "uppercase" }}>Measured · Current Policy</div>
          <div style={{ fontSize: "24px", fontWeight: 800, color: "#e2e8f0", marginTop: "4px" }}>
            {stats?.positive_rate_pct != null ? `${stats.positive_rate_pct.toFixed(1)}%` : "Collecting"}
          </div>
          <div style={{ fontSize: "11px", color: "var(--text-secondary)", marginTop: "2px" }}>
            {stats?.positive_resolved ?? 0} positive / {stats?.measured_count ?? 0} measured
            {" · "}{Math.max(0, (stats?.resolved_count ?? 0) - (stats?.measured_count ?? 0))} unmeasured
          </div>
        </div>

        <div style={{ padding: "14px", borderRadius: "10px", background: "rgba(255,255,255,0.03)", border: "1px solid var(--border-subtle)" }}>
          <div style={{ fontSize: "10.5px", color: "var(--text-muted)", fontWeight: 700, textTransform: "uppercase" }}>Conviction Split</div>
          <div style={{ fontSize: "16px", fontWeight: 800, color: "#c4b5fd", marginTop: "6px" }}>
            TIER A: {tierA?.active_count ?? active.filter((e) => e.conviction_tier === "tier_a").length} active
          </div>
          <div style={{ fontSize: "11px", color: "var(--text-secondary)", marginTop: "4px" }}>
            TIER B: {tierB?.active_count ?? active.filter((e) => e.conviction_tier !== "tier_a").length} active ·{" "}
            {tierA?.positive_rate_pct != null ? `A WR ${tierA.positive_rate_pct.toFixed(0)}%` : "24h window live"}
          </div>
        </div>

        <div style={{ padding: "14px", borderRadius: "10px", background: "rgba(255,255,255,0.03)", border: "1px solid rgba(167, 139, 250, 0.25)" }}>
          <div style={{ fontSize: "10.5px", color: "var(--text-muted)", fontWeight: 700, textTransform: "uppercase" }}>
            Radar Arm Readiness
          </div>
          <div style={{ fontSize: "16px", fontWeight: 800, color: grad?.ready_for_dedicated_radar_arm ? "#34d399" : "#facc15", marginTop: "6px" }}>
            {grad
              ? `${grad.measured_count}/${grad.min_required_measured} base · ${grad.paired_measured_count ?? 0}/${grad.min_required_measured} paired`
              : "Collecting"}
          </div>
          <div style={{ fontSize: "11px", color: "var(--text-secondary)", marginTop: "4px" }}>
            {tierABlowoff?.profit_factor != null ? `Base PF ${tierABlowoff.profit_factor.toFixed(2)}` : "Base PF —"}
            {tierABlowoff?.be_075r?.profit_factor != null ? ` · BE ${tierABlowoff.be_075r.profit_factor.toFixed(2)}` : ""}
            {tierABlowoff?.partial33_t1_075r_be?.profit_factor != null ? ` · 33% ${tierABlowoff.partial33_t1_075r_be.profit_factor.toFixed(2)}` : ""}
            {tierABlowoff?.partial50_t1_be?.profit_factor != null ? ` · 50% ${tierABlowoff.partial50_t1_be.profit_factor.toFixed(2)}` : ""}
          </div>
        </div>
      </div>

      {/* Active Confirmed Shadow Shorts */}
      <div>
        <div style={{ display: "flex", alignItems: "center", gap: "8px", marginBottom: "10px" }}>
          <TrendingDown size={16} style={{ color: "#f87171" }} />
          <h2 style={{ margin: 0, fontSize: "15px", fontWeight: 800 }}>
            Active Confirmed Shadow Shorts ({active.length})
          </h2>
        </div>

        {loading && !data ? (
          <div style={{ padding: "24px", textAlign: "center", color: "var(--text-muted)", fontSize: "13px" }}>
            Loading shadow short episodes...
          </div>
        ) : active.length === 0 ? (
          <div
            style={{
              padding: "24px",
              borderRadius: "12px",
              border: "1px dashed var(--border-subtle)",
              color: "var(--text-muted)",
              textAlign: "center",
              fontSize: "13px",
            }}
          >
            No active confirmed PBU shadow shorts right now. Watchlist candidates waiting for an ordered EMA20 bounce rejection appear below.
          </div>
        ) : (
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(auto-fill, minmax(310px, 1fr))",
              gap: "12px",
            }}
          >
            {active.map((ep) => {
              const isPos = ep.current_return_pct >= 0;
              const isTierA = ep.conviction_tier === "tier_a";
              return (
                <div
                  key={ep.episode_id}
                  style={{
                    padding: "14px",
                    borderRadius: "12px",
                    background: "var(--bg-card)",
                    border: "1px solid var(--border-subtle)",
                    display: "flex",
                    flexDirection: "column",
                    gap: "10px",
                  }}
                >
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: "8px" }}>
                    <div>
                      <div style={{ display: "flex", alignItems: "center", gap: "6px", flexWrap: "wrap" }}>
                        <span style={{ fontSize: "15px", fontWeight: 800, color: "#fff" }}>{ep.symbol}</span>
                        <span
                          style={{
                            fontSize: "9.5px",
                            fontWeight: 800,
                            padding: "2px 6px",
                            borderRadius: "4px",
                            background: isTierA ? "rgba(239, 68, 68, 0.15)" : "rgba(148, 163, 184, 0.16)",
                            color: isTierA ? "var(--accent-crimson)" : "#cbd5e1",
                          }}
                        >
                          {isTierA ? "TIER A" : "TIER B"}
                        </span>
                        <span
                          style={{
                            fontSize: "9.5px",
                            fontWeight: 700,
                            padding: "2px 6px",
                            borderRadius: "4px",
                            background: "rgba(239, 68, 68, 0.14)",
                            color: "#fca5a5",
                          }}
                        >
                          {formatTrack(ep.track)}
                        </span>
                      </div>
                      <div style={{ fontSize: "11px", color: "var(--text-muted)", marginTop: "3px", display: "flex", alignItems: "center", gap: "8px" }}>
                        <span style={{ display: "inline-flex", alignItems: "center", gap: "3px" }}>
                          <Timer size={11} />
                          {formatRemaining(ep.expires_at, nowMs)}
                        </span>
                        {ep.prior_staging_cycles > 0 && (
                          <span>· Staged {ep.prior_staging_cycles}h</span>
                        )}
                      </div>
                    </div>

                    <div style={{ textAlign: "right" }}>
                      <div
                        style={{
                          fontSize: "16px",
                          fontWeight: 800,
                          fontFamily: "var(--font-mono)",
                          color: isPos ? "#34d399" : "#f87171",
                        }}
                      >
                        {isPos ? "+" : ""}
                        {ep.current_return_pct.toFixed(2)}%
                      </div>
                      <div style={{ fontSize: "10.5px", color: "var(--text-muted)", fontFamily: "var(--font-mono)" }}>
                        MFE +{ep.peak_mfe_pct.toFixed(1)}% / MAE {ep.worst_mae_pct.toFixed(1)}%
                      </div>
                    </div>
                  </div>

                  {/* Frozen Bracket Grid */}
                  <div
                    style={{
                      display: "grid",
                      gridTemplateColumns: "repeat(3, 1fr)",
                      gap: "8px",
                      padding: "8px 10px",
                      borderRadius: "8px",
                      background: "rgba(0, 0, 0, 0.25)",
                      fontFamily: "var(--font-mono)",
                      fontSize: "11px",
                    }}
                  >
                    <div>
                      <div style={{ fontSize: "9.5px", color: "var(--text-muted)" }}>ENTRY</div>
                      <div style={{ fontWeight: 700, color: "#e2e8f0" }}>{formatCandidatePrice(ep.entry_price)}</div>
                    </div>
                    <div>
                      <div style={{ fontSize: "9.5px", color: "var(--text-muted)" }}>TARGET (2R)</div>
                      <div style={{ fontWeight: 700, color: "#34d399" }}>{formatCandidatePrice(ep.target_price)}</div>
                    </div>
                    <div>
                      <div style={{ fontSize: "9.5px", color: "var(--text-muted)" }}>STOP (-{ep.risk_pct.toFixed(1)}%)</div>
                      <div style={{ fontWeight: 700, color: "#f87171" }}>{formatCandidatePrice(ep.stop_price)}</div>
                    </div>
                  </div>

                  {/* Telemetry Footer */}
                  <div
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "center",
                      fontSize: "11px",
                      color: "var(--text-secondary)",
                      gap: "8px",
                    }}
                  >
                    <div style={{ display: "flex", gap: "10px", flexWrap: "wrap" }}>
                      <span>Now: <strong style={{ fontFamily: "var(--font-mono)" }}>{formatCandidatePrice(ep.latest_price)}</strong></span>
                      {ep.rel_ret_6h_vs_btc != null && (
                        <span>6h vs BTC: <strong>{ep.rel_ret_6h_vs_btc >= 0 ? "+" : ""}{ep.rel_ret_6h_vs_btc.toFixed(1)}%</strong></span>
                      )}
                      {ep.be_stop_armed && (
                        <span style={{ color: "#38bdf8", fontWeight: 700 }}>BE Armed</span>
                      )}
                      {ep.partial_t1_armed && (
                        <span style={{ color: "#34d399", fontWeight: 700 }}>50% T1 Taken</span>
                      )}
                    </div>
                    <Link
                      href={pbuEpisodeHref(ep.episode_id)}
                      style={{
                        display: "inline-flex",
                        alignItems: "center",
                        gap: "4px",
                        color: "var(--accent-crimson)",
                        fontWeight: 700,
                        textDecoration: "none",
                        whiteSpace: "nowrap",
                      }}
                    >
                      Chart <ExternalLink size={11} />
                    </Link>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* Watchlist Staging / Early Watch / Resolved Sub-Tabs */}
      <div
        style={{
          borderRadius: "12px",
          border: "1px solid var(--border-subtle)",
          background: "rgba(255, 255, 255, 0.02)",
          overflow: "hidden",
        }}
      >
        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            padding: "10px 14px",
            borderBottom: "1px solid var(--border-subtle)",
            flexWrap: "wrap",
            gap: "8px",
          }}
        >
          <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
            <Activity size={14} style={{ color: "#facc15" }} />
            <span style={{ fontSize: "12.5px", fontWeight: 800 }}>Shadow Short Funnel &amp; History</span>
          </div>
          <div style={{ display: "inline-flex", gap: "6px" }}>
            {(
              [
                ["staging", `Exhaustion Staging (${staging.length})`],
                ["early_watch", `Early Watch (${earlyWatch.length})`],
                ["resolved", `Resolved (${resolved.length})`],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                onClick={() => setSubTab(key)}
                style={{
                  padding: "5px 10px",
                  borderRadius: "6px",
                  fontSize: "11px",
                  fontWeight: 700,
                  cursor: "pointer",
                  border: "1px solid var(--border-subtle)",
                  background: subTab === key ? "rgba(139, 92, 246, 0.2)" : "transparent",
                  color: subTab === key ? "#e9d5ff" : "var(--text-muted)",
                }}
              >
                {label}
              </button>
            ))}
          </div>
        </div>

        <div style={{ overflowX: "auto" }}>
          {subTab === "resolved" ? (
            resolved.length === 0 ? (
              <div style={{ padding: "22px", textAlign: "center", color: "var(--text-muted)", fontSize: "12px" }}>
                No resolved 24h PBU shadow episodes yet—active episodes resolve automatically at Target, Stop, or 24h horizon.
              </div>
            ) : (
              <table style={{ width: "100%", borderCollapse: "collapse", fontSize: "12px" }}>
                <thead>
                  <tr style={{ borderBottom: "1px solid var(--border-subtle)", color: "var(--text-muted)", textAlign: "left", fontSize: "10.5px" }}>
                    <th style={{ padding: "10px 14px" }}>Symbol</th>
                    <th style={{ padding: "10px 10px" }}>Tier / Track</th>
                    <th style={{ padding: "10px 10px" }}>Outcome</th>
                    <th style={{ padding: "10px 10px" }}>Realized R</th>
                    <th style={{ padding: "10px 10px" }}>BE Shadow R</th>
                    <th style={{ padding: "10px 10px" }}>33% @0.75R</th>
                    <th style={{ padding: "10px 10px" }}>50% T1+BE R</th>
                    <th style={{ padding: "10px 10px" }}>MFE / MAE</th>
                    <th style={{ padding: "10px 14px", textAlign: "right" }}>Chart</th>
                  </tr>
                </thead>
                <tbody>
                  {resolved.map((ep) => {
                    const rVal = ep.realized_r;
                    return (
                      <tr key={ep.episode_id} style={{ borderBottom: "1px solid rgba(255,255,255,0.04)" }}>
                        <td style={{ padding: "10px 14px", fontWeight: 800 }}>{ep.symbol}</td>
                        <td style={{ padding: "10px 10px", color: "var(--text-secondary)" }}>
                          {ep.conviction_tier.toUpperCase()} · {formatTrack(ep.track)}
                        </td>
                        <td style={{ padding: "10px 10px", fontWeight: 700 }}>{ep.state.toUpperCase()}</td>
                        <td
                          style={{
                            padding: "10px 10px",
                            fontFamily: "var(--font-mono)",
                            fontWeight: 700,
                            color: rVal == null ? "var(--text-muted)" : rVal > 0 ? "#34d399" : "#f87171",
                          }}
                        >
                          {rVal != null ? `${rVal > 0 ? "+" : ""}${rVal.toFixed(3)}R` : "Unmeasured"}
                        </td>
                        <td style={{ padding: "10px 10px", fontFamily: "var(--font-mono)", color: "var(--text-secondary)" }}>
                          {ep.be_simulated_r != null ? `${ep.be_simulated_r > 0 ? "+" : ""}${ep.be_simulated_r.toFixed(3)}R` : "—"}
                        </td>
                        <td
                          style={{
                            padding: "10px 10px",
                            fontFamily: "var(--font-mono)",
                            color:
                              ep.partial_t1_075r_be_simulated_r == null
                                ? "var(--text-muted)"
                                : ep.partial_t1_075r_be_simulated_r > 0
                                  ? "#34d399"
                                  : "#f87171",
                          }}
                        >
                          {ep.partial_t1_075r_be_simulated_r != null
                            ? `${ep.partial_t1_075r_be_simulated_r > 0 ? "+" : ""}${ep.partial_t1_075r_be_simulated_r.toFixed(3)}R`
                            : "—"}
                        </td>
                        <td
                          style={{
                            padding: "10px 10px",
                            fontFamily: "var(--font-mono)",
                            color:
                              ep.partial_t1_be_simulated_r == null
                                ? "var(--text-muted)"
                                : ep.partial_t1_be_simulated_r > 0
                                  ? "#34d399"
                                  : "#f87171",
                          }}
                        >
                          {ep.partial_t1_be_simulated_r != null
                            ? `${ep.partial_t1_be_simulated_r > 0 ? "+" : ""}${ep.partial_t1_be_simulated_r.toFixed(3)}R`
                            : "—"}
                        </td>
                        <td style={{ padding: "10px 10px", fontFamily: "var(--font-mono)", color: "var(--text-secondary)" }}>
                          +{ep.peak_mfe_pct.toFixed(1)}% / {ep.worst_mae_pct.toFixed(1)}%
                        </td>
                        <td style={{ padding: "10px 14px", textAlign: "right" }}>
                          <Link href={pbuEpisodeHref(ep.episode_id)} style={{ color: "#c4b5fd", textDecoration: "none", fontWeight: 700 }}>
                            Open
                          </Link>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )
          ) : (
            (() => {
              const rows = subTab === "staging" ? staging : earlyWatch;
              if (rows.length === 0) {
                return (
                  <div style={{ padding: "22px", textAlign: "center", color: "var(--text-muted)", fontSize: "12px" }}>
                    No symbols currently in {subTab === "staging" ? "Exhaustion Staging" : "Early Watch"}.
                  </div>
                );
              }
              return (
                <table style={{ width: "100%", borderCollapse: "collapse", fontSize: "12px" }}>
                  <thead>
                    <tr style={{ borderBottom: "1px solid var(--border-subtle)", color: "var(--text-muted)", textAlign: "left", fontSize: "10.5px" }}>
                      <th style={{ padding: "10px 14px" }}>Symbol</th>
                      <th style={{ padding: "10px 10px" }}>Price / 24h Vol</th>
                      <th style={{ padding: "10px 10px" }}>Pump / Drawdown</th>
                      <th style={{ padding: "10px 10px" }}>6h vs BTC</th>
                      <th style={{ padding: "10px 10px" }}>1H RSI / EMA80</th>
                      <th style={{ padding: "10px 10px" }}>Status / Waiting For</th>
                      <th style={{ padding: "10px 14px", textAlign: "right" }}>Chart</th>
                    </tr>
                  </thead>
                  <tbody>
                    {rows.map((c) => (
                      <tr key={c.symbol} style={{ borderBottom: "1px solid rgba(255,255,255,0.04)" }}>
                        <td style={{ padding: "10px 14px", fontWeight: 800, color: "#fff" }}>{c.symbol}</td>
                        <td style={{ padding: "10px 10px", fontFamily: "var(--font-mono)" }}>
                          {formatCandidatePrice(c.last_price)}{" "}
                          <span style={{ color: "var(--text-muted)", fontSize: "11px" }}>
                            ({formatUsdCompact(c.quote_volume_24h)})
                          </span>
                        </td>
                        <td style={{ padding: "10px 10px", fontFamily: "var(--font-mono)" }}>
                          +{c.pre_peak_pump_pct.toFixed(0)}% /{" "}
                          <span style={{ color: "#f87171" }}>{c.drawdown_from_peak_pct.toFixed(1)}%</span>
                        </td>
                        <td
                          style={{
                            padding: "10px 10px",
                            fontFamily: "var(--font-mono)",
                            color: c.rel_ret_6h_vs_btc != null && c.rel_ret_6h_vs_btc < 0 ? "#f87171" : "var(--text-secondary)",
                          }}
                        >
                          {c.rel_ret_6h_vs_btc != null
                            ? `${c.rel_ret_6h_vs_btc >= 0 ? "+" : ""}${c.rel_ret_6h_vs_btc.toFixed(1)}%`
                            : "—"}
                        </td>
                        <td style={{ padding: "10px 10px", fontFamily: "var(--font-mono)" }}>
                          {c.rsi_1h != null ? c.rsi_1h.toFixed(1) : "—"} ·{" "}
                          <span style={{ color: c.below_ema80 ? "#34d399" : "var(--text-muted)" }}>
                            {c.below_ema80 ? "<EMA80" : ">EMA80"}
                          </span>
                        </td>
                        <td style={{ padding: "10px 10px", color: "#fde68a", fontSize: "11.5px" }}>
                          {formatReason(c.reason)}
                        </td>
                        <td style={{ padding: "10px 14px", textAlign: "right" }}>
                          <Link href={`/?symbol=${encodeURIComponent(c.symbol)}`} style={{ color: "#c4b5fd", textDecoration: "none", fontWeight: 700 }}>
                            Open
                          </Link>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              );
            })()
          )}
        </div>
      </div>
    </div>
  );
}
