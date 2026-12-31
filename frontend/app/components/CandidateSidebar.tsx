"use client";

import {
  formatWatchlistGateBadge,
  isArmedOrRadarWatchEpisode,
  isLeadershipFlowFresh,
  isTransientUnknownTelemetryEpisode,
  partitionWatchlistFocus,
} from "../lib/autoWatchLedger";
import {
  pbuBreakdownLevel,
  rankPbuWatchlistCards,
  pbuEpisodeHref,
  pbuWatchlistStatusLabel,
  type PbuShadowEpisode,
  type PbuWatchlistStage,
} from "../lib/pbuEpisode";
import { directLongAskPayoffT1, type RadarQuote, type RadarSignal } from "../lib/radarInsights";
import {
  filterDisjointActiveSt2Episodes,
  formatSt2Remaining,
  st2EpisodeHref,
  type ST2Episode,
} from "../lib/st2Episode";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState, useMemo, useCallback, useEffect, useRef, memo } from "react";
import { ChevronDown, ChevronRight, Search, ShieldCheck, TrendingUp, X } from "lucide-react";
import {
  oppNavId,
  pbuActiveNavId,
  pbuStagedNavId,
  resolveNextCandidateIndex,
  shouldHandleCandidateArrowKey,
  st2NavId,
  universeNavId,
  watchlistNavId,
} from "../lib/candidateNavigation";
import type { Candle } from "./TradingChart";
import type { PlanDiagnostics } from "./PlanDiagnosticsPanel";

export interface LeadershipFlowMetrics {
  score: number;
  tier: "LEADER" | "STRONG" | "NEUTRAL" | "LAGGARD" | string;
  direction?: string;
  computed_at?: string;
  rs6_pp?: number | null;
  abs_6h_pct?: number;
  va1: number;
  va6: number;
  perp_cvd_6h_pct?: number | null;
  spot_cvd_6h_pct?: number | null;
  spot_lead_pp?: number | null;
  spot_volume_share_pct?: number | null;
  top_trader_ls_ratio?: number | null;
  global_ls_ratio?: number | null;
  whale_divergence_ratio?: number | null;
  top_trader_delta_6h_pct?: number | null;
}

export interface Opportunity {
  plan_diagnostics?: PlanDiagnostics;
  symbol: string;
  base_asset?: string;
  direction: string;
  setup_label: string;
  regime: string;
  score: number | string;
  current_price: number | string;
  suggested_entry: number | string;
  pullback_entry?: number | string;
  breakout_trigger?: number | string;
  suggested_stop: number | string;
  suggested_targets: (number | string)[];
  risk_reward_ratio: number | string;
  risk_reward_target_index?: number;
  taker_buy_sell_ratio_window_hours?: number | null;
  taker_buy_sell_ratio_1h?: number | string;
  taker_buy_sell_ratio_4h?: number | string;
  taker_buy_sell_ratio_24h?: number | string;
  estimated_win_rate_pct?: number | string;
  expected_value_r?: number | string;
  poc_price?: number | string;
  vah_price?: number | string;
  val_price?: number | string;
  funding_rate_bps?: number | string;
  oi_change_7d_pct?: number | string;
  oi_change_1h_pct?: number | string;
  residual_return_24h_pct?: number | string;
  taker_ratio?: number | string;
  volume_contraction_ratio?: number | string;
  checklist?: { title: string; passed: boolean; status?: "passed" | "failed" | "unknown"; detail: string }[];
  selection_gates?: { title: string; passed: boolean; status?: "passed" | "failed" | "unknown"; detail: string }[];
  conviction_factors?: {
    volume_confirmation?: boolean;
    momentum_alignment?: boolean;
    derivatives_positioning?: boolean;
    trend_alignment?: boolean;
    alpha_outperformance?: boolean;
    passed_count?: number;
  };
  failed_factors?: string[];
  rationale?: string[];
  macro_narrative?: string;
  candles?: Candle[];
  cvd_24h?: string;
  cvd_z_score?: string;
  orderflow_absorption?: boolean;
  max_recommended_size_usd?: string;
  execution_mode?: "RETEST_ACCUMULATION" | "CEILING_BREAKOUT" | "WAIT_FOR_RETEST_ONLY" | string;
  resistance_absorption_score?: number | string;
  breakout_readiness_status?: "BREAKOUT_CONFIRMED" | "RETEST_ONLY_WAIT_FOR_DIP" | "HIGH_REJECTION_RISK" | string;
  trigger_distance_pct?: string;
  next_overhead_resistance?: number | string;
  room_to_next_resistance_pct?: string;
  room_limited?: boolean;
  overhead_vpvr_status?: "LOW_VOLUME_VACUUM" | "MODERATE_OVERHEAD" | "HEAVY_OVERHEAD" | "UNKNOWN" | string;
  resistance_state?:
    | "APPROACHING_RESISTANCE"
    | "BREAK_OBSERVED"
    | "HOLDING_ABOVE_RESISTANCE"
    | "REJECTED_AT_RESISTANCE"
    | "EXTENDED_OR_LIMITED_ROOM"
    | string;
  tick_size?: string | number;
  is_discovery_tier?: boolean;
  radar_status?: "FRESH_COIL" | "AT_ENTRY_ZONE" | "IN_ACTIVE_TRADE" | "ACTIVE_COIL" | string;
  radar_status_label?: string;
  first_seen_at?: string;
  evaluated_at?: string;
  radar_checked_at?: string;
  radar_triggered_at?: string;
  radar_trigger_basis?: string;
  radar_trigger_entry?: string;
  radar_trigger_stop?: string;
  origin_scan_id?: string;
  radar_signal?: RadarSignal;
  radar_quote?: RadarQuote | null;
  coil_graduation_evidence?: { verified?: boolean; mode?: string } | null;
  coil_trigger_evidence?: Record<string, unknown> | null;
  requalification_evidence?: Record<string, unknown> | null;
  trade_pnl_pct?: string;
  gates_passed?: number;
  gates_total?: number;
  failed_gates?: string[];
  radar_data_status?: "current" | "unavailable";
  score_breakdown?: {
    trend?: string;
    momentum?: string;
    derivatives?: string;
    alpha?: string;
    volume?: string;
    structure?: string;
    macro_multiplier?: string;
  };
  leadership_flow?: LeadershipFlowMetrics | null;
}

export function formatCandidatePrice(price: number, tickSize?: string | number | null): string {
  if (isNaN(price) || price === 0) return "0.00";
  const tick = Number(tickSize);
  if (!isNaN(tick) && tick > 0) {
    const decimals = Math.max(2, -Math.floor(Math.log10(tick)));
    return price.toFixed(decimals);
  }
  if (price < 0.0001) return price.toFixed(6);
  if (price < 0.1) return price.toFixed(4);
  if (price < 1) return price.toFixed(4);
  if (price < 10) return price.toFixed(3);
  if (price < 1000) return price.toFixed(2);
  return price.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

export interface CoilGainerInsight {
  score: number; // 0 to 5 dots
  archetype: string;
  shortLabel: string;
  telemetrySummary: string;
  actionThesis: string;
  tooltipText: string;
  badgeBg: string;
  badgeColor: string;
  badgeBorder: string;
  insights: string[];
}

export function computeCoilToGainerProbability(opp: Opportunity): CoilGainerInsight {
  if (opp.setup_label === "BREAKDOWN_RETEST_SHORT") {
    const gates = opp.checklist || [];
    const passed = gates.filter((gate) => gate.passed === true).length;
    const insights = gates.map((gate) => `[${gate.passed ? "✓" : "✗"}] ${gate.title}: ${gate.detail}`);
    const actionThesis = "Experimental failed-support-retest short. Await the conditional downside trigger; invalidate above the frozen rejection structure. No execution or validated win rate.";
    return {
      score: Math.min(passed, 5), archetype: "BEARISH CONTINUATION (RESEARCH)",
      shortLabel: "RETEST SHORT", telemetrySummary: `${passed}/${gates.length} selection gates verified`,
      actionThesis, tooltipText: ["EXPERIMENTAL SHORT — GATE CHECKS, NOT A PROBABILITY", actionThesis, ...insights].join("\n"),
      badgeBg: "rgba(239, 68, 68, 0.12)", badgeColor: "var(--accent-crimson)",
      badgeBorder: "rgba(239, 68, 68, 0.3)", insights,
    };
  }
  if (opp.setup_label === "RECOVERY_RECLAIM_LONG") {
    const gates = opp.checklist || [];
    const passed = gates.filter((gate) => gate.passed === true).length;
    const insights = gates.map((gate) => `[${gate.passed ? "✓" : "✗"}] ${gate.title}: ${gate.detail}`);
    const actionThesis = "Early-recovery pivot reclaim below 4H EMA50 / 30d POC with net-new OI & buyer taker confirmation. Await conditional breakout trigger; invalidate below frozen local higher-low. Heuristic score only (uncalibrated win-rate/EV).";
    return {
      score: Math.min(passed, 5),
      archetype: "EARLY RECOVERY RECLAIM (OPT-IN)",
      shortLabel: "RECOVERY",
      telemetrySummary: `${passed}/${gates.length || 5} recovery gates verified`,
      actionThesis,
      tooltipText: ["EARLY RECOVERY — FAMILY GATE CHECKS (UNCALIBRATED)", actionThesis, ...insights].join("\n"),
      badgeBg: "rgba(56, 189, 248, 0.14)",
      badgeColor: "#38bdf8",
      badgeBorder: "rgba(56, 189, 248, 0.34)",
      insights,
    };
  }
  const fundBps = parseFloat(String(opp.funding_rate_bps || "0").replace("bps", ""));
  const oi7d = parseFloat(String(opp.oi_change_7d_pct || "0").replace("%", "").replace("+", ""));
  const oi1h = parseFloat(String(opp.oi_change_1h_pct || "0").replace("%", "").replace("+", ""));
  const taker4h = parseFloat(String(opp.taker_buy_sell_ratio_4h || opp.taker_ratio || "0"));
  const taker1h = parseFloat(String(opp.taker_buy_sell_ratio_1h || "0"));
  const vcr = parseFloat(String(opp.volume_contraction_ratio || ""));
  const scoreNum = parseFloat(String(opp.score || "0"));
  const passCount = opp.gates_passed !== undefined ? opp.gates_passed : (opp.checklist ? opp.checklist.filter(c => c.passed).length : 0);
  const totalCount = opp.gates_total !== undefined ? opp.gates_total : (opp.checklist ? opp.checklist.length : 5);
  const isAllGatesPassed = totalCount > 0 && passCount === totalCount;
  const isBreakout = opp.breakout_readiness_status === "BREAKOUT_CONFIRMED";
  const isSqueezeSetup = /compression|coil|accumulation|range_bottom|vcp|emerging|squeeze|recovery|breakout/i.test(opp.setup_label || "");

  // 1. Detect Specific Edge Archetype (matching empirical 24h-72h top gainer research & ALFA v3.2)
  let archetype = "CONSOLIDATION SQUEEZE";
  let shortLabel = "COIL";
  let telemetrySummary = "";
  let actionThesis = "";
  let badgeBg = "rgba(244, 157, 13, 0.14)";
  let badgeColor = "#f49d0d";
  let badgeBorder = "rgba(244, 157, 13, 0.28)";

  if ((fundBps <= -2.0 && oi7d >= 10.0) || /short_squeeze/i.test(opp.setup_label || "")) {
    archetype = "SHORT-SQUEEZE ABSORPTION";
    shortLabel = "SQUEEZE";
    telemetrySummary = `OI ${oi7d > 0 ? "+" : ""}${oi7d.toFixed(1)}%, Funding ${fundBps.toFixed(1)} bps`;
    actionThesis = "Trapped short sellers with active OI expansion and buyer absorption; high probability of short-squeeze cascade.";
    badgeBg = "rgba(239, 68, 68, 0.16)";
    badgeColor = "var(--accent-crimson)";
    badgeBorder = "rgba(239, 68, 68, 0.35)";
  } else if (/momentum_emerging/i.test(opp.setup_label || "")) {
    archetype = "EMERGING BASE RECLAIM";
    shortLabel = "EMERGING";
    telemetrySummary = `Score ${scoreNum.toFixed(1)}, Taker 4H ${taker4h.toFixed(2)}x, OI ${oi7d > 0 ? "+" : ""}${oi7d.toFixed(1)}%`;
    actionThesis = "ALFA v3.2 emerging base reclaim above 1H EMA20 & 30d VAL with 4H RSI >= 52 and fresh derivatives inflow.";
    badgeBg = "rgba(16, 185, 129, 0.16)";
    badgeColor = "var(--accent-emerald)";
    badgeBorder = "rgba(16, 185, 129, 0.35)";
  } else if (/recovery_reclaim/i.test(opp.setup_label || "")) {
    archetype = "RECOVERY PIVOT RECLAIM";
    shortLabel = "RECOVERY";
    telemetrySummary = `Score ${scoreNum.toFixed(1)}, Taker 4H ${taker4h.toFixed(2)}x`;
    actionThesis = "ALFA v3.2 higher-low structural pivot reclaim with flow-confirmed turnover acceleration.";
    badgeBg = "rgba(56, 189, 248, 0.16)";
    badgeColor = "#38bdf8";
    badgeBorder = "rgba(56, 189, 248, 0.35)";
  } else if (scoreNum >= 88.0 && (oi7d >= 4.0 || isAllGatesPassed)) {
    archetype = "LEADERBOARD COIL SPRING";
    shortLabel = "LEAD COIL";
    telemetrySummary = `Score ${scoreNum.toFixed(1)}, OI ${oi7d > 0 ? "+" : ""}${oi7d.toFixed(1)}%, 5/5 Gates`;
    actionThesis = "Prime trend leader; top-tier conviction score and institutional accumulation positioning for orderly trend continuation.";
    badgeBg = "rgba(16, 185, 129, 0.16)";
    badgeColor = "var(--accent-emerald)";
    badgeBorder = "rgba(16, 185, 129, 0.35)";
  } else if (taker1h >= 1.30 || (taker4h >= 1.05 && taker1h >= 1.10)) {
    archetype = "BUYER ABSORPTION COIL";
    shortLabel = "ABSORPTION";
    telemetrySummary = `Taker 1H ${taker1h.toFixed(2)}x, 4H ${taker4h.toFixed(2)}x, OI ${oi7d > 0 ? "+" : ""}${oi7d.toFixed(1)}%`;
    actionThesis = "Aggressive taker buyers dominating order flow; market orders lifting offers before range breakout.";
    badgeBg = "rgba(59, 130, 246, 0.16)";
    badgeColor = "#60a5fa";
    badgeBorder = "rgba(59, 130, 246, 0.35)";
  } else if (!isNaN(vcr) && vcr <= 0.45 && /bottom|accumulation/i.test(opp.setup_label || "")) {
    archetype = "STEALTH BOTTOM COIL (NEXT NIGHT)";
    shortLabel = "STEALTH";
    telemetrySummary = `VCR ${vcr.toFixed(2)}, Coiled Base, Early Accumulation`;
    actionThesis = "Extreme volume dry-up at range bottom; early quiet entry before expansion candle sparks.";
    badgeBg = "rgba(168, 85, 247, 0.16)";
    badgeColor = "#c084fc";
    badgeBorder = "rgba(168, 85, 247, 0.35)";
  } else if (taker4h >= 1.15 && scoreNum >= 78.0) {
    archetype = "VVI IGNITION BREAKOUT";
    shortLabel = "IGNITION";
    telemetrySummary = `Taker 4H ${taker4h.toFixed(2)}x, Score ${scoreNum.toFixed(1)}`;
    actionThesis = "Velocity & volume ignition confirmed; expanding momentum with aggressive buyer participation.";
    badgeBg = "rgba(244, 157, 13, 0.16)";
    badgeColor = "#f49d0d";
    badgeBorder = "rgba(244, 157, 13, 0.35)";
  } else if (opp.is_discovery_tier || /watch/i.test(opp.setup_label || "")) {
    archetype = "MICRO-CAP SLEEPER";
    shortLabel = "SLEEPER";
    telemetrySummary = `Watch Pool Sleeper, Tight Bandwidth`;
    actionThesis = "Sub-$1.5M turnover sleeper; watch for sudden volume acceleration to trigger micro-cap expansion.";
    badgeBg = "rgba(255, 255, 255, 0.08)";
    badgeColor = "var(--text-secondary)";
    badgeBorder = "rgba(255, 255, 255, 0.18)";
  } else {
    telemetrySummary = `Score ${scoreNum.toFixed(1)}, Gates ${passCount}/${totalCount}`;
    actionThesis = "Standard range compression; wait for directional breakout confirmation.";
  }

  // 2. Compute 5 Empirical Quantitative Pillars
  const insights: string[] = [];

  // Dot 1: Structural Squeeze / Base Compression
  const gateVolPassed = opp.checklist?.some((c) => c.title.toLowerCase().includes("volatility") && c.passed);
  const dot1 = (!isNaN(vcr) && vcr <= 0.95) || isSqueezeSetup || gateVolPassed || isAllGatesPassed;
  insights.push(
    dot1
      ? `[✓] Base Squeeze: Volatility compressed into tight coil (${!isNaN(vcr) ? `VCR ${vcr.toFixed(2)}` : opp.setup_label})`
      : `[✗] Base Squeeze: Wide volatility range or uncontracted volume`
  );

  // Dot 2: Open Interest Accumulation / Derivatives Fuel
  const gateDerivPassed = opp.checklist?.some((c) => c.title.toLowerCase().includes("derivative") && c.passed);
  const dot2 = (!isNaN(oi7d) && oi7d > 0) || (!isNaN(oi1h) && oi1h > 0) || gateDerivPassed;
  insights.push(
    dot2
      ? `[✓] OI Fuel: Net accumulation in Open Interest (${!isNaN(oi7d) && oi7d !== 0 ? `7d OI ${oi7d > 0 ? "+" : ""}${oi7d.toFixed(1)}%` : "Inflecting positive"})`
      : `[✗] OI Fuel: Declining Open Interest (7d OI ${!isNaN(oi7d) ? `${oi7d.toFixed(1)}%` : "flat"})`
  );

  // Dot 3: Active Buyer Absorption
  const dot3 = (!isNaN(taker4h) && taker4h >= 1.01) || (!isNaN(taker1h) && taker1h >= 1.04) || Boolean(opp.orderflow_absorption);
  insights.push(
    dot3
      ? `[✓] Order Flow: Active buyer taker absorption (${!isNaN(taker1h) && taker1h > 1 ? `1H ${taker1h.toFixed(2)}x` : `4H ${taker4h.toFixed(2)}x`})`
      : `[✗] Order Flow: Passive or seller-dominated flow (Taker 4H ${taker4h > 0 ? `${taker4h.toFixed(2)}x` : "<1.0"})`
  );

  // Dot 4: Relative Momentum & Conviction
  const resReturn = parseFloat(String(opp.residual_return_24h_pct || "0").replace("%", ""));
  const gateMomPassed = opp.checklist?.some((c) => c.title.toLowerCase().includes("momentum") && c.passed);
  const dot4 = scoreNum >= 78 || gateMomPassed || (!isNaN(resReturn) && resReturn > 0);
  insights.push(
    dot4
      ? `[✓] Relative Momentum: Outperforming BTC / momentum verified (Score ${scoreNum.toFixed(1)})`
      : `[✗] Relative Momentum: Sub-threshold momentum or negative alpha vs BTC`
  );

  // Dot 5: Squeeze Asymmetry & Gate Verification
  const dot5 = (fundBps <= 1.0) || isBreakout || isAllGatesPassed;
  insights.push(
    dot5
      ? `[✓] Squeeze Asymmetry: ${fundBps < 0 ? `Trapped shorts (${fundBps.toFixed(1)} bps funding)` : "Uncrowded funding + verified gates"}`
      : `[✗] Squeeze Asymmetry: Crowded long funding (${fundBps.toFixed(1)} bps) or gate drift present`
  );

  const passedDots = [dot1, dot2, dot3, dot4, dot5].filter(Boolean).length;

  const tooltipText = [
    `TOP GAINER PROBABILITY: ${passedDots}/5 DOTS (${passedDots >= 4 ? "HIGH PROBABILITY" : passedDots >= 3 ? "MODERATE" : "WATCH"})`,
    `Edge Setup: ${archetype}`,
    `Telemetry: ${telemetrySummary}`,
    "",
    `24h–72h TRADE THESIS:`,
    actionThesis,
    "",
    `TELEMETRY PILLARS:`,
    ...insights,
  ].join("\n");

  return {
    score: passedDots,
    archetype,
    shortLabel,
    telemetrySummary,
    actionThesis,
    tooltipText,
    badgeBg,
    badgeColor,
    badgeBorder,
    insights,
  };
}

interface CandidateCardProps {
  opp: Opportunity;
  isActive: boolean;
  onSelect: (opp: Opportunity) => void;
  price?: number;
  priceChange24h?: number;
  radarQuote?: RadarQuote;
  quoteNow: number;
}

const CandidateCard = memo(function CandidateCard({
  opp,
  isActive,
  onSelect,
  price,
  priceChange24h,
  radarQuote,
  quoteNow,
}: CandidateCardProps) {
  const handleClick = useCallback(() => {
    onSelect(opp);
  }, [onSelect, opp]);

  const isShort = opp.direction?.toLowerCase() === "short";
  const passCount =
    opp.gates_passed !== undefined
      ? opp.gates_passed
      : opp.checklist
        ? opp.checklist.filter((c) => c.passed).length
        : 0;
  const totalCount =
    opp.gates_total !== undefined
      ? opp.gates_total
      : opp.checklist
        ? opp.checklist.length
        : 5;
  const failedGates =
    opp.failed_gates && opp.failed_gates.length > 0
      ? opp.failed_gates
      : opp.checklist
        ? opp.checklist.filter((c) => !c.passed).map((c) => c.title)
        : [];
  const unknownCount = opp.checklist?.filter((c) => c.status === "unknown").length || 0;
  const dataUnavailable = opp.radar_data_status === "unavailable" || unknownCount > 0;
  const isHighRejection = opp.breakout_readiness_status === "HIGH_REJECTION_RISK";
  const isGradeAPlus = totalCount > 0 && passCount === totalCount && !isHighRejection && !dataUnavailable;

  const currentPrice = price !== undefined && !isNaN(price) && price > 0 ? price : Number(opp.current_price || 0);
  const formattedPrice = formatCandidatePrice(currentPrice, opp.tick_size);
  const coilInfo = computeCoilToGainerProbability(opp);
  const askPayoffT1 = directLongAskPayoffT1(opp, radarQuote, quoteNow);

  return (
    <div
      data-candidate-nav-id={oppNavId(opp.symbol)}
      onClick={handleClick}
      style={{
        padding: "12px 14px",
        borderRadius: "10px",
        marginBottom: "8px",
        cursor: "pointer",
        background: isActive ? "var(--bg-card-active)" : "var(--bg-card)",
        border: `1px solid ${isActive ? (isShort ? "var(--accent-crimson)" : "#f49d0d") : "var(--border-subtle)"}`,
        transition: "all 0.18s ease",
      }}
    >
      {/* Header row: Symbol + Direction Badge + Score */}
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
          <span style={{ fontWeight: 800, fontSize: "14px", color: "var(--text-primary)" }}>
            {opp.symbol}
          </span>
          <span
            style={{
              fontSize: "9px",
              fontWeight: 800,
              padding: "1px 5px",
              borderRadius: "4px",
              letterSpacing: "0.04em",
              background: isShort ? "rgba(239, 68, 68, 0.15)" : "rgba(16, 185, 129, 0.15)",
              color: isShort ? "var(--accent-crimson)" : "var(--accent-emerald)",
              border: `1px solid ${isShort ? "rgba(239, 68, 68, 0.3)" : "rgba(16, 185, 129, 0.3)"}`,
            }}
          >
            {isShort ? "SHORT" : "LONG"}
          </span>
          {dataUnavailable ? (
            <span title="Some lifecycle checks lack fresh market data" style={{ fontSize: "9px", color: "#f49d0d" }}>
              DATA INCOMPLETE
            </span>
          ) : isGradeAPlus ? (
            <span
              className="badge-grade-a-plus"
              style={{ fontSize: "9px", padding: "1px 5px" }}
              title="All displayed screening checks passed at the last verification"
            >
              <ShieldCheck size={10} /> {passCount}/{totalCount}
            </span>
          ) : passCount < totalCount ? (
            <span
              style={{
                fontSize: "9px",
                fontWeight: 800,
                padding: "1px 5px",
                borderRadius: "4px",
                background: passCount <= 3 ? "rgba(239, 68, 68, 0.16)" : "rgba(244, 157, 13, 0.16)",
                color: passCount <= 3 ? "var(--accent-crimson)" : "#f49d0d",
                border: `1px solid ${passCount <= 3 ? "rgba(239, 68, 68, 0.4)" : "rgba(244, 157, 13, 0.4)"}`,
              }}
              title={`Gate Drift Warning — Failed: ${failedGates.join(", ")}`}
            >
              {passCount}/{totalCount} GATES
            </span>
          ) : isHighRejection ? (
            <span className="badge-grade-b" style={{ fontSize: "9px", padding: "1px 5px" }}>
              GRADE B
            </span>
          ) : null}
        </div>
        <span
          title={
            opp.leadership_flow && isLeadershipFlowFresh(opp.leadership_flow, quoteNow)
              ? `Market-Leadership + Smart-Money Flow ${opp.leadership_flow.score.toFixed(1)} (${opp.leadership_flow.tier})${opp.leadership_flow.rs6_pp != null ? ` · RS6 ${opp.leadership_flow.rs6_pp >= 0 ? "+" : ""}${opp.leadership_flow.rs6_pp.toFixed(1)}pp` : ""} · VA1 ${opp.leadership_flow.va1.toFixed(1)}× · VA6 ${opp.leadership_flow.va6.toFixed(1)}× · Static coil ${Number(opp.score).toFixed(1)}`
              : `Composite setup score ${Number(opp.score).toFixed(1)}`
          }
          style={{
            fontFamily: "var(--font-mono)",
            fontSize: "12px",
            fontWeight: 700,
            color:
              (opp.leadership_flow && isLeadershipFlowFresh(opp.leadership_flow, quoteNow) ? opp.leadership_flow.score : Number(opp.score)) >= 75
                ? "var(--accent-emerald)"
                : (opp.leadership_flow && isLeadershipFlowFresh(opp.leadership_flow, quoteNow) ? opp.leadership_flow.score : Number(opp.score)) >= 60
                  ? "#38bdf8"
                  : "#f49d0d",
            background: "rgba(255, 255, 255, 0.05)",
            padding: "2px 6px",
            borderRadius: "6px",
          }}
        >
          {opp.leadership_flow && isLeadershipFlowFresh(opp.leadership_flow, quoteNow) ? `F${opp.leadership_flow.score.toFixed(0)}` : Number(opp.score).toFixed(1)}
        </span>
      </div>

      {/* Row 2: Setup label on left + Real-time Live Price & 24h change on right */}
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "baseline",
          marginTop: "5px",
          gap: "8px",
        }}
      >
        <div
          style={{
            fontSize: "10px",
            fontWeight: 600,
            color: isShort ? "var(--accent-crimson)" : "#f49d0d",
            letterSpacing: "0.04em",
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {isShort && (opp.setup_label === "BREAKDOWN_RETEST_SHORT" ? "C1–C5 · " : "S1–S5 · ")}{opp.setup_label}
        </div>
        <div style={{ display: "flex", alignItems: "baseline", gap: "5px", flexShrink: 0 }}>
          <span
            style={{
              fontFamily: "var(--font-mono)",
              fontSize: "13px",
              fontWeight: 800,
              color: "var(--text-primary)",
              letterSpacing: "-0.01em",
            }}
          >
            ${formattedPrice}
          </span>
          {priceChange24h !== undefined && !isNaN(priceChange24h) && (
            <span
              style={{
                fontFamily: "var(--font-mono)",
                fontSize: "10px",
                fontWeight: 700,
                color: priceChange24h >= 0 ? "var(--accent-emerald)" : "var(--accent-crimson)",
              }}
            >
              {priceChange24h >= 0 ? "+" : ""}{priceChange24h.toFixed(1)}%
            </span>
          )}
        </div>
      </div>

      {/* Key Metrics row: 7d OI + DYOR (strictly gated on <= 6h fresh leadership_flow) */}
      {opp.leadership_flow && isLeadershipFlowFresh(opp.leadership_flow, quoteNow) && (
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: "6px",
            marginTop: "6px",
            fontSize: "10px",
            fontFamily: "var(--font-mono)",
            color: "#94a3b8",
            flexWrap: "wrap",
          }}
        >
          {opp.leadership_flow.rs6_pp != null && (
            <span
              style={{
                color:
                  (isShort ? -opp.leadership_flow.rs6_pp : opp.leadership_flow.rs6_pp) >= 0
                    ? "var(--accent-emerald)"
                    : "var(--accent-crimson)",
                fontWeight: 700,
              }}
            >
              RS6 {opp.leadership_flow.rs6_pp >= 0 ? "+" : ""}
              {opp.leadership_flow.rs6_pp.toFixed(1)}pp
            </span>
          )}
          <span>{opp.leadership_flow.rs6_pp != null ? "· " : ""}VA1 {opp.leadership_flow.va1.toFixed(1)}×</span>
          {opp.leadership_flow.whale_divergence_ratio != null && (
            <span style={{ color: "#38bdf8" }}>
              · W {opp.leadership_flow.whale_divergence_ratio.toFixed(2)}×
            </span>
          )}
          {opp.leadership_flow.spot_lead_pp != null && (
            <span
              style={{
                color: opp.leadership_flow.spot_lead_pp >= 0 ? "var(--accent-emerald)" : "#f49d0d",
              }}
            >
              · Spot {opp.leadership_flow.spot_lead_pp >= 0 ? "+" : ""}
              {opp.leadership_flow.spot_lead_pp.toFixed(0)}pp
            </span>
          )}
        </div>
      )}
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          marginTop: "8px",
          fontSize: "11px",
          fontFamily: "var(--font-mono)",
          color: "var(--text-secondary)",
        }}
      >
        <span>
          7d OI:{" "}
          <strong
            style={{
              color:
                String(opp.oi_change_7d_pct).includes("-") ? "var(--accent-crimson)" : "var(--accent-emerald)",
            }}
          >
            {opp.oi_change_7d_pct || "N/A"}
          </strong>
        </span>
        <div style={{ display: "flex", alignItems: "center", gap: "5px", flexWrap: "wrap", justifyContent: "flex-end" }}>
          {askPayoffT1 && (
            <span
              data-testid="direct-long-ask-t1-payoff"
              style={{
                fontSize: "9.5px",
                fontWeight: 700,
                padding: "1px 5px",
                borderRadius: "4px",
                whiteSpace: "nowrap",
                background:
                  askPayoffT1.tier === "thin"
                    ? "rgba(239, 68, 68, 0.14)"
                    : askPayoffT1.tier === "tight"
                      ? "rgba(250, 204, 21, 0.12)"
                      : "rgba(16, 185, 129, 0.12)",
                color:
                  askPayoffT1.tier === "thin"
                    ? "var(--accent-crimson)"
                    : askPayoffT1.tier === "tight"
                      ? "#facc15"
                      : "var(--accent-emerald)",
                border:
                  askPayoffT1.tier === "thin"
                    ? "1px solid rgba(239, 68, 68, 0.32)"
                    : askPayoffT1.tier === "tight"
                      ? "1px solid rgba(250, 204, 21, 0.30)"
                      : "1px solid rgba(16, 185, 129, 0.28)",
              }}
              title={`Display-only T1 net payoff at current ask ($${formatCandidatePrice(askPayoffT1.ask, opp.tick_size)}) after 24 bps friction (+${askPayoffT1.grossRewardPct.toFixed(2)}% to T1 / -${askPayoffT1.grossRiskPct.toFixed(2)}% to stop). Does not alter 5/5 gates or Radar admission.`}
            >
              Ask→T1 {askPayoffT1.netRrT1.toFixed(2)}:1
              {askPayoffT1.tier === "thin" ? " (thin)" : askPayoffT1.tier === "tight" ? " (tight)" : ""}
            </span>
          )}
          {opp.estimated_win_rate_pct !== undefined && (
            <span
              style={{
                fontSize: "10px",
                fontWeight: 700,
                padding: "1px 5px",
                borderRadius: "4px",
                background: "rgba(244, 157, 13, 0.12)",
                color: "#f49d0d",
                border: "1px solid rgba(244, 157, 13, 0.25)",
              }}
              title="Do Your Own Research — win-rate is not calibrated against forward outcomes"
            >
              DYOR
            </span>
          )}
        </div>
      </div>

      {/* Bottom Line: Coil-to-Top-Gainer 5-Dot Indicator on left + Fresh Coil Status on right */}
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          marginTop: "7px",
          paddingTop: "6px",
          borderTop: "1px solid rgba(255, 255, 255, 0.06)",
          gap: "8px",
          fontSize: "10.5px",
          fontFamily: "var(--font-mono)",
        }}
      >
        {/* 5 Dots Top Gainer Coil Signal on the left (replaces entry area) */}
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: "5px",
            minWidth: 0,
            overflow: "hidden",
          }}
          title={coilInfo.tooltipText}
        >
          <div style={{ display: "flex", alignItems: "center", gap: "2.5px", flexShrink: 0 }}>
            {[1, 2, 3, 4, 5].map((idx) => {
              const active = idx <= coilInfo.score;
              return (
                <span
                  key={idx}
                  style={{
                    display: "inline-block",
                    width: "5px",
                    height: "5px",
                    borderRadius: "50%",
                    background: active
                      ? coilInfo.score >= 4
                        ? "var(--accent-emerald)"
                        : coilInfo.score >= 3
                          ? "#f49d0d"
                          : "var(--accent-crimson)"
                      : "rgba(255, 255, 255, 0.15)",
                    transition: "all 0.15s ease",
                  }}
                />
              );
            })}
          </div>
          <span
            style={{
              fontSize: "9.5px",
              fontWeight: 800,
              fontFamily: "var(--font-mono)",
              color:
                coilInfo.score >= 4
                  ? "var(--accent-emerald)"
                  : coilInfo.score >= 3
                    ? "#f49d0d"
                    : "var(--text-secondary)",
              flexShrink: 0,
            }}
          >
            {coilInfo.score}/5
          </span>
          <span
            style={{
              fontSize: "8.5px",
              fontWeight: 800,
              letterSpacing: "0.03em",
              padding: "1px 4px",
              borderRadius: "3px",
              background: coilInfo.badgeBg,
              color: coilInfo.badgeColor,
              border: `1px solid ${coilInfo.badgeBorder}`,
              whiteSpace: "nowrap",
              textOverflow: "ellipsis",
              overflow: "hidden",
            }}
          >
            {coilInfo.shortLabel}
          </span>
        </div>

        {/* Fresh Coil Status on the right */}
        <span
          style={{
            fontWeight: 700,
            whiteSpace: "nowrap",
            flexShrink: 0,
            color:
              opp.radar_status === "IN_ACTIVE_TRADE" || opp.radar_status === "AT_ENTRY_ZONE"
                ? "var(--accent-emerald)"
                : passCount < totalCount
                  ? "#f49d0d"
                  : "#60a5fa",
          }}
        >
          {(opp.radar_status_label || "FRESH COIL").replace(/^[^\w\s]+\s*/, "")}
        </span>
      </div>
    </div>
  );
});

export interface SidebarWatchlistEpisode {
  episode_id: string;
  symbol: string;
  direction: string;
  setup_label: string;
  execution_mode: string;
  score: number;
  tick_size: string;
  published_at: string;
  expires_at: string;
  remaining_seconds: number;
  signal_price: number;
  entry_price: number;
  trigger_price: number | null;
  stop_price: number;
  target_1: number;
  target_2: number | null;
  target_3: number | null;
  poc_price: number | null;
  vah_price: number | null;
  val_price: number | null;
  status: string;
  radar_presence: string;
  radar_status_label: string;
  eviction_reason: string | null;
  soft_gate_summary: string | null;
  checklist: { title: string; passed: boolean; status?: "passed" | "failed" | "unknown"; detail: string }[];
  gates_passed: number;
  gates_total: number;
  last_price: number;
  current_return_pct: number;
  peak_mfe_pct: number;
  worst_mae_pct: number;
  leadership_flow?: LeadershipFlowMetrics | null;
  watchlist_readiness?: {
    attention?: string;
    watch_stage: "ON_RADAR" | "ARMED_G2_CONFIRMATION" | "MONITORING_ONLY" | "RESOLVED" | string;
    g2_supported_family: boolean;
    readiness_blocker: string | null;
    readiness_blocker_label: string;
    post_trigger_t1_rr_net: number | null;
    low_post_trigger_payoff: boolean;
  };
}

export interface UniverseToken {
  symbol: string;
  base_asset: string;
  quote_asset: string;
  tick_size: string;
}

type SidebarFilter = "ALL" | "LONGS" | "SHORTS" | "WATCHLIST";

const PbuEpisodeCard = memo(function PbuEpisodeCard({
  ep,
  isSelected,
  livePrice,
}: {
  ep: PbuShadowEpisode;
  isSelected: boolean;
  livePrice?: number;
}) {
  const isTierA = ep.conviction_tier === "tier_a";
  const displayPrice =
    livePrice !== undefined && Number.isFinite(livePrice) && livePrice > 0
      ? livePrice
      : ep.latest_price;
  const liveReturn =
    ep.entry_price > 0 && displayPrice > 0
      ? ((ep.entry_price - displayPrice) / ep.entry_price) * 100
      : ep.current_return_pct;
  const gatesPassed = ep.gates_passed ?? 0;
  const gatesTotal = ep.gates_total ?? 5;
  const trackShort =
    ep.track === "fast_blowoff_failure"
      ? "FAST BLOWOFF"
      : ep.track === "pre_loser_trend_break"
        ? "PRE-LOSER BREAK"
        : "HTF FAILED RETEST";
  const triggerPrice = pbuBreakdownLevel(ep);

  return (
    <Link
      href={pbuEpisodeHref(ep.episode_id)}
      scroll={false}
      data-candidate-nav-id={pbuActiveNavId(ep.episode_id)}
      aria-current={isSelected ? "true" : undefined}
      style={{
        display: "block",
        padding: "11px 13px",
        borderRadius: "10px",
        marginBottom: "8px",
        cursor: "pointer",
        textDecoration: "none",
        background: isSelected ? "var(--bg-card-active)" : "var(--bg-card)",
        border: `1px solid ${isSelected ? "var(--accent-crimson)" : "var(--border-subtle)"}`,
        transition: "all 0.15s ease",
      }}
    >
      {/* Row 1: Symbol + SHORT + PBU Verification Icon + Return */}
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "6px" }}>
        <div style={{ display: "flex", alignItems: "center", gap: "5px", minWidth: 0, flexWrap: "wrap" }}>
          <span style={{ fontWeight: 800, fontSize: "13.5px", color: "var(--text-primary)" }}>
            {ep.symbol}
          </span>
          <span
            style={{
              fontSize: "9px",
              fontWeight: 800,
              padding: "1px 5px",
              borderRadius: "4px",
              letterSpacing: "0.04em",
              color: "var(--accent-crimson)",
              background: "rgba(239, 68, 68, 0.15)",
              border: "1px solid rgba(239, 68, 68, 0.3)",
            }}
          >
            SHORT
          </span>
          <span
            title={`PBU Verification (${gatesPassed}/${gatesTotal} gates)`}
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: "3px",
              fontSize: "9px",
              fontWeight: 800,
              padding: "1px 5px",
              borderRadius: "4px",
              letterSpacing: "0.04em",
              color: "var(--accent-crimson)",
              background: "rgba(239, 68, 68, 0.15)",
              border: "1px solid rgba(239, 68, 68, 0.3)",
            }}
          >
            <ShieldCheck size={10} /> PBU
          </span>
        </div>
        <span
          title="Directional move from frozen PBU entry"
          style={{
            fontFamily: "var(--font-mono)",
            fontSize: "12px",
            fontWeight: 800,
            color: liveReturn >= 0 ? "var(--accent-emerald)" : "var(--accent-crimson)",
            flexShrink: 0,
          }}
        >
          {liveReturn >= 0 ? "+" : ""}
          {liveReturn.toFixed(2)}%
        </span>
      </div>

      {/* Row 2: Strategy subtitle + Live Price */}
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "baseline",
          marginTop: "5px",
          gap: "8px",
        }}
      >
        <div
          style={{
            fontSize: "10px",
            fontWeight: 600,
            color: "var(--accent-crimson)",
            letterSpacing: "0.03em",
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          PBU · {trackShort}
        </div>
        <span
          style={{
            fontFamily: "var(--font-mono)",
            fontSize: "12.5px",
            fontWeight: 800,
            color: "var(--text-primary)",
            flexShrink: 0,
          }}
        >
          ${formatCandidatePrice(displayPrice, ep.breakdown_trigger?.price_tick)}
        </span>
      </div>

      {/* Row 3: Tier + Trigger / Targets + Graduation Status */}
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          marginTop: "7px",
          paddingTop: "6px",
          borderTop: "1px solid rgba(255, 255, 255, 0.06)",
          gap: "6px",
          fontSize: "10px",
          fontFamily: "var(--font-mono)",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: "5px", minWidth: 0 }}>
          <span
            style={{
              fontSize: "8.5px",
              fontWeight: 800,
              padding: "1px 4px",
              borderRadius: "3px",
              color: isTierA ? "var(--accent-crimson)" : "#cbd5e1",
              background: isTierA ? "rgba(239, 68, 68, 0.15)" : "rgba(148, 163, 184, 0.14)",
              border: `1px solid ${isTierA ? "rgba(239, 68, 68, 0.3)" : "rgba(148, 163, 184, 0.24)"}`,
            }}
          >
            {isTierA ? "TIER A" : "TIER B"}
          </span>
          <span style={{ color: "var(--text-secondary)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
            {triggerPrice !== undefined
              ? `Breakdown $${formatCandidatePrice(triggerPrice, ep.breakdown_trigger?.price_tick)}`
              : "No breakdown level"}
          </span>
        </div>
        <span
          title={pbuWatchlistStatusLabel(ep.watchlist_status)}
          style={{
            fontWeight: 800,
            whiteSpace: "nowrap",
            flexShrink: 0,
            color: "#facc15",
          }}
        >
          ACTIVE PBU
        </span>
      </div>
    </Link>
  );
});

const PbuStageCard = memo(function PbuStageCard({
  item,
  isSelected,
  livePrice,
  onSelect,
}: {
  item: PbuWatchlistStage;
  isSelected: boolean;
  livePrice?: number;
  onSelect: (stage: PbuWatchlistStage) => void;
}) {
  const isStaging = item.stage === "exhaustion_staging";
  const displayPrice =
    livePrice !== undefined && Number.isFinite(livePrice) && livePrice > 0
      ? livePrice
      : item.last_price ?? null;
  const gatesPassed = item.gates_passed ?? (isStaging ? 2 : 0);
  const gatesTotal = item.gates_total ?? 5;

  return (
    <button
      type="button"
      className="pbu-staged-card"
      data-candidate-nav-id={pbuStagedNavId(item.symbol)}
      aria-current={isSelected ? "true" : undefined}
      onClick={() => onSelect(item)}
    >
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "6px" }}>
        <div style={{ display: "flex", alignItems: "center", gap: "5px", minWidth: 0, flexWrap: "wrap" }}>
          <strong style={{ fontSize: "13px", fontWeight: 800, color: "var(--text-primary)" }}>
            {item.symbol}
          </strong>
          <span
            style={{
              fontSize: "9px",
              fontWeight: 800,
              padding: "1px 5px",
              borderRadius: "4px",
              letterSpacing: "0.04em",
              color: "var(--accent-crimson)",
              background: "rgba(239, 68, 68, 0.15)",
              border: "1px solid rgba(239, 68, 68, 0.3)",
            }}
          >
            SHORT
          </span>
          <span
            title={`PBU Watchlist (${gatesPassed}/${gatesTotal} gates)`}
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: "3px",
              fontSize: "9px",
              fontWeight: 800,
              padding: "1px 5px",
              borderRadius: "4px",
              letterSpacing: "0.04em",
              color: "var(--accent-crimson)",
              background: "rgba(239, 68, 68, 0.15)",
              border: "1px solid rgba(239, 68, 68, 0.3)",
            }}
          >
            <ShieldCheck size={10} /> PBU
          </span>
        </div>
        <span
          style={{
            fontSize: "9px",
            fontWeight: 800,
            fontFamily: "var(--font-mono)",
            padding: "1px 5px",
            borderRadius: "4px",
            color: "var(--accent-crimson)",
            background: "rgba(239, 68, 68, 0.15)",
            border: "1px solid rgba(239, 68, 68, 0.3)",
            flexShrink: 0,
          }}
        >
          TIER A
        </span>
      </div>

      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "baseline",
          marginTop: "5px",
          gap: "8px",
        }}
      >
        <span
          style={{
            fontSize: "10px",
            color: "var(--text-secondary)",
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {typeof item.htf_pump_14d_pct === "number" &&
          (typeof item.pre_peak_pump_pct !== "number" || item.htf_pump_14d_pct > item.pre_peak_pump_pct)
            ? `+${item.htf_pump_14d_pct.toFixed(0)}% 14d · `
            : typeof item.pre_peak_pump_pct === "number"
              ? `+${item.pre_peak_pump_pct.toFixed(0)}% pump · `
              : ""}
          {item.reason.replaceAll("_", " ")}
        </span>
        {displayPrice !== null && displayPrice > 0 && (
          <span
            style={{
              fontFamily: "var(--font-mono)",
              fontSize: "12px",
              fontWeight: 700,
              color: "var(--text-primary)",
              flexShrink: 0,
            }}
          >
            ${formatCandidatePrice(displayPrice, item.tick_size)}
          </span>
        )}
      </div>

      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          marginTop: "6px",
          paddingTop: "5px",
          borderTop: "1px solid rgba(255, 255, 255, 0.06)",
          fontSize: "10px",
          fontFamily: "var(--font-mono)",
        }}
      >
        <span style={{ color: "var(--text-muted)" }}>
          {item.projected_trigger && item.projected_trigger > 0
            ? `Est. Trig $${formatCandidatePrice(item.projected_trigger, item.tick_size)}`
            : isStaging
              ? "Awaiting EMA20 retest"
              : "Awaiting HTF bearish stack"}
        </span>
        <span style={{ color: "var(--accent-crimson)", fontWeight: 700 }}>
          STAGED PBU · {gatesPassed}/{gatesTotal}
        </span>
      </div>
    </button>
  );
});

const ST2EpisodeCard = memo(function ST2EpisodeCard({
  ep,
  isSelected,
  livePrice,
  onSelect,
}: {
  ep: ST2Episode;
  isSelected: boolean;
  livePrice?: number;
  onSelect?: (ep: ST2Episode) => void;
}) {
  const displayPrice =
    livePrice !== undefined && Number.isFinite(livePrice) && livePrice > 0
      ? livePrice
      : ep.last_price;
  const liveReturn =
    ep.entry_price > 0
      ? ((displayPrice - ep.entry_price) / ep.entry_price) * 100
      : ep.current_return_pct;

  return (
    <button
      type="button"
      data-candidate-nav-id={st2NavId(ep.episode_id)}
      onClick={() => onSelect?.(ep)}
      style={{
        display: "block",
        width: "100%",
        textAlign: "left",
        padding: "11px 13px",
        borderRadius: "10px",
        marginBottom: "8px",
        cursor: "pointer",
        background: isSelected ? "rgba(56, 189, 248, 0.14)" : "var(--bg-card)",
        border: `1px solid ${isSelected ? "#38bdf8" : "rgba(56, 189, 248, 0.28)"}`,
        transition: "all 0.15s ease",
      }}
    >
      {/* Row 1: Symbol + LONG + ST2 Badge + Live Return */}
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "6px" }}>
        <div style={{ display: "flex", alignItems: "center", gap: "5px", minWidth: 0, flexWrap: "wrap" }}>
          <span style={{ fontWeight: 800, fontSize: "13.5px", color: "var(--text-primary)" }}>
            {ep.symbol}
          </span>
          <span
            style={{
              fontSize: "9px",
              fontWeight: 800,
              padding: "1px 5px",
              borderRadius: "4px",
              letterSpacing: "0.04em",
              color: "var(--accent-emerald)",
              background: "rgba(16, 185, 129, 0.15)",
              border: "1px solid rgba(16, 185, 129, 0.3)",
            }}
          >
            LONG
          </span>
          <span
            title={`ST2 Momentum (Beta) · #1 of ${ep.pool_size} · RS6 +${ep.rs6_pp.toFixed(2)}pp`}
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: "3px",
              fontSize: "9px",
              fontWeight: 800,
              padding: "1px 5px",
              borderRadius: "4px",
              letterSpacing: "0.04em",
              color: "#38bdf8",
              background: "rgba(56, 189, 248, 0.14)",
              border: "1px solid rgba(56, 189, 248, 0.35)",
            }}
          >
            <TrendingUp size={10} /> ST2
          </span>
        </div>
        <span
          title="Directional move from frozen ST2 entry ask"
          style={{
            fontFamily: "var(--font-mono)",
            fontSize: "12px",
            fontWeight: 800,
            color: liveReturn >= 0 ? "var(--accent-emerald)" : "var(--accent-crimson)",
            flexShrink: 0,
          }}
        >
          {liveReturn >= 0 ? "+" : ""}
          {liveReturn.toFixed(2)}%
        </span>
      </div>

      {/* Row 2: ST2 Rank/RS6 + Live Price */}
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          gap: "8px",
          marginTop: "4px",
        }}
      >
        <div
          style={{
            fontSize: "10px",
            fontWeight: 600,
            color: "#38bdf8",
            letterSpacing: "0.03em",
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          ST2 · #1/{ep.pool_size} · RS6 +{ep.rs6_pp.toFixed(1)}pp
        </div>
        <span
          style={{
            fontFamily: "var(--font-mono)",
            fontSize: "12.5px",
            fontWeight: 800,
            color: "var(--text-primary)",
            flexShrink: 0,
          }}
        >
          ${formatCandidatePrice(displayPrice)}
        </span>
      </div>

      {/* Row 3: Bracket summary + Remaining 24h */}
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          gap: "6px",
          marginTop: "6px",
          fontSize: "10px",
          fontFamily: "var(--font-mono)",
        }}
      >
        <span style={{ color: "var(--text-muted)" }}>
          T1 ${formatCandidatePrice(ep.target_price)} · SL -{ep.stop_distance_pct.toFixed(1)}%
        </span>
        <span style={{ color: "#38bdf8", fontWeight: 700 }}>
          {formatSt2Remaining(ep.expires_at, ep.remaining_seconds)} left
        </span>
      </div>
    </button>
  );
});

export interface CandidateSidebarProps {
  opportunities: Opportunity[];
  watchlistEpisodes?: SidebarWatchlistEpisode[];
  shadowShorts?: PbuShadowEpisode[];
  pbuWatchlistStages?: PbuWatchlistStage[];
  st2Momentum?: ST2Episode[];
  selectedPbuId?: string | null;
  selectedPbuStageSymbol?: string | null;
  selectedSt2Id?: string | null;
  openShorts?: boolean;
  universeTokens?: UniverseToken[];
  activeSymbol: string;
  onSelect: (opp: Opportunity) => void;
  onSelectWatchlist?: (ep: SidebarWatchlistEpisode) => void;
  onSelectPbuStage?: (stage: PbuWatchlistStage) => void;
  onSelectSt2?: (ep: ST2Episode) => void;
  onInspectSymbol?: (symbol: string) => void;
  livePrices?: Record<string, number>;
  radarQuotes?: Record<string, RadarQuote>;
  radarQuotesClock?: number;
  priceChanges24h?: Record<string, number>;
}

function CandidateSidebar({
  opportunities,
  watchlistEpisodes = [],
  shadowShorts = [],
  st2Momentum = [],
  selectedPbuId,
  selectedPbuStageSymbol,
  selectedSt2Id,
  openShorts,
  universeTokens = [],
  activeSymbol,
  onSelect,
  onSelectWatchlist,
  onSelectPbuStage,
  onSelectSt2,
  onInspectSymbol,
  livePrices,
  radarQuotes,
  radarQuotesClock,
  priceChanges24h,
}: CandidateSidebarProps) {
  const router = useRouter();
  const [quoteTickNow, setQuoteTickNow] = useState(() => Date.now());
  useEffect(() => {
    if (opportunities.length === 0 && watchlistEpisodes.length === 0) return;
    const intervalMs = opportunities.length > 0 ? 2000 : 30000;
    const timer = setInterval(() => setQuoteTickNow(Date.now()), intervalMs);
    return () => clearInterval(timer);
  }, [opportunities.length, watchlistEpisodes.length]);
  const quoteNow = Math.max(quoteTickNow, radarQuotesClock ?? 0);
  const [search, setSearch] = useState("");
  const [manualFilter, setManualFilter] = useState<SidebarFilter | null>(null);
  const [showSecondaryWatchlist, setShowSecondaryWatchlist] = useState(false);
  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const listContainerRef = useRef<HTMLDivElement | null>(null);
  const pendingScrollNavIdRef = useRef<string | null>(null);

  const normalizedQuery = search.trim().toLowerCase();
  const isSearching = normalizedQuery.length > 0;

  // Strict client-side disjointness guard: never duplicate live 5/5 Radar symbols inside Watchlist
  const disjointWatchlist = useMemo(() => {
    const radarSymbols = new Set(opportunities.map((o) => o.symbol.toUpperCase()));
    return watchlistEpisodes.filter((ep) => !radarSymbols.has(ep.symbol.toUpperCase()));
  }, [opportunities, watchlistEpisodes]);

  // Display-only Watchlist view: show Armed G2 coils (including thin-staging-payoff coils)
  // in the Watchlist tab and omit non-G2 Monitoring-Only cards from the Watchlist UI.
  const armedWatchlist = useMemo(
    () => disjointWatchlist.filter(isArmedOrRadarWatchEpisode),
    [disjointWatchlist],
  );

  // Watchlist sidebar shows Active Confirmed PBU shorts only; staged PBU candidates
  // remain in the dedicated Shadow Short Watch section on /watchlist.
  const pbuCards = useMemo(() => rankPbuWatchlistCards(
    shadowShorts,
    [],
    opportunities.map((opportunity) => opportunity.symbol),
  ), [opportunities, shadowShorts]);

  const disjointSt2 = useMemo(
    () =>
      filterDisjointActiveSt2Episodes(
        st2Momentum,
        opportunities.map((opportunity) => opportunity.symbol),
      ),
    [opportunities, st2Momentum],
  );

  const selectedPbuIsWatchlist = Boolean(
    selectedPbuStageSymbol ||
      (selectedPbuId && pbuCards.some((card) => card.kind === "active" && card.episode.episode_id === selectedPbuId)),
  );
  const selectedSt2IsWatchlist = Boolean(
    selectedSt2Id && disjointSt2.some((ep) => ep.episode_id === selectedSt2Id),
  );
  const filter: SidebarFilter = manualFilter ?? (
    selectedPbuIsWatchlist || selectedSt2IsWatchlist
      ? "WATCHLIST"
      : selectedPbuId || openShorts
        ? "SHORTS"
        : opportunities.length === 0
          && (disjointWatchlist.length > 0 || pbuCards.length > 0 || disjointSt2.length > 0)
          ? "WATCHLIST"
          : "ALL"
  );

  // Memoize counts across the 4 main tabs (All/Longs/Shorts = ON-RADAR only; Watchlist = single unified Watchlist)
  const counts = useMemo(() => {
    let longs = 0;
    let radarShorts5of5 = 0;
    for (let i = 0; i < opportunities.length; i++) {
      if (opportunities[i].direction?.toLowerCase() === "short") {
        radarShorts5of5++;
      } else {
        longs++;
      }
    }
    return {
      all: opportunities.length,
      longs,
      shorts: radarShorts5of5,
      watchlist: armedWatchlist.length + pbuCards.length + disjointSt2.length,
    };
  }, [
    opportunities,
    armedWatchlist.length,
    pbuCards.length,
    disjointSt2.length,
  ]);

  // Filtered 5/5 Radar opportunities
  const filteredOpps = useMemo(() => {
    if (!isSearching && filter === "WATCHLIST") return [];
    return opportunities.filter((opp) => {
      if (normalizedQuery) {
        const sym = opp.symbol.toLowerCase();
        const base = (opp.base_asset || "").toLowerCase();
        return sym.includes(normalizedQuery) || base.includes(normalizedQuery);
      }
      const isShort = opp.direction?.toLowerCase() === "short";
      if (filter === "LONGS") return !isShort;
      if (filter === "SHORTS") return isShort;
      return true;
    });
  }, [opportunities, normalizedQuery, isSearching, filter]);

  // Filtered Watchlist episodes:
  // - In the Watchlist tab, show Armed G2 coils split into Focus (near-trigger, non-LAGGARD)
  //   and a collapsible Base Watch & Laggards drawer (Scout monitors all Armed coils regardless).
  // - While searching, search across all disjointWatchlist episodes so any symbol remains findable.
  const filteredWatchlist = useMemo(() => {
    if (!isSearching && filter !== "WATCHLIST") return [];
    const source = isSearching ? disjointWatchlist : armedWatchlist;
    return source.filter((ep) =>
      normalizedQuery ? ep.symbol.toLowerCase().includes(normalizedQuery) : true,
    );
  }, [disjointWatchlist, armedWatchlist, normalizedQuery, isSearching, filter]);

  const { focus: focusWatchlist, secondary: secondaryWatchlist } = useMemo(
    () => (
      isSearching
        ? { focus: filteredWatchlist, secondary: [] }
        : partitionWatchlistFocus(filteredWatchlist, quoteNow)
    ),
    [filteredWatchlist, isSearching, quoteNow],
  );

  const selectedInSecondaryWatchlist = useMemo(
    () =>
      !isSearching
      && !selectedPbuId
      && !selectedPbuStageSymbol
      && !selectedSt2Id
      && secondaryWatchlist.some((ep) => ep.symbol.toUpperCase() === activeSymbol.toUpperCase()),
    [isSearching, selectedPbuId, selectedPbuStageSymbol, selectedSt2Id, secondaryWatchlist, activeSymbol],
  );

  const secondaryWatchlistExpanded =
    showSecondaryWatchlist || focusWatchlist.length === 0 || selectedInSecondaryWatchlist;

  const visibleWatchlist = useMemo(
    () => (secondaryWatchlistExpanded ? [...focusWatchlist, ...secondaryWatchlist] : focusWatchlist),
    [focusWatchlist, secondaryWatchlist, secondaryWatchlistExpanded],
  );

  const filteredPbuCards = useMemo(() => {
    if (!isSearching && filter !== "WATCHLIST") return [];
    return pbuCards.filter((card) => card.symbol.toLowerCase().includes(normalizedQuery)
      || (card.kind === "active" && card.episode.base_asset.toLowerCase().includes(normalizedQuery)));
  }, [pbuCards, normalizedQuery, isSearching, filter]);

  const filteredSt2Cards = useMemo(() => {
    if (!isSearching && filter !== "WATCHLIST") return [];
    return disjointSt2.filter((ep) =>
      normalizedQuery ? ep.symbol.toLowerCase().includes(normalizedQuery) : true,
    );
  }, [disjointSt2, normalizedQuery, isSearching, filter]);

  // Global search across the Binance USD-M Futures token universe (excluding Radar/Watchlist duplicates)
  const filteredUniverse = useMemo(() => {
    if (!isSearching || universeTokens.length === 0) return [];
    const seen = new Set<string>();
    for (const opp of opportunities) seen.add(opp.symbol.toUpperCase());
    for (const ep of disjointWatchlist) seen.add(ep.symbol.toUpperCase());
    for (const card of pbuCards) seen.add(card.symbol.toUpperCase());
    for (const st2 of disjointSt2) seen.add(st2.symbol.toUpperCase());

    const matches: { token: UniverseToken; rank: number }[] = [];
    for (const token of universeTokens) {
      const symUpper = token.symbol.toUpperCase();
      if (seen.has(symUpper)) continue;
      const sym = symUpper.toLowerCase();
      const base = token.base_asset.toLowerCase();
      if (base === normalizedQuery || sym === normalizedQuery) {
        matches.push({ token, rank: 0 });
      } else if (base.startsWith(normalizedQuery) || sym.startsWith(normalizedQuery)) {
        matches.push({ token, rank: 1 });
      } else if (sym.includes(normalizedQuery) || base.includes(normalizedQuery)) {
        matches.push({ token, rank: 2 });
      }
    }
    matches.sort((a, b) => a.rank - b.rank || a.token.symbol.localeCompare(b.token.symbol));
    return matches.slice(0, 30).map((m) => m.token);
  }, [isSearching, normalizedQuery, universeTokens, opportunities, disjointWatchlist, pbuCards, disjointSt2]);

  const handleSelectStage = useCallback(
    (stage: PbuWatchlistStage) => {
      if (onSelectPbuStage) {
        onSelectPbuStage(stage);
      } else {
        onInspectSymbol?.(stage.symbol);
      }
    },
    [onSelectPbuStage, onInspectSymbol],
  );

  const navigableItems = useMemo(() => {
    type NavItem =
      | { id: string; isSelected: boolean; select: () => void }
      | never;
    const items: NavItem[] = [];
    const activeUpper = activeSymbol.toUpperCase();
    const hasSpecialSelection = Boolean(selectedPbuId || selectedPbuStageSymbol || selectedSt2Id);

    for (const opp of filteredOpps) {
      items.push({
        id: oppNavId(opp.symbol),
        isSelected: !hasSpecialSelection && opp.symbol.toUpperCase() === activeUpper,
        select: () => onSelect(opp),
      });
    }

    for (const ep of filteredSt2Cards) {
      items.push({
        id: st2NavId(ep.episode_id),
        isSelected: Boolean(selectedSt2Id && selectedSt2Id === ep.episode_id),
        select: () => {
          if (onSelectSt2) {
            onSelectSt2(ep);
          } else {
            router.replace(st2EpisodeHref(ep.episode_id), { scroll: false });
          }
        },
      });
    }

    for (const ep of visibleWatchlist) {
      items.push({
        id: watchlistNavId(ep.episode_id),
        isSelected: !hasSpecialSelection && ep.symbol.toUpperCase() === activeUpper,
        select: () => {
          onSelectWatchlist?.(ep);
        },
      });
    }

    for (const card of filteredPbuCards) {
      if (card.kind === "active") {
        items.push({
          id: pbuActiveNavId(card.episode.episode_id),
          isSelected: Boolean(selectedPbuId && selectedPbuId === card.episode.episode_id),
          select: () => {
            router.replace(pbuEpisodeHref(card.episode.episode_id), { scroll: false });
          },
        });
      } else {
        items.push({
          id: pbuStagedNavId(card.symbol),
          isSelected: Boolean(
            !selectedPbuId &&
              selectedPbuStageSymbol &&
              selectedPbuStageSymbol.toUpperCase() === card.symbol.toUpperCase(),
          ),
          select: () => handleSelectStage(card.stage),
        });
      }
    }

    for (const token of filteredUniverse) {
      items.push({
        id: universeNavId(token.symbol),
        isSelected: !hasSpecialSelection && token.symbol.toUpperCase() === activeUpper,
        select: () => {
          onInspectSymbol?.(token.symbol);
        },
      });
    }

    return items;
  }, [
    activeSymbol,
    selectedPbuId,
    selectedPbuStageSymbol,
    selectedSt2Id,
    filteredOpps,
    filteredSt2Cards,
    visibleWatchlist,
    filteredPbuCards,
    filteredUniverse,
    onSelect,
    onSelectSt2,
    onSelectWatchlist,
    router,
    handleSelectStage,
    onInspectSymbol,
  ]);

  const scrollCardIntoView = useCallback((navId: string) => {
    const container = listContainerRef.current;
    if (!container) return;
    const nodes = container.querySelectorAll<HTMLElement>("[data-candidate-nav-id]");
    for (const node of nodes) {
      if (node.dataset.candidateNavId === navId) {
        node.scrollIntoView({ block: "nearest" });
        break;
      }
    }
  }, []);

  const selectedNavId = useMemo(
    () => navigableItems.find((item) => item.isSelected)?.id ?? null,
    [navigableItems],
  );

  useEffect(() => {
    const pendingId = pendingScrollNavIdRef.current;
    if (!pendingId) return;
    if (selectedNavId === pendingId) {
      scrollCardIntoView(pendingId);
      pendingScrollNavIdRef.current = null;
    }
  }, [selectedNavId, scrollCardIntoView]);

  useEffect(() => {
    const handleWindowKeyDown = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const direction = shouldHandleCandidateArrowKey({
        key: e.key,
        altKey: e.altKey,
        ctrlKey: e.ctrlKey,
        metaKey: e.metaKey,
        shiftKey: e.shiftKey,
        defaultPrevented: e.defaultPrevented,
        targetTagName: target?.tagName ?? null,
        targetIsContentEditable: Boolean(target?.isContentEditable),
        isSidebarSearchInput: Boolean(searchInputRef.current && target === searchInputRef.current),
        hasOpenModal: Boolean(document.querySelector('[role="dialog"][aria-modal="true"]')),
      });
      if (!direction || navigableItems.length === 0) return;

      const currentIndex = navigableItems.findIndex((item) => item.isSelected);
      const nextIndex = resolveNextCandidateIndex(currentIndex, navigableItems.length, direction);
      e.preventDefault();
      if (nextIndex === null) return;

      const targetItem = navigableItems[nextIndex];
      if (!targetItem) return;

      // Preserve the active tab when keyboard-stepping across mixed Watchlist card types
      if (manualFilter === null && !isSearching) {
        setManualFilter(filter);
      }

      pendingScrollNavIdRef.current = targetItem.id;
      scrollCardIntoView(targetItem.id);
      targetItem.select();
    };

    window.addEventListener("keydown", handleWindowKeyDown);
    return () => window.removeEventListener("keydown", handleWindowKeyDown);
  }, [navigableItems, manualFilter, isSearching, filter, scrollCardIntoView]);

  const renderPbuCards = () => filteredPbuCards.map((card) => (
    card.kind === "active" ? (
      <PbuEpisodeCard
        key={card.episode.episode_id}
        ep={card.episode}
        isSelected={card.episode.episode_id === selectedPbuId}
        livePrice={livePrices?.[card.symbol]}
      />
    ) : (
      <PbuStageCard
        key={card.symbol}
        item={card.stage}
        isSelected={selectedPbuStageSymbol?.toUpperCase() === card.symbol.toUpperCase()}
        livePrice={livePrices?.[card.symbol]}
        onSelect={handleSelectStage}
      />
    )
  ));

  const renderSt2Cards = () =>
    filteredSt2Cards.map((ep) => (
      <ST2EpisodeCard
        key={ep.episode_id}
        ep={ep}
        isSelected={selectedSt2Id === ep.episode_id}
        livePrice={livePrices?.[ep.symbol]}
        onSelect={(selected) => {
          if (onSelectSt2) {
            onSelectSt2(selected);
          } else {
            router.push(st2EpisodeHref(selected.episode_id), { scroll: false });
          }
        }}
      />
    ));

  const handleSearchKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLInputElement>) => {
      if (e.key === "Escape") {
        setSearch("");
        return;
      }
      if (e.key === "Enter" && isSearching) {
        if (filteredOpps.length > 0) {
          onSelect(filteredOpps[0]);
        } else if (filteredSt2Cards.length > 0) {
          if (onSelectSt2) onSelectSt2(filteredSt2Cards[0]);
          else router.push(st2EpisodeHref(filteredSt2Cards[0].episode_id), { scroll: false });
        } else if (filteredWatchlist.length > 0 && onSelectWatchlist) {
          onSelectWatchlist(filteredWatchlist[0]);
        } else if (filteredPbuCards.length > 0) {
          const card = filteredPbuCards[0];
          if (card.kind === "active") router.push(pbuEpisodeHref(card.episode.episode_id), { scroll: false });
          else handleSelectStage(card.stage);
        } else if (filteredUniverse.length > 0 && onInspectSymbol) {
          onInspectSymbol(filteredUniverse[0].symbol);
        }
      }
    },
    [
      isSearching,
      filteredOpps,
      filteredSt2Cards,
      filteredWatchlist,
      filteredPbuCards,
      router,
      filteredUniverse,
      onSelect,
      onSelectSt2,
      onSelectWatchlist,
      handleSelectStage,
      onInspectSymbol,
    ],
  );

  const renderWatchlistEpisodeCard = (ep: SidebarWatchlistEpisode) => {
    const isShort = ep.direction?.toLowerCase() === "short";
    const isUnknownTelemetry = isTransientUnknownTelemetryEpisode(ep);
    const isMonitoringOnly =
      isUnknownTelemetry || ep.watchlist_readiness?.watch_stage === "MONITORING_ONLY";
    const isPreIgnition =
      !isMonitoringOnly && (ep.radar_status_label === "PRE-IGNITION COIL" || ep.gates_passed === ep.gates_total);
    const isSelected = !selectedPbuId && !selectedPbuStageSymbol && !selectedSt2Id && ep.symbol.toUpperCase() === activeSymbol.toUpperCase();
    const livePx = livePrices?.[ep.symbol] ?? ep.last_price;
    const liveRet =
      ep.signal_price > 0
        ? (isShort ? -1 : 1) * ((livePx - ep.signal_price) / ep.signal_price) * 100
        : ep.current_return_pct;
    const effectiveMfe = Math.max(ep.peak_mfe_pct, liveRet);

    return (
      <div
        key={ep.episode_id}
        data-candidate-nav-id={watchlistNavId(ep.episode_id)}
        onClick={() => onSelectWatchlist?.(ep)}
        style={{
          padding: "11px 12px",
          borderRadius: "10px",
          marginBottom: "8px",
          cursor: "pointer",
          background: isSelected
            ? "rgba(250, 204, 21, 0.11)"
            : "rgba(255, 255, 255, 0.025)",
          border: `1px solid ${
            isSelected
              ? "rgba(250, 204, 21, 0.55)"
              : "rgba(250, 204, 21, 0.2)"
          }`,
          transition: "all 0.15s ease",
        }}
      >
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "6px" }}>
          <div style={{ display: "flex", alignItems: "center", gap: "5px", minWidth: 0, flexWrap: "wrap" }}>
            <span style={{ fontWeight: 800, fontSize: "13px", color: "#ffffff" }}>
              {ep.symbol}
            </span>
            <span
              style={{
                fontSize: "9px",
                fontWeight: 800,
                padding: "1px 5px",
                borderRadius: "4px",
                color: isShort ? "var(--accent-crimson)" : "var(--accent-emerald)",
                background: isShort
                  ? "rgba(239, 68, 68, 0.15)"
                  : "rgba(16, 185, 129, 0.15)",
                border: `1px solid ${isShort ? "rgba(239, 68, 68, 0.3)" : "rgba(16, 185, 129, 0.3)"}`,
              }}
            >
              {ep.direction.toUpperCase()}
            </span>
            <span
              style={{
                display: "inline-flex",
                alignItems: "center",
                gap: "3px",
                fontSize: "9px",
                fontWeight: 800,
                padding: "1px 5px",
                borderRadius: "4px",
                color: isPreIgnition ? "#10b981" : "#facc15",
                background: isPreIgnition
                  ? "rgba(16, 185, 129, 0.14)"
                  : "rgba(250, 204, 21, 0.14)",
                border: `1px solid ${isPreIgnition ? "rgba(16, 185, 129, 0.35)" : "rgba(250, 204, 21, 0.35)"}`,
              }}
            >
              <ShieldCheck size={10} /> {formatWatchlistGateBadge(ep)}
            </span>
            {!isMonitoringOnly && ep.watchlist_readiness?.attention && (() => {
              const att = ep.watchlist_readiness.attention;
              const meta: Record<string, { label: string; color: string; bg: string; border: string }> = {
                NEAR_VIABLE_TRIGGER: {
                  label: "Near trigger",
                  color: "#10b981",
                  bg: "rgba(16, 185, 129, 0.14)",
                  border: "rgba(16, 185, 129, 0.35)",
                },
                AWAITING_PULLBACK: {
                  label: "Pullback watch",
                  color: "#38bdf8",
                  bg: "rgba(56, 189, 248, 0.14)",
                  border: "rgba(56, 189, 248, 0.35)",
                },
                BUILDING_BASE: {
                  label: "Building base",
                  color: "#cbd5e1",
                  bg: "rgba(148, 163, 184, 0.12)",
                  border: "rgba(148, 163, 184, 0.28)",
                },
                BELOW_BOOK_REQUIREMENTS: {
                  label: "Low liq / spread",
                  color: "#f59e0b",
                  bg: "rgba(245, 158, 11, 0.12)",
                  border: "rgba(245, 158, 11, 0.30)",
                },
                INSUFFICIENT_PAYOFF_ROOM: {
                  label: "Tight room",
                  color: "#f59e0b",
                  bg: "rgba(245, 158, 11, 0.12)",
                  border: "rgba(245, 158, 11, 0.30)",
                },
                AWAITING_FRESH_BOOK: {
                  label: "Quote pending",
                  color: "#94a3b8",
                  bg: "rgba(148, 163, 184, 0.10)",
                  border: "rgba(148, 163, 184, 0.22)",
                },
              };
              const style = meta[att];
              if (!style) return null;
              return (
                <span
                  style={{
                    fontSize: "8.5px",
                    fontWeight: 700,
                    padding: "1px 5px",
                    borderRadius: "4px",
                    color: style.color,
                    background: style.bg,
                    border: `1px solid ${style.border}`,
                  }}
                >
                  {style.label}
                </span>
              );
            })()}
            {isMonitoringOnly && (
              <span
                style={{
                  fontSize: "8.5px",
                  fontWeight: 700,
                  padding: "1px 4px",
                  borderRadius: "4px",
                  color: "#facc15",
                  background: "rgba(250, 204, 21, 0.10)",
                  border: "1px solid rgba(250, 204, 21, 0.28)",
                }}
              >
                MON
              </span>
            )}
          </div>
          <span
            style={{
              fontFamily: "var(--font-mono)",
              fontSize: "12px",
              fontWeight: 800,
              color: liveRet >= 0 ? "#10b981" : "#f87171",
            }}
          >
            {liveRet >= 0 ? "+" : ""}
            {liveRet.toFixed(2)}%
          </span>
        </div>

        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            marginTop: "5px",
            fontSize: "11px",
            fontFamily: "var(--font-mono)",
          }}
        >
          <span style={{ color: "#e2e8f0", fontWeight: 700 }}>
            ${formatCandidatePrice(livePx, ep.tick_size)}
          </span>
          <span style={{ color: "#10b981", fontSize: "10px", fontWeight: 700 }}>
            MFE {effectiveMfe >= 0 ? "+" : ""}
            {effectiveMfe.toFixed(1)}%
          </span>
        </div>

        {ep.leadership_flow && isLeadershipFlowFresh(ep.leadership_flow, quoteNow) && (
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: "5px",
              marginTop: "4px",
              fontSize: "9.5px",
              fontFamily: "var(--font-mono)",
              color: "#94a3b8",
              whiteSpace: "nowrap",
              overflow: "hidden",
              textOverflow: "ellipsis",
            }}
            title={`Market-Leadership + Smart-Money Flow ${ep.leadership_flow.score.toFixed(1)} (${ep.leadership_flow.tier})${ep.leadership_flow.rs6_pp != null ? ` · RS6 ${ep.leadership_flow.rs6_pp >= 0 ? "+" : ""}${ep.leadership_flow.rs6_pp.toFixed(1)}pp` : ""} · VA1 ${ep.leadership_flow.va1.toFixed(1)}× · VA6 ${ep.leadership_flow.va6.toFixed(1)}×`}
          >
            <span
              style={{
                fontWeight: 800,
                color:
                  ep.leadership_flow.score >= 75
                    ? "#10b981"
                    : ep.leadership_flow.score >= 60
                      ? "#38bdf8"
                      : "#f49d0d",
              }}
            >
              FLOW {ep.leadership_flow.score.toFixed(0)}
            </span>
            {ep.leadership_flow.rs6_pp != null && (
              <span>
                · RS6 {ep.leadership_flow.rs6_pp >= 0 ? "+" : ""}
                {ep.leadership_flow.rs6_pp.toFixed(1)}pp
              </span>
            )}
            <span>· VA1 {ep.leadership_flow.va1.toFixed(1)}×</span>
            {ep.leadership_flow.whale_divergence_ratio != null && (
              <span style={{ color: "#38bdf8" }}>
                · W {ep.leadership_flow.whale_divergence_ratio.toFixed(2)}×
              </span>
            )}
          </div>
        )}

        <div
          style={{
            marginTop: "5px",
            fontSize: "10px",
            fontFamily: "var(--font-mono)",
            color: "#94a3b8",
            whiteSpace: "nowrap",
            overflow: "hidden",
            textOverflow: "ellipsis",
          }}
          title={ep.soft_gate_summary || ep.eviction_reason || ""}
        >
          {isShort ? "S1–S5 · " : ""}
          {ep.soft_gate_summary || `Soft exit: ${ep.eviction_reason || "flow dip"}`}
        </div>
      </div>
    );
  };

  const showRadarSection = !isSearching && filter !== "WATCHLIST";
  const showWatchlistSection = !isSearching && filter === "WATCHLIST";
  const totalRadarShown = filteredOpps.length;
  const totalWatchlistShown = filteredWatchlist.length + filteredPbuCards.length + filteredSt2Cards.length;

  return (
    <aside
      className="candidate-sidebar"
      style={{
        width: "320px",
        height: "100%",
        display: "flex",
        flexDirection: "column",
        background: "rgba(11, 15, 25, 0.98)",
        borderRight: "1px solid var(--border-subtle)",
        zIndex: 20,
      }}
    >
      {/* Search Input */}
      <div style={{ padding: "14px 16px 10px", borderBottom: "1px solid var(--border-subtle)" }}>
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: "8px",
            background: "rgba(255, 255, 255, 0.04)",
            border: "1px solid var(--border-subtle)",
            borderRadius: "8px",
            padding: "8px 12px",
          }}
        >
          <Search size={15} style={{ color: "var(--text-muted)", flexShrink: 0 }} />
          <input
            ref={searchInputRef}
            type="text"
            placeholder={
              universeTokens.length > 0
                ? `Search ${universeTokens.length} universe tokens (e.g. BTC, SOL)...`
                : "Search universe tokens (e.g. BTC, SOL)..."
            }
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            onKeyDown={handleSearchKeyDown}
            style={{
              background: "transparent",
              border: "none",
              color: "var(--text-primary)",
              fontSize: "12px",
              fontFamily: "var(--font-main)",
              width: "100%",
              outline: "none",
            }}
          />
          {search && (
            <button
              type="button"
              onClick={() => setSearch("")}
              aria-label="Clear search"
              style={{
                background: "transparent",
                border: "none",
                color: "var(--text-muted)",
                cursor: "pointer",
                padding: 0,
                display: "flex",
                alignItems: "center",
              }}
            >
              <X size={14} />
            </button>
          )}
        </div>

        {/* Top-Level Filter Pills */}
        <div style={{ display: "flex", flexWrap: "wrap", gap: "5px", marginTop: "10px" }}>
          {(["ALL", "LONGS", "SHORTS", "WATCHLIST"] as const).map((tab) => {
            const isTabActive = filter === tab;
            const count =
              tab === "ALL"
                ? counts.all
                : tab === "LONGS"
                  ? counts.longs
                  : tab === "SHORTS"
                    ? counts.shorts
                    : counts.watchlist;

            return (
              <button
                key={tab}
                type="button"
                aria-pressed={isTabActive}
                onClick={() => setManualFilter(tab)}
                style={{
                  background: isTabActive
                    ? tab === "WATCHLIST"
                      ? "rgba(250, 204, 21, 0.16)"
                      : tab === "SHORTS"
                        ? "rgba(239, 68, 68, 0.15)"
                        : "rgba(244, 157, 13, 0.15)"
                    : "transparent",
                  color: isTabActive
                    ? tab === "SHORTS"
                      ? "var(--accent-crimson)"
                      : tab === "LONGS"
                        ? "var(--accent-emerald)"
                        : tab === "WATCHLIST"
                          ? "#facc15"
                          : "#f49d0d"
                    : tab === "WATCHLIST" && counts.watchlist > 0
                      ? "#facc15"
                      : "var(--text-muted)",
                  border: `1px solid ${
                    isTabActive
                      ? tab === "SHORTS"
                        ? "rgba(239, 68, 68, 0.4)"
                        : tab === "LONGS"
                          ? "rgba(16, 185, 129, 0.4)"
                          : tab === "WATCHLIST"
                            ? "rgba(250, 204, 21, 0.5)"
                            : "rgba(244, 157, 13, 0.35)"
                      : tab === "WATCHLIST" && counts.watchlist > 0
                        ? "rgba(250, 204, 21, 0.25)"
                        : "var(--border-subtle)"
                  }`,
                  borderRadius: "6px",
                  padding: "3px 8px",
                  fontSize: "10px",
                  fontWeight: 700,
                  cursor: "pointer",
                  transition: "all 0.15s ease",
                }}
              >
                {tab === "ALL" && `All (${counts.all})`}
                {tab === "LONGS" && `Longs (${count})`}
                {tab === "SHORTS" && `Shorts (${count})`}
                {tab === "WATCHLIST" && `Watchlist (${count})`}
              </button>
            );
          })}
        </div>
      </div>

      {/* Candidate List */}
      <div ref={listContainerRef} className="candidate-list-container" style={{ flex: 1, overflowY: "auto", padding: "10px" }}>
        {isSearching ? (
          totalRadarShown === 0 && totalWatchlistShown === 0 && filteredUniverse.length === 0 ? (
            <div style={{ textAlign: "center", padding: "36px 14px", color: "var(--text-muted)", fontSize: "12px" }}>
              No tokens matching &ldquo;{search.trim()}&rdquo; in universe.
            </div>
          ) : (
            <>
              {totalRadarShown > 0 && (
                <div style={{ marginBottom: "10px" }}>
                  <div
                    style={{
                      fontSize: "10px",
                      fontWeight: 800,
                      letterSpacing: "0.06em",
                      color: "var(--accent-emerald)",
                      marginBottom: "6px",
                      padding: "0 2px",
                    }}
                  >
                    RADAR ({totalRadarShown})
                  </div>
                  {filteredOpps.map((opp) => (
                    <CandidateCard
                      key={opp.symbol}
                      opp={opp}
                      isActive={!selectedPbuId && !selectedPbuStageSymbol && !selectedSt2Id && opp.symbol.toUpperCase() === activeSymbol.toUpperCase()}
                      onSelect={onSelect}
                      price={livePrices?.[opp.symbol]}
                      priceChange24h={priceChanges24h?.[opp.symbol]}
                      radarQuote={radarQuotes?.[opp.symbol]}
                      quoteNow={quoteNow}
                    />
                  ))}
                </div>
              )}

              {totalWatchlistShown > 0 && (
                <div style={{ marginBottom: "10px" }}>
                  <div
                    style={{
                      fontSize: "10px",
                      fontWeight: 800,
                      letterSpacing: "0.06em",
                      color: "#facc15",
                      marginBottom: "6px",
                      padding: "0 2px",
                    }}
                  >
                    WATCHLIST ({totalWatchlistShown})
                  </div>
                  {renderSt2Cards()}
                  {filteredWatchlist.map(renderWatchlistEpisodeCard)}
                  {renderPbuCards()}
                </div>
              )}

              {filteredUniverse.length > 0 && (
                <div>
                  <div
                    style={{
                      fontSize: "10px",
                      fontWeight: 800,
                      letterSpacing: "0.06em",
                      color: "var(--text-muted)",
                      marginBottom: "6px",
                      padding: "0 2px",
                    }}
                  >
                    UNIVERSE ({filteredUniverse.length})
                  </div>
                  {filteredUniverse.map((token) => {
                    const isSelected = !selectedPbuId && !selectedPbuStageSymbol && !selectedSt2Id && token.symbol.toUpperCase() === activeSymbol.toUpperCase();
                    return (
                      <div
                        key={token.symbol}
                        data-candidate-nav-id={universeNavId(token.symbol)}
                        onClick={() => onInspectSymbol?.(token.symbol)}
                        style={{
                          padding: "9px 12px",
                          borderRadius: "8px",
                          marginBottom: "6px",
                          cursor: "pointer",
                          background: isSelected
                            ? "rgba(96, 165, 250, 0.12)"
                            : "rgba(255, 255, 255, 0.025)",
                          border: `1px solid ${
                            isSelected
                              ? "rgba(96, 165, 250, 0.5)"
                              : "var(--border-subtle)"
                          }`,
                          display: "flex",
                          justifyContent: "space-between",
                          alignItems: "center",
                          gap: "8px",
                          transition: "all 0.15s ease",
                        }}
                      >
                        <div style={{ display: "flex", alignItems: "center", gap: "6px", minWidth: 0 }}>
                          <span style={{ fontWeight: 700, fontSize: "12.5px", color: "#ffffff" }}>
                            {token.symbol}
                          </span>
                          <span
                            style={{
                              fontSize: "9px",
                              fontWeight: 700,
                              padding: "1px 5px",
                              borderRadius: "4px",
                              color: "#94a3b8",
                              background: "rgba(148, 163, 184, 0.12)",
                            }}
                          >
                            PERP
                          </span>
                        </div>
                        <span
                          style={{
                            fontSize: "10px",
                            fontFamily: "var(--font-mono)",
                            color: "#60a5fa",
                            fontWeight: 600,
                          }}
                        >
                          Inspect chart
                        </span>
                      </div>
                    );
                  })}
                </div>
              )}
            </>
          )
        ) : (
          <>
            {showRadarSection && (
              <section aria-label={filter === "SHORTS" ? "Radar shorts" : "Radar candidates"}>
                {totalRadarShown === 0 ? (
                  <div style={{ textAlign: "center", padding: "18px 12px", color: "var(--text-muted)", fontSize: "12px" }}>
                    {filter === "SHORTS"
                      ? "No On-Radar shorts right now."
                      : filter === "LONGS"
                        ? "No On-Radar longs right now."
                        : "No tokens on Radar right now."}
                  </div>
                ) : (
                  <>
                    {filteredOpps.map((opp) => (
                      <CandidateCard
                        key={opp.symbol}
                        opp={opp}
                        isActive={!selectedPbuId && !selectedPbuStageSymbol && !selectedSt2Id && opp.symbol.toUpperCase() === activeSymbol.toUpperCase()}
                        onSelect={onSelect}
                        price={livePrices?.[opp.symbol]}
                        priceChange24h={priceChanges24h?.[opp.symbol]}
                        radarQuote={radarQuotes?.[opp.symbol]}
                        quoteNow={quoteNow}
                      />
                    ))}
                  </>
                )}
              </section>
            )}

            {showWatchlistSection && (
              <section aria-label="Main watchlist setups">
                {totalWatchlistShown === 0 ? (
                  <div style={{ textAlign: "center", padding: "22px 14px", color: "var(--text-muted)", fontSize: "11.5px", lineHeight: 1.5 }}>
                    No armed Watchlist setups right now.
                  </div>
                ) : (
                  <>
                    {renderSt2Cards()}
                    {focusWatchlist.length > 0 && secondaryWatchlist.length > 0 && (
                      <div
                        style={{
                          display: "flex",
                          justifyContent: "space-between",
                          alignItems: "center",
                          fontSize: "9.5px",
                          fontWeight: 800,
                          letterSpacing: "0.06em",
                          color: "#10b981",
                          margin: "2px 2px 6px",
                        }}
                      >
                        <span>FOCUS WATCHLIST ({focusWatchlist.length})</span>
                        <span style={{ color: "var(--text-muted)", fontWeight: 600 }}>
                          Near trigger · Non-laggard
                        </span>
                      </div>
                    )}
                    {focusWatchlist.map(renderWatchlistEpisodeCard)}
                    {secondaryWatchlist.length > 0 && (
                      <div style={{ marginTop: focusWatchlist.length > 0 ? "10px" : "0" }}>
                        <button
                          type="button"
                          onClick={() => setShowSecondaryWatchlist((prev) => !prev)}
                          aria-expanded={secondaryWatchlistExpanded}
                          style={{
                            width: "100%",
                            display: "flex",
                            justifyContent: "space-between",
                            alignItems: "center",
                            gap: "6px",
                            padding: "7px 10px",
                            marginBottom: secondaryWatchlistExpanded ? "8px" : "6px",
                            borderRadius: "8px",
                            background: "rgba(148, 163, 184, 0.08)",
                            border: "1px solid rgba(148, 163, 184, 0.22)",
                            color: "#cbd5e1",
                            fontSize: "10px",
                            fontWeight: 700,
                            cursor: "pointer",
                          }}
                        >
                          <span style={{ display: "inline-flex", alignItems: "center", gap: "5px" }}>
                            {secondaryWatchlistExpanded ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                            Base Watch &amp; Laggards ({secondaryWatchlist.length})
                          </span>
                          <span style={{ fontSize: "9px", color: "var(--text-muted)", fontWeight: 600 }}>
                            Scout active · auto-promotes near trigger
                          </span>
                        </button>
                        {secondaryWatchlistExpanded && secondaryWatchlist.map(renderWatchlistEpisodeCard)}
                      </div>
                    )}
                    {renderPbuCards()}
                  </>
                )}
              </section>
            )}
          </>
        )}
      </div>
    </aside>
  );
}

export default memo(CandidateSidebar);
