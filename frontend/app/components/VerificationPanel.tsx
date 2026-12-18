"use client";

import Link from "next/link";
import { useState, useMemo, useCallback, useEffect, useRef, memo } from "react";
import {
  Check,
  X,
  CircleHelp,
  ShieldCheck,
  BookmarkPlus,
  CheckCircle2,
} from "lucide-react";
import { Opportunity } from "./CandidateSidebar";
import RadarLifecycleCard from "./RadarLifecycleCard";
import type { RadarQuote } from "../lib/radarInsights";
import PlanDiagnosticsPanel from "./PlanDiagnosticsPanel";
import { getSupabaseClient } from "../lib/supabaseClient";
import { AccountScope } from "../lib/accountScope";

export interface AdaptedLevels {
  pocPrice?: number;
  vahPrice?: number;
  valPrice?: number;
  entryPrice?: number;
  stopPrice?: number;
  breakoutTrigger?: number;
  targets?: number[];
}

interface VerificationPanelProps {
  opportunity: Opportunity | null;
  onWatchlistAdded?: () => void;
  adaptedLevels?: AdaptedLevels;
  livePrice?: number;
  radarQuote?: RadarQuote;
  radarQuotesClock?: number;
  pbuEpisodeHref?: string;
}

interface ChecklistItemProps {
  title: string;
  passed: boolean;
  status?: "passed" | "failed" | "unknown";
  detail: string;
}

const ChecklistItemRow = memo(function ChecklistItemRow({
  title,
  passed,
  status,
  detail,
}: ChecklistItemProps) {
  const unknown = status === "unknown";
  return (
    <div
      style={{
        display: "flex",
        alignItems: "flex-start",
        gap: "10px",
        padding: "10px 12px",
        borderRadius: "8px",
        background: unknown ? "rgba(244, 157, 13, 0.08)" : passed
          ? "rgba(16, 185, 129, 0.05)"
          : "rgba(239, 68, 68, 0.05)",
        border: `1px solid ${unknown ? "rgba(244, 157, 13, 0.3)" : passed ? "rgba(16, 185, 129, 0.2)" : "rgba(239, 68, 68, 0.2)"}`,
      }}
    >
      <div
        style={{
          width: "20px",
          height: "20px",
          borderRadius: "50%",
          background: unknown ? "rgba(244, 157, 13, 0.08)" : passed
            ? "rgba(16, 185, 129, 0.2)"
            : "rgba(239, 68, 68, 0.2)",
          color: unknown ? "#f49d0d" : passed ? "var(--accent-emerald)" : "var(--accent-crimson)",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          flexShrink: 0,
          marginTop: "1px",
        }}
      >
        {unknown ? (
          <CircleHelp size={13} aria-label="Data unavailable" />
        ) : passed ? (
          <Check size={13} strokeWidth={3} />
        ) : (
          <X size={13} strokeWidth={3} />
        )}
      </div>
      <div>
        <div
          style={{
            fontSize: "12px",
            fontWeight: 700,
            color: unknown ? "#f49d0d" : passed ? "var(--text-primary)" : "var(--accent-crimson)",
          }}
        >
          {title}{unknown ? " — UNKNOWN" : ""}
        </div>
        <div
          style={{
            fontSize: "11px",
            color: "var(--text-muted)",
            marginTop: "2px",
            lineHeight: "1.3",
          }}
        >
          {detail}
        </div>
      </div>
    </div>
  );
});

function getPrecision(
  tickSize?: string | number | null,
  fallbackPrice?: string | number | null,
): number {
  const tick = Number(tickSize);
  if (!isNaN(tick) && tick > 0) {
    return Math.max(2, -Math.floor(Math.log10(tick)));
  }
  const p = Number(fallbackPrice);
  if (!isNaN(p) && p > 0) {
    if (p < 0.0001) return 6;
    if (p < 1) return 4;
    if (p < 10) return 3;
    return 2;
  }
  return 4;
}

function VerificationPanel({
  opportunity,
  onWatchlistAdded,
  adaptedLevels,
  livePrice,
  radarQuote,
  radarQuotesClock,
  pbuEpisodeHref,
}: VerificationPanelProps) {
  const [added, setAdded] = useState(false);
  const [adding, setAdding] = useState(false);
  const [alreadySaved, setAlreadySaved] = useState(false);
  const accountScope = useRef(new AccountScope());

  // Check if the current opportunity is already in the signed-in user's personal watchlist
  // and immediately isolate state across sign-out / account switches.
  useEffect(() => {
    let active = true;
    const supabase = getSupabaseClient();
    const targetSymbol = opportunity?.symbol?.toUpperCase() ?? null;

    const checkSaved = async (explicitUserId?: string | null) => {
      try {
        let uid = explicitUserId;
        if (uid === undefined) {
          const { data: sessionData } = await supabase.auth.getSession();
          uid = sessionData.session?.user?.id ?? null;
          if (!active) return;
          accountScope.current.setIdentity(uid);
        }
        const ticket = accountScope.current.capture();
        if (!uid || !targetSymbol || ticket.userId !== uid) {
          if (active && accountScope.current.isCurrent(ticket)) {
            setAlreadySaved(false);
          }
          return;
        }

        const { data } = await supabase
          .from("user_watchlists")
          .select("symbol")
          .eq("user_id", uid)
          .eq("symbol", targetSymbol)
          .maybeSingle();

        if (active && accountScope.current.isCurrent(ticket)) {
          setAlreadySaved(Boolean(data?.symbol));
        }
      } catch {
        // ignore check failure
      }
    };

    void checkSaved();
    const handleUpdated = () => void checkSaved();
    window.addEventListener("atlas:watchlist-updated", handleUpdated);
    const { data: authListener } = supabase.auth.onAuthStateChange((_event, session) => {
      if (!active) return;
      const nextUid = session?.user?.id ?? null;
      if (accountScope.current.setIdentity(nextUid)) {
        setAlreadySaved(false);
        setAdded(false);
        setAdding(false);
      }
      void checkSaved(nextUid);
    });
    return () => {
      active = false;
      window.removeEventListener("atlas:watchlist-updated", handleUpdated);
      authListener.subscription.unsubscribe();
    };
  }, [opportunity?.symbol]);

  const decimals = useMemo(() => {
    return getPrecision(
      opportunity?.tick_size,
      livePrice ?? opportunity?.current_price,
    );
  }, [opportunity?.tick_size, livePrice, opportunity?.current_price]);

  const checklist = useMemo(() => {
    return opportunity?.checklist || [];
  }, [opportunity?.checklist]);

  const passCount = useMemo(
    () => checklist.filter((c) => c.passed).length,
    [checklist],
  );
  const totalCount = checklist.length || 5;
  const isHighRejection =
    opportunity?.breakout_readiness_status === "HIGH_REJECTION_RISK";
  const isGradeAPlus = passCount === totalCount && !isHighRejection;
  const isShort = opportunity?.direction?.toLowerCase() === "short";
  const isContinuation = opportunity?.setup_label === "BREAKDOWN_RETEST_SHORT";
  const isEarlyRecovery = opportunity?.setup_label === "RECOVERY_RECLAIM_LONG";
  const isKineticReady = opportunity?.breakout_readiness_status === "KINETIC_READY";
  const isFrozenFamilyPlan = isContinuation || isEarlyRecovery;

  // Memoize bracket calculations with locked trigger references and dynamic tick precision
  const bracket = useMemo(() => {
    if (!opportunity) return null;
    const effectiveLevels = isFrozenFamilyPlan ? undefined : adaptedLevels;
    const currentPriceNum = livePrice ?? Number(opportunity.current_price || 0);
    const lockedStopNum = Number(opportunity.radar_trigger_stop || 0);
    const lockedEntryNum = Number(opportunity.radar_trigger_entry || 0);
    const hasLockedTrigger =
      Boolean(opportunity.radar_triggered_at) &&
      Number.isFinite(lockedStopNum) &&
      lockedStopNum > 0 &&
      Number.isFinite(lockedEntryNum) &&
      lockedEntryNum > 0;

    const stopPrice = hasLockedTrigger
      ? lockedStopNum
      : (effectiveLevels?.stopPrice ?? Number(opportunity.suggested_stop || 0));
    const entryPrice =
      hasLockedTrigger && opportunity.radar_trigger_basis === "retest"
        ? lockedEntryNum
        : (effectiveLevels?.entryPrice ??
          Number(opportunity.suggested_entry || opportunity.pullback_entry || 0));
    const triggerPrice =
      hasLockedTrigger && opportunity.radar_trigger_basis === "breakout"
        ? lockedEntryNum
        : (effectiveLevels?.breakoutTrigger ??
          Number(
            opportunity.breakout_trigger ||
              currentPriceNum * (isShort ? 0.975 : 1.025),
          ));
    const rawTargets =
      effectiveLevels?.targets && effectiveLevels.targets.length > 0
        ? effectiveLevels.targets
        : (opportunity.suggested_targets || []).map((t) => Number(t || 0));
    const filteredTargets = hasLockedTrigger
      ? rawTargets.filter((t) =>
          isShort ? t > 0 && t < lockedEntryNum : t > lockedEntryNum,
        )
      : rawTargets;
    const targets = filteredTargets.length > 0 ? filteredTargets : rawTargets;

    return {
      currentPriceNum,
      hasLockedTrigger,
      triggerBasis: opportunity.radar_trigger_basis,
      stopPrice: stopPrice.toFixed(decimals),
      entryPrice: entryPrice.toFixed(decimals),
      triggerPrice: triggerPrice.toFixed(decimals),
      rawTriggerPrice: triggerPrice,
      target1: (targets[0] || 0).toFixed(decimals),
      target2: (targets[1] || 0).toFixed(decimals),
      target3: (targets[2] || 0).toFixed(decimals),
      rawTarget1: targets[0] || currentPriceNum,
      rawTarget2: targets[1] || currentPriceNum,
    };
  }, [opportunity, isShort, isFrozenFamilyPlan, adaptedLevels, livePrice, decimals]);

  const handleAddToWatchlist = useCallback(async () => {
    if (!opportunity || !bracket || adding) return;
    setAdding(true);
    let ticket = accountScope.current.capture();
    try {
      const supabase = getSupabaseClient();
      const { data: sessionData } = await supabase.auth.getSession();
      const uid = sessionData.session?.user?.id ?? null;
      if (!uid) {
        window.dispatchEvent(new CustomEvent("atlas:supabase-auth-required"));
        return;
      }
      accountScope.current.setIdentity(uid);
      ticket = accountScope.current.capture();
      if (ticket.userId !== uid) return;

      const nowIso = new Date().toISOString();
      const triggerNum = Number(
        isShort
          ? opportunity.breakout_trigger || bracket.currentPriceNum
          : opportunity.breakout_trigger ||
              bracket.rawTarget1 ||
              bracket.currentPriceNum,
      );
      const supportNum = Number(
        opportunity.poc_price ||
          opportunity.suggested_entry ||
          bracket.currentPriceNum,
      );
      const rowPayload = {
        user_id: uid,
        symbol: opportunity.symbol.toUpperCase(),
        name: opportunity.base_asset || opportunity.symbol.replace(/USDT$/, "").replace(/USDC$/, ""),
        sector: "Layer 1 / DeFi",
        stage: isShort
          ? opportunity.setup_label.includes("UTAD")
            ? "Phase C: UTAD Distribution Short"
            : "Phase D: Breakdown Coil Short"
          : opportunity.setup_label.includes("VCP")
            ? "VCP: Volatility Compression"
            : "Phase C: Spring / Shakeout Test",
        timeframe: "1–3 Days",
        current_price: bracket.currentPriceNum,
        trigger_price: triggerNum,
        support_price: supportNum,
        invalidation_price: Number(opportunity.suggested_stop || bracket.stopPrice),
        target_1: Number(bracket.rawTarget1),
        target_2: Number(bracket.rawTarget2),
        distance_to_trigger_pct: Number(
          triggerNum > 0 && bracket.currentPriceNum > 0
            ? Math.abs(((triggerNum - bracket.currentPriceNum) / bracket.currentPriceNum) * 100).toFixed(2)
            : 2.5,
        ),
        score: Number(opportunity.score),
        thesis: (opportunity.rationale || []).join(" | ") || "Institutional pre-breakout accumulation setup.",
        checklist_passed: passCount,
        checklist_total: totalCount,
        priority: isGradeAPlus ? "HIGH" : "MEDIUM",
        notes: `Saved from Radar Screener. 7d OI: ${opportunity.oi_change_7d_pct || "N/A"}.`,
        updated_at: nowIso,
      };

      const { error } = await supabase
        .from("user_watchlists")
        .upsert(rowPayload, { onConflict: "user_id,symbol" });

      if (!accountScope.current.isCurrent(ticket)) return;
      if (!error) {
        setAdded(true);
        setAlreadySaved(true);
        window.dispatchEvent(new CustomEvent("atlas:watchlist-updated"));
        if (onWatchlistAdded) onWatchlistAdded();
        setTimeout(() => {
          if (accountScope.current.isCurrent(ticket)) {
            setAdded(false);
          }
        }, 3000);
      } else {
        console.error("Failed to save to personal Supabase watchlist:", error.message);
      }
    } catch (e) {
      console.error("Failed to add to watchlist:", e);
    } finally {
      if (accountScope.current.isCurrent(ticket)) {
        setAdding(false);
      }
    }
  }, [
    opportunity,
    bracket,
    adding,
    isShort,
    passCount,
    totalCount,
    isGradeAPlus,
    onWatchlistAdded,
  ]);

  if (!opportunity || !bracket) {
    return (
      <aside
        style={{
          width: "360px",
          height: "100%",
          padding: "24px",
          background: "rgba(11, 15, 25, 0.98)",
          borderLeft: "1px solid var(--border-subtle)",
          color: "var(--text-muted)",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        Select a token to view institutional verification.
      </aside>
    );
  }

  return (
    <aside
      style={{
        width: "360px",
        height: "100%",
        display: "flex",
        flexDirection: "column",
        background: "rgba(11, 15, 25, 0.98)",
        borderLeft: "1px solid var(--border-subtle)",
        overflowY: "auto",
        padding: "16px",
        zIndex: 20,
      }}
    >
      {/* Header with Institutional Grade */}
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          marginBottom: "10px",
        }}
      >
        <span
          style={{
            fontSize: "12px",
            fontWeight: 700,
            color: "var(--text-secondary)",
            letterSpacing: "0.05em",
            textTransform: "uppercase",
          }}
        >
          Alfa Verification
        </span>
        <span
          className={
            isGradeAPlus
              ? "badge-grade-a-plus"
              : isHighRejection || passCount < totalCount
                ? "badge-grade-b"
                : "badge-grade-a"
          }
        >
          <ShieldCheck size={12} />
          {isHighRejection
            ? "GRADE B (RETEST ONLY)"
            : isGradeAPlus
              ? `${passCount}/${totalCount} SELECTION CHECKS`
              : `⚠️ ${passCount}/${totalCount} GATES PASS`}
        </span>
      </div>

      <RadarLifecycleCard opportunity={opportunity} quote={radarQuote} quoteClock={radarQuotesClock} />
      {pbuEpisodeHref && (
        <Link href={pbuEpisodeHref} scroll={false} className="short-candidate-link">
          View PBU shadow episode
        </Link>
      )}

      {/* Dynamic Verification Checklist */}
      <div
        style={{
          display: "flex",
          flexDirection: "column",
          gap: "8px",
          marginBottom: "20px",
        }}
      >
        {checklist.map((item, idx) => (
          <ChecklistItemRow
            key={idx}
            title={item.title}
            passed={item.passed}
            status={item.status}
            detail={item.detail}
          />
        ))}
      </div>

      {/* Execution Bracket */}
      <div style={{ marginBottom: "20px" }}>
        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            marginBottom: "8px",
            flexWrap: "wrap",
            gap: "6px",
          }}
        >
          <span
            style={{
              fontSize: "11px",
              fontWeight: 700,
              color: "var(--text-secondary)",
              letterSpacing: "0.05em",
              textTransform: "uppercase",
            }}
          >
            Execution
          </span>
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: "6px",
              flexWrap: "wrap",
            }}
          >
            {opportunity.resistance_absorption_score !== undefined &&
              opportunity.resistance_absorption_score !== "N/A" && (
                <span
                  style={{
                    fontSize: "10px",
                    fontFamily: "var(--font-mono)",
                    color: "#38bdf8",
                    background: "rgba(56, 189, 248, 0.12)",
                    border: "1px solid rgba(56, 189, 248, 0.25)",
                    padding: "1px 6px",
                    borderRadius: "4px",
                    fontWeight: 700,
                  }}
                  title="Institutional Resistance Absorption Score (Orderflow, OI, Funding, Geometry, VPVR)"
                >
                  Absorption:{" "}
                  {isHighRejection
                    ? Math.min(
                        Number(opportunity.resistance_absorption_score),
                        44.0,
                      ).toFixed(1)
                    : Number(opportunity.resistance_absorption_score).toFixed(
                        1,
                      )}
                  /100
                </span>
              )}

            {opportunity.overhead_vpvr_status && (
              <span
                style={{
                  fontSize: "10px",
                  fontFamily: "var(--font-mono)",
                  color:
                    opportunity.overhead_vpvr_status === "LOW_VOLUME_VACUUM"
                      ? "var(--accent-emerald)"
                      : opportunity.overhead_vpvr_status === "UNKNOWN"
                        ? "var(--text-muted)"
                        : "#f49d0d",
                  background:
                    opportunity.overhead_vpvr_status === "LOW_VOLUME_VACUUM"
                      ? "rgba(16, 185, 129, 0.12)"
                      : opportunity.overhead_vpvr_status === "UNKNOWN"
                        ? "rgba(148, 163, 184, 0.12)"
                        : "rgba(244, 157, 13, 0.12)",
                  border: `1px solid ${
                    opportunity.overhead_vpvr_status === "LOW_VOLUME_VACUUM"
                      ? "rgba(16, 185, 129, 0.25)"
                      : opportunity.overhead_vpvr_status === "UNKNOWN"
                        ? "rgba(148, 163, 184, 0.28)"
                        : "rgba(244, 157, 13, 0.28)"
                  }`,
                  padding: "1px 6px",
                  borderRadius: "4px",
                  fontWeight: 700,
                }}
                title="Measured overhead volume profile density above 30d VAH (UNKNOWN when no overhead bins exist)"
              >
                Overhead VPVR:{" "}
                {opportunity.overhead_vpvr_status === "LOW_VOLUME_VACUUM"
                  ? "LVN"
                  : opportunity.overhead_vpvr_status === "MODERATE_OVERHEAD"
                    ? "MODERATE"
                    : opportunity.overhead_vpvr_status === "HEAVY_OVERHEAD"
                      ? "HEAVY"
                      : "UNKNOWN"}
              </span>
            )}

            {opportunity.expected_value_r !== undefined && (
              <span
                style={{
                  fontSize: "10px",
                  fontFamily: "var(--font-mono)",
                  color:
                    Number(opportunity.expected_value_r) >= 0
                      ? "var(--accent-emerald)"
                      : "var(--accent-crimson)",
                  background:
                    Number(opportunity.expected_value_r) >= 0
                      ? "rgba(16, 185, 129, 0.12)"
                      : "rgba(239, 68, 68, 0.12)",
                  border: `1px solid ${Number(opportunity.expected_value_r) >= 0 ? "rgba(16, 185, 129, 0.25)" : "rgba(239, 68, 68, 0.25)"}`,
                  padding: "1px 6px",
                  borderRadius: "4px",
                  fontWeight: 700,
                }}
                title="Heuristic model expectancy using assumed probabilities; not validated performance"
              >
                Model EV:{" "}
                {(() => {
                  const evNum = Number(opportunity.expected_value_r);
                  if (isNaN(evNum)) return `${opportunity.expected_value_r}R`;
                  return evNum >= 0
                    ? `+${evNum.toFixed(2)}R`
                    : `${evNum.toFixed(2)}R`;
                })()}
              </span>
            )}
            <span
              style={{
                fontSize: "10px",
                fontFamily: "var(--font-mono)",
                color: "var(--accent-emerald)",
                background: "rgba(16, 185, 129, 0.1)",
                border: "1px solid rgba(16, 185, 129, 0.25)",
                padding: "1px 6px",
                borderRadius: "4px",
                fontWeight: 700,
              }}
            >
              R:R (T{opportunity.risk_reward_target_index ?? 2}){" "}
              {Number(opportunity.risk_reward_ratio || 0).toFixed(2)}
              :1
            </span>
          </div>
        </div>

        {!isShort && (
          <div
            style={{
              marginBottom: "8px",
              padding: "5px 10px",
              borderRadius: "6px",
              fontSize: "10px",
              fontWeight: 800,
              letterSpacing: "0.04em",
              display: "flex",
              alignItems: "center",
              gap: "6px",
              background:
                opportunity.breakout_readiness_status === "BREAKOUT_CONFIRMED"
                  ? "rgba(16, 185, 129, 0.12)"
                  : opportunity.breakout_readiness_status ===
                      "HIGH_REJECTION_RISK"
                    ? "rgba(239, 68, 68, 0.12)"
                    : "rgba(244, 157, 13, 0.12)",
              color:
                opportunity.breakout_readiness_status === "BREAKOUT_CONFIRMED"
                  ? "var(--accent-emerald)"
                  : opportunity.breakout_readiness_status ===
                      "HIGH_REJECTION_RISK"
                    ? "var(--accent-crimson)"
                    : "#f49d0d",
              border: `1px solid ${
                opportunity.breakout_readiness_status === "BREAKOUT_CONFIRMED"
                  ? "rgba(16, 185, 129, 0.3)"
                  : opportunity.breakout_readiness_status ===
                      "HIGH_REJECTION_RISK"
                    ? "rgba(239, 68, 68, 0.3)"
                    : "rgba(244, 157, 13, 0.3)"
              }`,
            }}
          >
            <ShieldCheck size={13} />
            {isContinuation
              ? "EXPERIMENTAL SHORT — AWAIT DOWNSIDE TRIGGER"
              : isEarlyRecovery
                ? "EARLY RECOVERY — AWAIT PIVOT BREAKOUT TRIGGER (UNCALIBRATED)"
                : isKineticReady
                  ? "KINETIC READY — TRIGGER / FILL NOT ESTABLISHED"
                : opportunity.breakout_readiness_status === "BREAKOUT_CONFIRMED"
              ? "BREAKOUT CONFIRMED (ABSORPTION HIGH)"
              : opportunity.breakout_readiness_status === "HIGH_REJECTION_RISK"
                ? "REJECTION RISK (BLEEDING OI / CVD)"
                : "WAIT FOR POC RETEST (DO NOT CHASE CEILING)"}
          </div>
        )}

        {!isShort &&
          (opportunity.resistance_state ||
            opportunity.trigger_distance_pct ||
            opportunity.next_overhead_resistance) && (
            <div
              style={{
                marginBottom: "8px",
                padding: "6px 10px",
                borderRadius: "6px",
                fontSize: "10px",
                fontFamily: "var(--font-mono)",
                display: "flex",
                flexWrap: "wrap",
                alignItems: "center",
                gap: "8px",
                background: "rgba(15, 23, 42, 0.55)",
                border: "1px solid var(--border-subtle)",
                color: "var(--text-secondary)",
              }}
            >
              {opportunity.resistance_state && (
                <span
                  style={{
                    fontWeight: 800,
                    color:
                      opportunity.resistance_state === "HOLDING_ABOVE_RESISTANCE"
                        ? "var(--accent-emerald)"
                        : opportunity.resistance_state === "REJECTED_AT_RESISTANCE"
                          ? "var(--accent-crimson)"
                          : opportunity.resistance_state === "EXTENDED_OR_LIMITED_ROOM"
                            ? "#f49d0d"
                            : "#38bdf8",
                  }}
                >
                  {opportunity.resistance_state.replaceAll("_", " ")}
                </span>
              )}
              {opportunity.trigger_distance_pct && (
                <span>
                  Trigger Dist:{" "}
                  <strong style={{ color: "var(--text-primary)" }}>
                    {opportunity.trigger_distance_pct}
                  </strong>
                </span>
              )}
              {opportunity.next_overhead_resistance && (
                <span>
                  Next Shelf:{" "}
                  <strong style={{ color: "var(--text-primary)" }}>
                    ${opportunity.next_overhead_resistance}
                  </strong>
                  {opportunity.room_to_next_resistance_pct && (() => {
                    const isLimited =
                      opportunity.room_limited ??
                      parseFloat(opportunity.room_to_next_resistance_pct) < 2.0;
                    return (
                      <span
                        style={{
                          marginLeft: "4px",
                          color: isLimited
                            ? "var(--accent-crimson)"
                            : "var(--accent-emerald)",
                          fontWeight: 700,
                        }}
                      >
                        ({opportunity.room_to_next_resistance_pct}
                        {isLimited ? " · LIMITED ROOM" : " room"})
                      </span>
                    );
                  })()}
                </span>
              )}
            </div>
          )}

        <div
          style={{
            background: "rgba(255, 255, 255, 0.03)",
            borderRadius: "8px",
            border: "1px solid var(--border-subtle)",
            overflow: "hidden",
            fontFamily: "var(--font-mono)",
            fontSize: "12px",
          }}
        >
          {/* Invalidation Stop */}
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              padding: "8px 12px",
              borderBottom: "1px solid var(--border-subtle)",
            }}
          >
            <span style={{ color: "var(--accent-crimson)" }}>
              {bracket.hasLockedTrigger
                ? `Locked Stop (${bracket.triggerBasis || "triggered"})`
                : "Invalidation Stop"}
            </span>
            <strong style={{ color: "var(--accent-crimson)" }}>
              ${bracket.stopPrice}
            </strong>
          </div>

          {/* Optimal Limit Entry */}
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              padding: "8px 12px",
              borderBottom: "1px solid var(--border-subtle)",
              background: "rgba(255, 255, 255, 0.02)",
            }}
          >
            <div style={{ display: "flex", flexDirection: "column" }}>
              <span style={{ color: "var(--text-primary)", fontWeight: 600 }}>
                {isContinuation
                  ? "Conditional Breakdown Entry"
                  : isEarlyRecovery
                    ? "Conditional Recovery Entry"
                    : opportunity.execution_mode === "CEILING_BREAKOUT"
                  ? "Breakout Entry"
                  : opportunity.execution_mode?.includes("EXPANSION")
                    ? (isShort ? "Breakdown Entry" : "Breakout Entry")
                    : "Limit Retest Entry"}
              </span>
              <span style={{ fontSize: "9px", color: "var(--text-muted)" }}>
                {isContinuation
                  ? "Below the failed support-retest rejection"
                  : isEarlyRecovery
                    ? "Above 3h pivot reclaim; invalidated below frozen local low"
                    : opportunity.execution_mode === "CEILING_BREAKOUT"
                  ? "Conditional on breakout trigger"
                  : isShort ? "POC / EMA50 Resistance Ceiling" : "POC / EMA50 Support Shelf"}
              </span>
            </div>
            <strong
              style={{ color: "var(--text-primary)", alignSelf: "center" }}
            >
              ${bracket.entryPrice}
            </strong>
          </div>

          {/* Breakout / Breakdown Trigger */}
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              padding: "8px 12px",
              borderBottom: "1px solid var(--border-subtle)",
            }}
          >
            <div style={{ display: "flex", flexDirection: "column" }}>
              <span
                style={{
                  color: isShort ? "var(--accent-crimson)" : "#f49d0d",
                  fontWeight: 600,
                }}
              >
                {isShort ? "Breakdown Trigger" : "Breakout Trigger"}
              </span>
              <span style={{ fontSize: "9px", color: "var(--text-muted)" }}>
                {isShort
                  ? "Stop-Sell on Floor Breakdown"
                  : "Stop-Buy on Compression Break"}
              </span>
            </div>
            <strong
              style={{
                color: isShort ? "var(--accent-crimson)" : "#f49d0d",
                alignSelf: "center",
              }}
            >
              ${bracket.triggerPrice}
            </strong>
          </div>

          {/* Targets */}
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              padding: "8px 12px",
              borderBottom: "1px solid var(--border-subtle)",
            }}
          >
            <span style={{ color: "var(--accent-emerald)" }}>
              {isContinuation ? "Target 1 (Before Known Support)" : isEarlyRecovery ? "Target 1 (Before Overhead Resistance)" : isShort ? "Target 1 (Floor / VAL)" : "Target 1 (Ceiling)"}
            </span>
            <strong style={{ color: "var(--accent-emerald)" }}>
              ${bracket.target1}
            </strong>
          </div>
          {!isContinuation && <>
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              padding: "8px 12px",
              borderBottom: "1px solid var(--border-subtle)",
            }}
          >
            <span style={{ color: "var(--accent-emerald)" }}>
              Target 2 (0.618 Fib)
            </span>
            <strong style={{ color: "var(--accent-emerald)" }}>
              ${bracket.target2}
            </strong>
          </div>
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              padding: "8px 12px",
            }}
          >
            <span style={{ color: "var(--accent-emerald)" }}>
              Target 3 (1.618 Fib)
            </span>
            <strong style={{ color: "var(--accent-emerald)" }}>
              ${bracket.target3}
            </strong>
          </div>
          </>}
        </div>

        {opportunity.plan_diagnostics && (() => {
          const d = opportunity.plan_diagnostics;
          const tick = Number(opportunity.tick_size);
          const matches = [[d.entry, bracket.entryPrice], [d.stop, bracket.stopPrice], [d.t1, bracket.target1]].every(([published, shown]) => {
            if (published == null) return false;
            const a = Number(published), b = Number(shown);
            const tolerance = Math.max(Number.isFinite(tick) && tick > 0 ? tick / 2 : 0, Math.abs(a) * 1e-10);
            return Number.isFinite(a) && Number.isFinite(b) && Math.abs(a - b) <= tolerance;
          });
          return matches ? <PlanDiagnosticsPanel diagnostics={d} precision={decimals} /> : null;
        })()}

        {/* Strategy Context & Anti-Chasing Guidance */}
        <div
          style={{
            marginTop: "8px",
            padding: "8px 10px",
            borderRadius: "6px",
            background: isShort
              ? "rgba(239, 68, 68, 0.05)"
              : "rgba(244, 157, 13, 0.05)",
            border: `1px solid ${isShort ? "rgba(239, 68, 68, 0.2)" : "rgba(244, 157, 13, 0.15)"}`,
            fontSize: "11px",
            color: "var(--text-secondary)",
            lineHeight: "1.4",
          }}
        >
          <div
            style={{
              fontWeight: 700,
              color: isShort ? "var(--accent-crimson)" : "#f49d0d",
              marginBottom: "2px",
              fontSize: "10px",
              textTransform: "uppercase",
              letterSpacing: "0.04em",
            }}
          >
            Institutional Execution Rule ({isShort ? "SHORT" : "LONG"})
          </div>
          <div>
            {isContinuation ? (
              <>
                Experimental conditional plan: trigger below the rejection structure,
                invalidate above its frozen stop, and take the first target before
                known support. A trigger observation is not an executed fill.
              </>
            ) : isEarlyRecovery ? (
              <>
                Opt-in early-recovery plan below 4H EMA50 / 30d POC: await conditional
                trigger above the reclaimed 3h pivot, invalidate strictly below the frozen
                local higher-low stop, and cap Target 1 at or before overhead structural
                resistance. Heuristic ranking only; no calibrated win rate or live execution.
              </>
            ) : isShort ? (
              <>
                Do not market-short into support. Accumulate short limit orders
                on the <strong>POC/EMA50 resistance ceiling</strong>, or place a{" "}
                <strong>Breakdown Trigger</strong> below the compression floor
                to ride downside momentum into Target 1.
              </>
            ) : isKineticReady ? (
              <>
                Current participation and structural checks passed. The displayed entry is a
                quote reference; readiness does not establish a filled trade or a calibrated
                win rate. Check the recorded trigger, stop and remaining target distance.
              </>
            ) : opportunity.breakout_readiness_status ===
              "BREAKOUT_CONFIRMED" ? (
              <>
                Strong order-flow absorption &amp; short-squeeze fuel at
                resistance. Valid for <strong>Breakout Trigger</strong> above
                VAH/Pivot OR <strong>Limit Retest</strong> entry.
              </>
            ) : opportunity.breakout_readiness_status ===
              "HIGH_REJECTION_RISK" ? (
              <>
                Warning: Negative CVD or unwinding Open Interest into resistance
                ceiling. High fakeout probability on breakout.{" "}
                <strong>Bid deep support only or skip</strong>.
              </>
            ) : (
              <>
                Moderate overhead supply at resistance.{" "}
                <strong>Do NOT buy the ceiling breakout</strong>; place Limit
                Retest orders at the 30d POC / 4H EMA50 shelf and take profit
                into VAH/Target 1.
              </>
            )}
          </div>
        </div>

        {/* Institutional Order Flow & Desk Capacity Card */}
        <div
          style={{
            marginTop: "8px",
            background: "rgba(15, 23, 42, 0.6)",
            border: "1px solid rgba(244, 157, 13, 0.2)",
            borderRadius: "6px",
            padding: "8px 10px",
            fontSize: "11px",
            fontFamily: "var(--font-mono)",
          }}
        >
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              marginBottom: "4px",
            }}
          >
            <span
              style={{
                fontSize: "9px",
                fontWeight: 800,
                color: "#f49d0d",
                textTransform: "uppercase",
                letterSpacing: "0.04em",
              }}
            >
              Order Flow Microstructure
            </span>
            {opportunity.orderflow_absorption && (
              <span
                style={{
                  fontSize: "8.5px",
                  fontWeight: 800,
                  padding: "1px 5px",
                  borderRadius: "3px",
                  background: isShort
                    ? "rgba(239, 68, 68, 0.2)"
                    : "rgba(16, 185, 129, 0.2)",
                  color: isShort
                    ? "var(--accent-crimson)"
                    : "var(--accent-emerald)",
                  border: `1px solid ${isShort ? "rgba(239, 68, 68, 0.4)" : "rgba(16, 185, 129, 0.4)"}`,
                }}
              >
                {isShort ? "DISTRIBUTION ABSORPTION" : "PASSIVE BUY ABSORPTION"}
              </span>
            )}
          </div>
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "1fr 1fr",
              gap: "6px",
            }}
          >
            <div>
              <div style={{ fontSize: "9.5px", color: "var(--text-muted)" }}>
                24h Net CVD Flow
              </div>
              <div
                style={{
                  fontWeight: 700,
                  color: "var(--text-primary)",
                  fontSize: "11px",
                }}
              >
                {opportunity.cvd_24h && opportunity.cvd_24h !== "N/A"
                  ? `${Number(opportunity.cvd_24h) > 0 ? "+" : ""}${Number(opportunity.cvd_24h).toLocaleString()} (${opportunity.cvd_z_score || "0.0"}z)`
                  : "Balanced Flow"}
              </div>
            </div>
            <div>
              <div style={{ fontSize: "9.5px", color: "var(--text-muted)" }}>
                Max Allocation (1% ADV)
              </div>
              <div
                style={{ fontWeight: 700, color: "#f49d0d", fontSize: "11px" }}
              >
                {opportunity.max_recommended_size_usd &&
                opportunity.max_recommended_size_usd !== "N/A"
                  ? `$${Number(opportunity.max_recommended_size_usd).toLocaleString()}`
                  : "$50,000"}
              </div>
            </div>
          </div>
        </div>
      </div>

      {/* Factor Confirmation Breakdown */}
      {opportunity.score_breakdown && (
        <div style={{ marginBottom: "20px" }}>
          <div
            style={{
              fontSize: "11px",
              fontWeight: 700,
              color: "var(--text-secondary)",
              letterSpacing: "0.05em",
              textTransform: "uppercase",
              marginBottom: "8px",
            }}
          >
            Factor Confirmation Scores
          </div>
          <div
            style={{
              background: "rgba(255, 255, 255, 0.02)",
              borderRadius: "8px",
              border: "1px solid var(--border-subtle)",
              padding: "10px 12px",
              display: "grid",
              gridTemplateColumns: "1fr 1fr",
              gap: "8px 12px",
              fontFamily: "var(--font-mono)",
              fontSize: "11px",
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between" }}>
              <span style={{ color: "var(--text-muted)" }}>Volume Flow:</span>
              <span
                style={{
                  fontWeight: 700,
                  color:
                    Number(opportunity.score_breakdown.volume || 0) >= 60
                      ? "var(--accent-emerald)"
                      : "var(--text-primary)",
                }}
              >
                {opportunity.score_breakdown.volume ?? "N/A"}
              </span>
            </div>
            <div style={{ display: "flex", justifyContent: "space-between" }}>
              <span style={{ color: "var(--text-muted)" }}>Momentum:</span>
              <span
                style={{
                  fontWeight: 700,
                  color:
                    Number(opportunity.score_breakdown.momentum || 0) >= 60
                      ? "var(--accent-emerald)"
                      : "var(--text-primary)",
                }}
              >
                {opportunity.score_breakdown.momentum ?? "N/A"}
              </span>
            </div>
            <div style={{ display: "flex", justifyContent: "space-between" }}>
              <span style={{ color: "var(--text-muted)" }}>
                Derivatives &amp; OI:
              </span>
              <span
                style={{
                  fontWeight: 700,
                  color:
                    Number(opportunity.score_breakdown.derivatives || 0) >= 50
                      ? "var(--accent-emerald)"
                      : "var(--accent-crimson)",
                }}
              >
                {opportunity.score_breakdown.derivatives ?? "N/A"}
              </span>
            </div>
            <div style={{ display: "flex", justifyContent: "space-between" }}>
              <span style={{ color: "var(--text-muted)" }}>Trend Regime:</span>
              <span
                style={{
                  fontWeight: 700,
                  color:
                    Number(opportunity.score_breakdown.trend || 0) >= 70
                      ? "var(--accent-emerald)"
                      : "var(--text-primary)",
                }}
              >
                {opportunity.score_breakdown.trend ?? "N/A"}
              </span>
            </div>
            <div style={{ display: "flex", justifyContent: "space-between" }}>
              <span style={{ color: "var(--text-muted)" }}>Alpha Outperf:</span>
              <span
                style={{
                  fontWeight: 700,
                  color:
                    Number(opportunity.score_breakdown.alpha || 0) >= 70
                      ? "var(--accent-emerald)"
                      : "var(--text-primary)",
                }}
              >
                {opportunity.score_breakdown.alpha ?? "N/A"}
              </span>
            </div>
            <div style={{ display: "flex", justifyContent: "space-between" }}>
              <span style={{ color: "var(--text-muted)" }}>Structure:</span>
              <span
                style={{
                  fontWeight: 700,
                  color:
                    Number(opportunity.score_breakdown.structure || 0) >= 80
                      ? "var(--accent-emerald)"
                      : "var(--text-primary)",
                }}
              >
                {opportunity.score_breakdown.structure ?? "N/A"}
              </span>
            </div>
          </div>
          {opportunity.conviction_factors && (
            <div
              style={{
                marginTop: "6px",
                padding: "6px 10px",
                borderRadius: "6px",
                background: "rgba(255, 255, 255, 0.02)",
                border: "1px solid var(--border-subtle)",
                fontFamily: "var(--font-mono)",
                fontSize: "10px",
                color: "var(--text-muted)",
                display: "flex",
                justifyContent: "space-between",
                alignItems: "center",
              }}
            >
              <span>
                Conviction Checklist:{" "}
                <strong style={{ color: "var(--accent-emerald)" }}>
                  {opportunity.conviction_factors.passed_count ?? 5}/5
                </strong>
              </span>
              <span>
                {opportunity.failed_factors && opportunity.failed_factors.length > 0
                  ? `Override: ${opportunity.failed_factors.join(", ")}`
                  : "All 5 Factors Confirmed"}
              </span>
            </div>
          )}
        </div>
      )}

      {/* Quantitative Rationale */}
      <div style={{ marginBottom: "20px" }}>
        <div
          style={{
            fontSize: "11px",
            fontWeight: 700,
            color: "var(--text-secondary)",
            letterSpacing: "0.05em",
            textTransform: "uppercase",
            marginBottom: "8px",
          }}
        >
          Quantitative Rationale
        </div>
        <div
          style={{
            background: "rgba(255, 255, 255, 0.02)",
            borderRadius: "8px",
            border: "1px solid var(--border-subtle)",
            padding: "10px 12px",
            fontSize: "11px",
            color: "var(--text-secondary)",
            lineHeight: "1.5",
          }}
        >
          {opportunity.rationale?.map((r, i) => (
            <div key={i} style={{ marginBottom: "4px" }}>
              • {r}
            </div>
          ))}
        </div>
      </div>

      {/* Action Button: Add to Watchlist */}
      <div style={{ marginTop: "auto", paddingTop: "10px" }}>
        <button
          type="button"
          onClick={handleAddToWatchlist}
          disabled={adding}
          style={{
            width: "100%",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            gap: "8px",
            padding: "12px",
            borderRadius: "10px",
            background: added || alreadySaved ? "var(--accent-emerald)" : "#f49d0d",
            color: "#07090e",
            fontWeight: 800,
            fontSize: "13px",
            border: "none",
            cursor: adding ? "wait" : "pointer",
            transition: "all 0.2s ease",
          }}
        >
          {added ? (
            <>
              <CheckCircle2 size={16} /> Saved to My Watchlist!
            </>
          ) : alreadySaved ? (
            <>
              <CheckCircle2 size={16} /> In My Watchlist (Click to Update Levels)
            </>
          ) : (
            <>
              <BookmarkPlus size={16} /> Save to My Watchlist
            </>
          )}
        </button>
      </div>
    </aside>
  );
}

export default memo(VerificationPanel);
