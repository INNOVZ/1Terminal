"use client";

import Link from "next/link";
import { CheckCircle2, ExternalLink, ShieldCheck, Timer, TrendingUp } from "lucide-react";
import { formatCandidatePrice } from "./CandidateSidebar";
import { formatSt2Remaining, type ST2Episode } from "../lib/st2Episode";

interface ST2EpisodePanelProps {
  episode: ST2Episode;
  livePrice?: number;
  onBackToRadar?: () => void;
}

function fmtPct(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v >= 0 ? "+" : ""}${v.toFixed(2)}%`;
}

function fmtUtc(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (!Number.isFinite(d.getTime())) return "—";
  return d.toISOString().replace("T", " ").slice(5, 16) + " UTC";
}

export default function ST2EpisodePanel({
  episode,
  livePrice,
  onBackToRadar,
}: ST2EpisodePanelProps) {
  const displayPrice =
    livePrice !== undefined && Number.isFinite(livePrice) && livePrice > 0
      ? livePrice
      : episode.last_price;
  const liveReturnPct =
    episode.entry_price > 0
      ? ((displayPrice - episode.entry_price) / episode.entry_price) * 100
      : episode.current_return_pct;
  const distToTargetPct =
    displayPrice > 0 ? ((episode.target_price - displayPrice) / displayPrice) * 100 : null;
  const distToStopPct =
    displayPrice > 0 ? ((displayPrice - episode.stop_price) / displayPrice) * 100 : null;

  const checks = [
    {
      title: "4h Persistent RS6 Leadership",
      detail: `RS6 ${fmtPct(episode.rs6_pp)} · Ranked #1 of ${episode.pool_size} eligible leaders`,
    },
    {
      title: "1H & 4H EMA20 Structural Alignment",
      detail: `6h Return ${fmtPct(episode.return_6h_pct)} (positive absolute momentum enforced)`,
    },
    {
      title: "4H BB / KC Volatility Compression",
      detail: `2.5× 1H ATR structural stop clamped to -${episode.stop_distance_pct.toFixed(2)}%`,
    },
    {
      title: "Derivatives & Liquidity Hygiene",
      detail: `Funding <= +0.02%, OI non-unwinding, Vol Accel ${
        episode.turnover_acceleration !== null ? `${episode.turnover_acceleration.toFixed(2)}×` : "—"
      }`,
    },
    {
      title: "1h BTC Cascade Guard Clear",
      detail: "Archive-only 24h bracket (0 extra exchange calls · separate from Core 5/5 Radar)",
    },
  ];

  return (
    <aside
      style={{
        width: "360px",
        height: "100%",
        overflowY: "auto",
        padding: "16px",
        background: "rgba(10, 14, 24, 0.98)",
        borderLeft: "1px solid var(--border-subtle)",
        display: "flex",
        flexDirection: "column",
        gap: "12px",
        fontFamily: "var(--font-mono)",
      }}
    >
      {/* Lane Badge */}
      <div
        style={{
          padding: "9px 11px",
          borderRadius: "8px",
          background: "rgba(56, 189, 248, 0.12)",
          border: "1px solid rgba(56, 189, 248, 0.38)",
          color: "#38bdf8",
          fontSize: "10.5px",
          fontWeight: 800,
          letterSpacing: "0.04em",
          display: "flex",
          alignItems: "center",
          gap: "6px",
        }}
      >
        <TrendingUp size={13} /> ST2 MOMENTUM (BETA) · SEPARATE FROM 5/5 RADAR
      </div>

      {/* Header */}
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: "8px" }}>
        <div>
          <div style={{ display: "flex", alignItems: "center", gap: "7px", flexWrap: "wrap" }}>
            <strong style={{ fontSize: "18px", color: "#ffffff" }}>{episode.symbol}</strong>
            <span
              style={{
                fontSize: "10px",
                fontWeight: 800,
                padding: "2px 6px",
                borderRadius: "4px",
                color: "#10b981",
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
                padding: "2px 6px",
                borderRadius: "4px",
                color: "#38bdf8",
                background: "rgba(56, 189, 248, 0.14)",
                border: "1px solid rgba(56, 189, 248, 0.35)",
              }}
            >
              #1 / {episode.pool_size}
            </span>
          </div>
          <div style={{ fontSize: "10.5px", color: "#94a3b8", marginTop: "4px" }}>
            Opened {fmtUtc(episode.decision_at)} · <Timer size={10} style={{ display: "inline" }} />{" "}
            {formatSt2Remaining(episode.expires_at, episode.remaining_seconds)} left
          </div>
        </div>
        <div style={{ textAlign: "right" }}>
          <div style={{ fontSize: "15px", fontWeight: 800, color: "#ffffff" }}>
            ${formatCandidatePrice(displayPrice)}
          </div>
          <div
            style={{
              fontSize: "12px",
              fontWeight: 800,
              color: liveReturnPct >= 0 ? "#10b981" : "#f87171",
            }}
          >
            {fmtPct(liveReturnPct)}
          </div>
        </div>
      </div>

      {/* Frozen 24h ATR Bracket */}
      <div
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
          gap: "8px",
          padding: "10px",
          borderRadius: "8px",
          background: "rgba(15, 23, 42, 0.78)",
          border: "1px solid rgba(255, 255, 255, 0.08)",
          fontSize: "11px",
        }}
      >
        <div>
          <div style={{ color: "#94a3b8", fontSize: "10px" }}>Frozen Entry (Ask)</div>
          <div style={{ color: "#ffffff", fontWeight: 700, marginTop: "2px" }}>
            ${formatCandidatePrice(episode.entry_price)}
          </div>
        </div>
        <div>
          <div style={{ color: "#94a3b8", fontSize: "10px" }}>
            Target (1.5R{distToTargetPct !== null ? ` · ${fmtPct(distToTargetPct)}` : ""})
          </div>
          <div style={{ color: "#10b981", fontWeight: 700, marginTop: "2px" }}>
            ${formatCandidatePrice(episode.target_price)}
          </div>
        </div>
        <div>
          <div style={{ color: "#94a3b8", fontSize: "10px" }}>
            Stop (-{episode.stop_distance_pct.toFixed(1)}%{distToStopPct !== null ? ` · ${distToStopPct.toFixed(1)}% buffer` : ""})
          </div>
          <div style={{ color: "#f87171", fontWeight: 700, marginTop: "2px" }}>
            ${formatCandidatePrice(episode.stop_price)}
          </div>
        </div>
        <div>
          <div style={{ color: "#94a3b8", fontSize: "10px" }}>Peak MFE / Worst MAE</div>
          <div style={{ fontWeight: 700, marginTop: "2px" }}>
            <span style={{ color: "#10b981" }}>{fmtPct(episode.peak_mfe_pct)}</span> /{" "}
            <span style={{ color: "#f87171" }}>{fmtPct(episode.worst_mae_pct)}</span>
          </div>
        </div>
      </div>

      {/* Verification Gates */}
      <div style={{ display: "flex", flexDirection: "column", gap: "6px" }}>
        <div
          style={{
            fontSize: "10.5px",
            fontWeight: 800,
            color: "#e2e8f0",
            display: "flex",
            alignItems: "center",
            gap: "6px",
          }}
        >
          <ShieldCheck size={13} style={{ color: "#38bdf8" }} /> ST2 MOMENTUM CRITERIA (5/5)
        </div>
        {checks.map((item) => (
          <div
            key={item.title}
            style={{
              padding: "8px 10px",
              borderRadius: "6px",
              background: "rgba(255, 255, 255, 0.03)",
              border: "1px solid var(--border-subtle)",
              fontSize: "11px",
            }}
          >
            <div style={{ display: "flex", alignItems: "center", gap: "6px", fontWeight: 700, color: "#10b981" }}>
              <CheckCircle2 size={12} /> {item.title}
            </div>
            <div style={{ color: "#94a3b8", marginTop: "3px", lineHeight: 1.4 }}>{item.detail}</div>
          </div>
        ))}
      </div>

      {/* Actions */}
      <div style={{ display: "flex", flexDirection: "column", gap: "8px", marginTop: "4px" }}>
        <Link
          href="/watchlist?tab=st2"
          style={{
            display: "inline-flex",
            alignItems: "center",
            justifyContent: "center",
            gap: "6px",
            padding: "8px 12px",
            borderRadius: "8px",
            background: "rgba(56, 189, 248, 0.14)",
            border: "1px solid rgba(56, 189, 248, 0.35)",
            color: "#38bdf8",
            fontSize: "11.5px",
            fontWeight: 700,
            textDecoration: "none",
          }}
        >
          Open Full ST2 24h Ledger <ExternalLink size={12} />
        </Link>
        {onBackToRadar && (
          <button
            type="button"
            onClick={onBackToRadar}
            style={{
              padding: "7px 12px",
              borderRadius: "8px",
              background: "rgba(255, 255, 255, 0.05)",
              border: "1px solid var(--border-subtle)",
              color: "#e2e8f0",
              fontSize: "11.5px",
              fontWeight: 700,
              cursor: "pointer",
            }}
          >
            Back to Core Radar
          </button>
        )}
      </div>
    </aside>
  );
}
