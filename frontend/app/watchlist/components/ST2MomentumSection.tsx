"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import {
  Activity,
  CheckCircle2,
  ExternalLink,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Timer,
  TrendingUp,
  XCircle,
} from "lucide-react";
import { formatCandidatePrice } from "../../components/CandidateSidebar";
import { bookEventQuote, timestamp, type RadarQuote } from "../../lib/radarInsights";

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

interface ST2LatestScan {
  scan_id: string;
  decision_at: string;
  slot: number;
  status: string;
  btc_cascade_active: boolean;
  btc_ret_1h_pct: string | null;
  selected_count: number;
  eligible_count: number;
  next_slot_at: string;
}

interface ST2Summary {
  active_count: number;
  resolved_count: number;
  measured_count: number;
  target_reached: number;
  stop_breached: number;
  expired_24h: number;
  positive_count: number;
  positive_rate_pct: number | null;
  decisive_win_rate_pct: number | null;
  cumulative_net_r: number;
  avg_net_r: number | null;
  btc_cascade_vetoes: number;
}

interface ST2MomentumPayload {
  schema_version: string;
  policy: string;
  generated_at: string;
  lookback_days: number;
  beta: boolean;
  separate_from_core_radar: boolean;
  network_requests: number;
  max_picks_per_8h: number;
  horizon_hours: number;
  cost_bps_modeled: number;
  semantics: string;
  latest_scan: ST2LatestScan | null;
  summary: ST2Summary;
  active: ST2Episode[];
  resolved: ST2Episode[];
}

const C = {
  white: "#ffffff",
  softWhite: "#e2e8f0",
  muted: "#94a3b8",
  cyan: "#38bdf8",
  green: "#10b981",
  red: "#f87171",
  yellow: "#facc15",
};

function fmtPct(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v >= 0 ? "+" : ""}${v.toFixed(2)}%`;
}

function fmtR(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v >= 0 ? "+" : ""}${v.toFixed(2)}R`;
}

function fmtRate(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v.toFixed(1)}%`;
}

function fmtUtc(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (!Number.isFinite(d.getTime())) return "—";
  return d.toISOString().replace("T", " ").slice(5, 16) + " UTC";
}

function fmtRemaining(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) return "0m";
  const hrs = Math.floor(seconds / 3600);
  const mins = Math.floor((seconds % 3600) / 60);
  return hrs > 0 ? `${hrs}h ${mins}m left` : `${mins}m left`;
}

export default function ST2MomentumSection() {
  const [data, setData] = useState<ST2MomentumPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [days, setDays] = useState<number>(14);
  const [subTab, setSubTab] = useState<"active" | "resolved">("active");
  const [resolvedFilter, setResolvedFilter] = useState<
    "ALL" | "TARGET_REACHED" | "STOP_BREACHED" | "EXPIRED_24H"
  >("ALL");
  const [liveQuotes, setLiveQuotes] = useState<Record<string, RadarQuote>>({});
  const [nowMs, setNowMs] = useState<number>(() => Date.now());
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const fetchFeed = useCallback(async () => {
    try {
      setErrorMsg(null);
      const res = await fetch(`/api/screener/st2-momentum?days=${days}`, { cache: "no-store" });
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`);
      }
      const payload = (await res.json()) as ST2MomentumPayload;
      setData(payload);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "Failed to load ST2 Momentum feed");
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, [days]);

  useEffect(() => {
    const t = setTimeout(() => {
      void fetchFeed();
    }, 0);
    const interval = setInterval(() => {
      void fetchFeed();
    }, 30000);
    const tick = setInterval(() => {
      setNowMs(Date.now());
    }, 10000);
    return () => {
      clearTimeout(t);
      clearInterval(interval);
      clearInterval(tick);
    };
  }, [fetchFeed]);

  const activeSymbolsKey = useMemo(() => {
    if (!data?.active?.length) return "";
    return Array.from(new Set(data.active.map((e) => e.symbol.toUpperCase())))
      .sort()
      .join(",");
  }, [data]);

  useEffect(() => {
    if (!activeSymbolsKey) return;
    const symbols = activeSymbolsKey.split(",");
    const activeSet = new Set(symbols);
    let alive = true;
    const streams = symbols.map((s) => `${s.toLowerCase()}@bookTicker`).join("/");
    let ws: WebSocket | null = null;
    try {
      ws = new WebSocket(`wss://fstream.binance.com/stream?streams=${streams}`);
      ws.onmessage = (event) => {
        if (!alive) return;
        try {
          const payload = JSON.parse(event.data);
          const d = payload.data || payload;
          if (typeof d?.s !== "string") return;
          const sym = d.s.toUpperCase();
          if (!activeSet.has(sym)) return;
          const quote = bookEventQuote(d, Date.now());
          if (!quote) return;
          const nextTs = timestamp(quote.observed_at);
          if (nextTs === null) return;
          setLiveQuotes((prev) => {
            const existing = prev[sym];
            const prevTs = timestamp(existing?.observed_at);
            if (prevTs !== null && nextTs < prevTs) return prev;
            if (existing && existing.price === quote.price && existing.observed_at === quote.observed_at) {
              return prev;
            }
            return { ...prev, [sym]: quote };
          });
        } catch {}
      };
    } catch {}
    return () => {
      alive = false;
      if (ws) {
        ws.onmessage = null;
        ws.close();
      }
    };
  }, [activeSymbolsKey]);

  const filteredResolved = useMemo(() => {
    const list = data?.resolved ?? [];
    if (resolvedFilter === "ALL") return list;
    return list.filter((e) => e.status === resolvedFilter);
  }, [data, resolvedFilter]);

  if (loading && !data) {
    return (
      <div
        className="glass-panel"
        style={{
          padding: "48px 24px",
          textAlign: "center",
          fontFamily: "var(--font-mono)",
          fontSize: "13px",
          color: C.softWhite,
        }}
      >
        <RefreshCw
          size={18}
          style={{ animation: "spin 1s linear infinite", color: C.cyan, marginBottom: "10px" }}
        />
        <div>Loading ST2 Relative-Strength Momentum (Beta) Lane...</div>
      </div>
    );
  }

  const summary = data?.summary;
  const latest = data?.latest_scan;
  const activeList = data?.active ?? [];
  const resolvedList = data?.resolved ?? [];
  const cascadeActive = Boolean(latest?.btc_cascade_active);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "20px" }}>
      {/* Top Toolbar */}
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          flexWrap: "wrap",
          gap: "12px",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: "10px", flexWrap: "wrap" }}>
          <span
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: "6px",
              padding: "4px 10px",
              borderRadius: "20px",
              background: "rgba(56, 189, 248, 0.14)",
              border: "1px solid rgba(56, 189, 248, 0.4)",
              color: C.cyan,
              fontSize: "11px",
              fontWeight: 700,
              fontFamily: "var(--font-mono)",
            }}
          >
            <TrendingUp size={12} /> ST2 MOMENTUM (BETA) · SEPARATE FROM CORE 5/5 RADAR
          </span>
          <span
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: "6px",
              padding: "4px 10px",
              borderRadius: "20px",
              background: cascadeActive
                ? "rgba(248, 113, 113, 0.14)"
                : "rgba(16, 185, 129, 0.12)",
              border: `1px solid ${
                cascadeActive ? "rgba(248, 113, 113, 0.4)" : "rgba(16, 185, 129, 0.35)"
              }`,
              color: cascadeActive ? C.red : C.green,
              fontSize: "11px",
              fontWeight: 700,
              fontFamily: "var(--font-mono)",
            }}
          >
            {cascadeActive ? <ShieldAlert size={12} /> : <ShieldCheck size={12} />}
            {cascadeActive ? "BTC CASCADE VETO ACTIVE" : "BTC CASCADE CLEAR"}
            {summary ? ` · ${summary.btc_cascade_vetoes} vetoes` : ""}
          </span>
          <span style={{ fontSize: "12px", color: C.muted }}>
            Archive-only (0 extra exchange calls) · Max <strong style={{ color: C.white }}>1 #1 RS6 leader / 8h</strong> ·{" "}
            <strong style={{ color: C.white }}>2.5× 1H ATR (4%–8%)</strong> stop ·{" "}
            <strong style={{ color: C.green }}>1.5R</strong> target · 24h bracket.
          </span>
        </div>

        <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
          <select
            aria-label="ST2 lookback window"
            value={days}
            onChange={(e) => setDays(Number(e.target.value))}
            style={{
              background: "rgba(15, 23, 42, 0.9)",
              color: C.white,
              border: "1px solid var(--border-medium)",
              borderRadius: "8px",
              padding: "7px 10px",
              fontSize: "12px",
              fontFamily: "var(--font-mono)",
              fontWeight: 700,
            }}
          >
            <option value={3}>Last 3 Days</option>
            <option value={7}>Last 7 Days</option>
            <option value={14}>Last 14 Days</option>
            <option value={30}>Last 30 Days</option>
          </select>

          <button
            type="button"
            onClick={() => {
              setRefreshing(true);
              void fetchFeed();
            }}
            disabled={refreshing}
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: "7px",
              background: "rgba(255, 255, 255, 0.06)",
              color: C.white,
              border: "1px solid var(--border-medium)",
              borderRadius: "8px",
              padding: "7px 14px",
              fontSize: "12px",
              fontWeight: 700,
              cursor: refreshing ? "not-allowed" : "pointer",
            }}
          >
            <RefreshCw
              size={14}
              style={{
                color: C.cyan,
                animation: refreshing ? "spin 1s linear infinite" : "none",
              }}
            />
            {refreshing ? "Refreshing..." : "Refresh ST2"}
          </button>
        </div>
      </div>

      {errorMsg && (
        <div
          style={{
            padding: "10px 14px",
            borderRadius: "8px",
            background: "rgba(248, 113, 113, 0.12)",
            border: "1px solid rgba(248, 113, 113, 0.35)",
            color: C.red,
            fontSize: "12px",
            fontFamily: "var(--font-mono)",
          }}
        >
          Unable to refresh ST2 Momentum feed: {errorMsg}
        </div>
      )}

      {/* KPI Cards */}
      {summary && (
        <div
          style={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 195px), 1fr))",
            gap: "12px",
            fontFamily: "var(--font-mono)",
          }}
        >
          <div className="glass-panel" style={{ padding: "14px 16px" }}>
            <div style={{ fontSize: "10.5px", color: C.muted, textTransform: "uppercase", fontWeight: 700 }}>
              Active 24h Leaders
            </div>
            <div style={{ fontSize: "24px", fontWeight: 800, color: C.white, marginTop: "4px" }}>
              {summary.active_count}{" "}
              <span style={{ fontSize: "12px", color: C.cyan }}>
                / {summary.active_count + summary.resolved_count} tracked
              </span>
            </div>
            <div style={{ fontSize: "11px", color: C.muted, marginTop: "4px" }}>
              Latest scan: <strong style={{ color: C.softWhite }}>{latest ? fmtUtc(latest.decision_at) : "—"}</strong>
            </div>
          </div>

          <div className="glass-panel" style={{ padding: "14px 16px" }}>
            <div style={{ fontSize: "10.5px", color: C.muted, textTransform: "uppercase", fontWeight: 700 }}>
              Target 1.5R Reached
            </div>
            <div style={{ fontSize: "24px", fontWeight: 800, color: C.green, marginTop: "4px" }}>
              {summary.target_reached}{" "}
              <span style={{ fontSize: "13px", color: C.softWhite }}>
                ({fmtRate(summary.decisive_win_rate_pct)} dec.)
              </span>
            </div>
            <div style={{ fontSize: "11px", color: C.muted, marginTop: "4px" }}>
              Stop Breached: <strong style={{ color: C.red }}>{summary.stop_breached}</strong> · Expired:{" "}
              <strong style={{ color: C.yellow }}>{summary.expired_24h}</strong>
            </div>
          </div>

          <div className="glass-panel" style={{ padding: "14px 16px" }}>
            <div style={{ fontSize: "10.5px", color: C.muted, textTransform: "uppercase", fontWeight: 700 }}>
              Measured Positive Rate
            </div>
            <div style={{ fontSize: "24px", fontWeight: 800, color: C.cyan, marginTop: "4px" }}>
              {fmtRate(summary.positive_rate_pct)}
            </div>
            <div style={{ fontSize: "11px", color: C.muted, marginTop: "4px" }}>
              {summary.positive_count} / {summary.measured_count} measured (24 bps)
            </div>
          </div>

          <div className="glass-panel" style={{ padding: "14px 16px" }}>
            <div style={{ fontSize: "10.5px", color: C.muted, textTransform: "uppercase", fontWeight: 700 }}>
              Cumulative Net R
            </div>
            <div
              style={{
                fontSize: "24px",
                fontWeight: 800,
                color: summary.cumulative_net_r >= 0 ? C.green : C.red,
                marginTop: "4px",
              }}
            >
              {fmtR(summary.cumulative_net_r)}
            </div>
            <div style={{ fontSize: "11px", color: C.muted, marginTop: "4px" }}>
              Avg / trade: <strong style={{ color: C.softWhite }}>{fmtR(summary.avg_net_r)}</strong>
            </div>
          </div>
        </div>
      )}

      {/* Sub-tabs */}
      <div style={{ display: "flex", gap: "8px", flexWrap: "wrap", alignItems: "center" }}>
        {[
          { id: "active" as const, label: `Active 24h Leaders (${activeList.length})` },
          { id: "resolved" as const, label: `Resolved 24h Ledger (${resolvedList.length})` },
        ].map((t) => {
          const isCurrent = subTab === t.id;
          return (
            <button
              key={t.id}
              type="button"
              onClick={() => setSubTab(t.id)}
              style={{
                padding: "8px 14px",
                borderRadius: "8px",
                fontSize: "12px",
                fontWeight: 700,
                cursor: "pointer",
                background: isCurrent ? "rgba(56, 189, 248, 0.16)" : "rgba(255, 255, 255, 0.04)",
                color: isCurrent ? C.cyan : C.softWhite,
                border: `1px solid ${isCurrent ? "rgba(56, 189, 248, 0.45)" : "var(--border-subtle)"}`,
              }}
            >
              {t.label}
            </button>
          );
        })}

        {latest && (
          <div
            style={{
              marginLeft: "auto",
              fontSize: "11px",
              fontFamily: "var(--font-mono)",
              color: C.muted,
              display: "flex",
              gap: "10px",
              flexWrap: "wrap",
            }}
          >
            <span>
              Eligible pool: <strong style={{ color: C.white }}>{latest.eligible_count}</strong> / {latest.selected_count}
            </span>
            <span>
              Next 8h slot: <strong style={{ color: C.cyan }}>{fmtUtc(latest.next_slot_at)}</strong>
            </span>
          </div>
        )}
      </div>

      {/* ACTIVE 24H LEADERS */}
      {subTab === "active" &&
        (activeList.length === 0 ? (
          <div
            className="glass-panel"
            style={{
              padding: "36px 24px",
              textAlign: "center",
              color: C.muted,
              fontFamily: "var(--font-mono)",
              fontSize: "13px",
            }}
          >
            <Activity size={18} style={{ color: C.cyan, marginBottom: "8px" }} />
            <div>
              No active 24h ST2 Momentum leader right now.
              {cascadeActive
                ? " BTC Cascade Veto is currently active — new longs are withheld automatically."
                : " ST2 emits at most one #1 RS6 leader per 8h UTC slot when the eligibility pool is non-empty."}
            </div>
          </div>
        ) : (
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(auto-fill, minmax(min(100%, 340px), 1fr))",
              gap: "16px",
            }}
          >
            {activeList.map((ep) => {
              const rawQuote = liveQuotes[ep.symbol.toUpperCase()];
              const qTs = timestamp(rawQuote?.observed_at);
              const qFresh = qTs !== null && nowMs - qTs >= -5000 && nowMs - qTs <= 60000;
              const livePx = qFresh && rawQuote ? Number(rawQuote.price) : ep.last_price;
              const liveRet =
                qFresh && ep.entry_price > 0
                  ? ((livePx - ep.entry_price) / ep.entry_price) * 100
                  : ep.current_return_pct;
              const expMs = Date.parse(ep.expires_at);
              const remSec = Number.isFinite(expMs)
                ? Math.max(0, Math.floor((expMs - nowMs) / 1000))
                : ep.remaining_seconds;

              return (
                <div
                  key={ep.episode_id}
                  className="glass-panel-interactive"
                  style={{
                    padding: "16px",
                    display: "flex",
                    flexDirection: "column",
                    gap: "10px",
                    fontFamily: "var(--font-mono)",
                    border: "1px solid rgba(56, 189, 248, 0.35)",
                  }}
                >
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: "8px" }}>
                    <div>
                      <div style={{ display: "flex", alignItems: "center", gap: "7px", flexWrap: "wrap" }}>
                        <strong style={{ fontSize: "16px", color: C.white }}>{ep.symbol}</strong>
                        <span
                          style={{
                            fontSize: "10px",
                            fontWeight: 800,
                            padding: "1px 6px",
                            borderRadius: "4px",
                            color: C.green,
                            background: "rgba(16, 185, 129, 0.14)",
                            border: "1px solid rgba(16, 185, 129, 0.35)",
                          }}
                        >
                          LONG
                        </span>
                        <span
                          style={{
                            fontSize: "10px",
                            fontWeight: 800,
                            padding: "1px 7px",
                            borderRadius: "4px",
                            color: C.cyan,
                            background: "rgba(56, 189, 248, 0.14)",
                            border: "1px solid rgba(56, 189, 248, 0.35)",
                          }}
                        >
                          #1 OF {ep.pool_size} · RS6 {fmtPct(ep.rs6_pp)}
                        </span>
                      </div>
                      <div style={{ fontSize: "10.5px", color: C.muted, marginTop: "4px" }}>
                        Opened {fmtUtc(ep.decision_at)} · <Timer size={10} style={{ display: "inline" }} />{" "}
                        {fmtRemaining(remSec)}
                      </div>
                    </div>

                    <div style={{ textAlign: "right", flexShrink: 0 }}>
                      <div style={{ fontSize: "15px", fontWeight: 800, color: C.white }}>
                        ${formatCandidatePrice(livePx)}
                      </div>
                      <div
                        style={{
                          fontSize: "12px",
                          fontWeight: 800,
                          color: liveRet >= 0 ? C.green : C.red,
                        }}
                      >
                        {fmtPct(liveRet)}
                      </div>
                    </div>
                  </div>

                  {/* 24h ATR Bracket */}
                  <div
                    style={{
                      display: "grid",
                      gridTemplateColumns: "repeat(3, minmax(0, 1fr))",
                      gap: "8px",
                      padding: "8px 10px",
                      borderRadius: "6px",
                      background: "rgba(15, 23, 42, 0.72)",
                      border: "1px solid rgba(255, 255, 255, 0.07)",
                      fontSize: "11px",
                    }}
                  >
                    <div>
                      <div style={{ color: C.muted, fontSize: "10px" }}>Entry (Ask)</div>
                      <div style={{ color: C.white, fontWeight: 700 }}>${formatCandidatePrice(ep.entry_price)}</div>
                    </div>
                    <div>
                      <div style={{ color: C.muted, fontSize: "10px" }}>Stop (-{ep.stop_distance_pct.toFixed(1)}%)</div>
                      <div style={{ color: C.red, fontWeight: 700 }}>${formatCandidatePrice(ep.stop_price)}</div>
                    </div>
                    <div>
                      <div style={{ color: C.muted, fontSize: "10px" }}>Target (1.5R)</div>
                      <div style={{ color: C.green, fontWeight: 700 }}>${formatCandidatePrice(ep.target_price)}</div>
                    </div>
                  </div>

                  {/* Momentum Telemetry */}
                  <div
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      flexWrap: "wrap",
                      gap: "8px",
                      fontSize: "11px",
                      color: C.muted,
                    }}
                  >
                    <span>
                      6h Ret: <strong style={{ color: C.softWhite }}>{fmtPct(ep.return_6h_pct)}</strong>
                    </span>
                    <span>
                      Vol Accel:{" "}
                      <strong
                        style={{
                          color:
                            ep.turnover_acceleration !== null && ep.turnover_acceleration < 1
                              ? C.yellow
                              : C.softWhite,
                        }}
                      >
                        {ep.turnover_acceleration !== null ? `${ep.turnover_acceleration.toFixed(2)}×` : "—"}
                      </strong>
                    </span>
                    <span>
                      MFE/MAE: <strong style={{ color: C.green }}>{fmtPct(ep.peak_mfe_pct)}</strong> /{" "}
                      <strong style={{ color: C.red }}>{fmtPct(ep.worst_mae_pct)}</strong>
                    </span>
                  </div>

                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginTop: "2px" }}>
                    <span style={{ fontSize: "10.5px", color: C.muted }}>
                      {ep.core_lane_in_scan ? `Core lane: ${ep.core_lane_in_scan}` : "Incremental (not in Core)"}
                    </span>
                    <Link
                      href={`/?symbol=${encodeURIComponent(ep.symbol)}`}
                      style={{
                        display: "inline-flex",
                        alignItems: "center",
                        gap: "5px",
                        fontSize: "11px",
                        fontWeight: 700,
                        color: C.cyan,
                        textDecoration: "none",
                      }}
                    >
                      Open Chart <ExternalLink size={11} />
                    </Link>
                  </div>
                </div>
              );
            })}
          </div>
        ))}

      {/* RESOLVED 24H LEDGER */}
      {subTab === "resolved" && (
        <div style={{ display: "flex", flexDirection: "column", gap: "12px" }}>
          <div style={{ display: "flex", gap: "8px", flexWrap: "wrap" }}>
            {(["ALL", "TARGET_REACHED", "STOP_BREACHED", "EXPIRED_24H"] as const).map((f) => {
              const active = resolvedFilter === f;
              return (
                <button
                  key={f}
                  type="button"
                  onClick={() => setResolvedFilter(f)}
                  style={{
                    padding: "6px 11px",
                    borderRadius: "6px",
                    fontSize: "11px",
                    fontWeight: 700,
                    fontFamily: "var(--font-mono)",
                    cursor: "pointer",
                    background: active ? "rgba(56, 189, 248, 0.16)" : "rgba(255, 255, 255, 0.04)",
                    color: active ? C.cyan : C.muted,
                    border: `1px solid ${active ? "rgba(56, 189, 248, 0.4)" : "var(--border-subtle)"}`,
                  }}
                >
                  {f.replace(/_/g, " ")}
                </button>
              );
            })}
          </div>

          {filteredResolved.length === 0 ? (
            <div
              className="glass-panel"
              style={{
                padding: "32px 20px",
                textAlign: "center",
                color: C.muted,
                fontFamily: "var(--font-mono)",
                fontSize: "12.5px",
              }}
            >
              No resolved 24h ST2 Momentum episodes match this filter yet.
            </div>
          ) : (
            <div className="glass-panel" style={{ overflowX: "auto" }}>
              <table
                style={{
                  width: "100%",
                  borderCollapse: "collapse",
                  fontFamily: "var(--font-mono)",
                  fontSize: "12px",
                }}
              >
                <thead>
                  <tr
                    style={{
                      borderBottom: "1px solid var(--border-subtle)",
                      color: C.muted,
                      fontSize: "11px",
                      textAlign: "left",
                    }}
                  >
                    <th style={{ padding: "10px 12px" }}>Symbol</th>
                    <th style={{ padding: "10px 12px" }}>Outcome</th>
                    <th style={{ padding: "10px 12px" }}>Opened</th>
                    <th style={{ padding: "10px 12px" }}>Resolved</th>
                    <th style={{ padding: "10px 12px" }}>RS6 / VA</th>
                    <th style={{ padding: "10px 12px" }}>Return</th>
                    <th style={{ padding: "10px 12px" }}>Net R (24 bps)</th>
                    <th style={{ padding: "10px 12px" }}>MFE / MAE</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredResolved.map((ep) => {
                    const isWin = ep.status === "TARGET_REACHED";
                    const isStop = ep.status === "STOP_BREACHED";
                    const badgeColor = isWin ? C.green : isStop ? C.red : C.yellow;
                    return (
                      <tr
                        key={ep.episode_id}
                        style={{ borderBottom: "1px solid rgba(255, 255, 255, 0.05)" }}
                      >
                        <td style={{ padding: "10px 12px", fontWeight: 700, color: C.white }}>
                          <Link
                            href={`/?symbol=${encodeURIComponent(ep.symbol)}`}
                            style={{ color: C.white, textDecoration: "none" }}
                          >
                            {ep.symbol}
                          </Link>
                        </td>
                        <td style={{ padding: "10px 12px" }}>
                          <span
                            style={{
                              display: "inline-flex",
                              alignItems: "center",
                              gap: "4px",
                              color: badgeColor,
                              fontWeight: 700,
                              fontSize: "11px",
                            }}
                          >
                            {isWin ? <CheckCircle2 size={12} /> : isStop ? <XCircle size={12} /> : <Timer size={12} />}
                            {ep.status.replace(/_/g, " ")}
                          </span>
                        </td>
                        <td style={{ padding: "10px 12px", color: C.muted }}>{fmtUtc(ep.decision_at)}</td>
                        <td style={{ padding: "10px 12px", color: C.muted }}>{fmtUtc(ep.resolved_at)}</td>
                        <td style={{ padding: "10px 12px", color: C.softWhite }}>
                          {fmtPct(ep.rs6_pp)} /{" "}
                          {ep.turnover_acceleration !== null ? `${ep.turnover_acceleration.toFixed(1)}×` : "—"}
                        </td>
                        <td
                          style={{
                            padding: "10px 12px",
                            fontWeight: 700,
                            color:
                              ep.resolved_return_pct === null
                                ? C.muted
                                : ep.resolved_return_pct >= 0
                                  ? C.green
                                  : C.red,
                          }}
                        >
                          {fmtPct(ep.resolved_return_pct)}
                        </td>
                        <td
                          style={{
                            padding: "10px 12px",
                            fontWeight: 800,
                            color:
                              ep.realized_net_r === null
                                ? C.muted
                                : ep.realized_net_r > 0
                                  ? C.green
                                  : C.red,
                          }}
                        >
                          {fmtR(ep.realized_net_r)}
                        </td>
                        <td style={{ padding: "10px 12px", color: C.muted }}>
                          <span style={{ color: C.green }}>{fmtPct(ep.peak_mfe_pct)}</span> /{" "}
                          <span style={{ color: C.red }}>{fmtPct(ep.worst_mae_pct)}</span>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

