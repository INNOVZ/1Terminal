"use client";

import Link from "next/link";
import { Check, CircleHelp, ShieldCheck, X } from "lucide-react";
import { formatCandidatePrice } from "./CandidateSidebar";
import {
  pbuBreakdownLevel,
  pbuEffectiveChecklist,
  pbuEffectiveTargets,
  pbuStageChecklist,
  pbuWatchlistStatusLabel,
  type PbuChecklistItem,
  type PbuEpisodeView,
  type PbuWatchlistStage,
} from "../lib/pbuEpisode";

function percent(value: number | null | undefined) {
  return value === null || value === undefined || !Number.isFinite(value)
    ? "Unavailable"
    : `${value > 0 ? "+" : ""}${value.toFixed(2)}%`;
}

function utc(value: string | null | undefined) {
  if (!value) return "Unavailable";
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) return "Unavailable";
  return `${new Date(parsed).toISOString().slice(0, 19).replace("T", " ")} UTC`;
}

function PbuChecklistRow({ item }: { item: PbuChecklistItem }) {
  const unknown = item.status === "unknown";
  const passed = item.passed;
  return (
    <div
      style={{
        display: "flex",
        alignItems: "flex-start",
        gap: "10px",
        padding: "10px 12px",
        borderRadius: "8px",
        background: unknown
          ? "rgba(244, 157, 13, 0.08)"
          : passed
            ? "rgba(16, 185, 129, 0.05)"
            : "rgba(239, 68, 68, 0.05)",
        border: `1px solid ${
          unknown
            ? "rgba(244, 157, 13, 0.3)"
            : passed
              ? "rgba(16, 185, 129, 0.2)"
              : "rgba(239, 68, 68, 0.2)"
        }`,
      }}
    >
      <div
        style={{
          width: "20px",
          height: "20px",
          borderRadius: "50%",
          background: unknown
            ? "rgba(244, 157, 13, 0.1)"
            : passed
              ? "rgba(16, 185, 129, 0.2)"
              : "rgba(239, 68, 68, 0.2)",
          color: unknown
            ? "#f49d0d"
            : passed
              ? "var(--accent-emerald)"
              : "var(--accent-crimson)",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          flexShrink: 0,
          marginTop: "1px",
        }}
      >
        {unknown ? (
          <CircleHelp size={13} aria-label="Pending or unavailable" />
        ) : passed ? (
          <Check size={13} strokeWidth={3} />
        ) : (
          <X size={13} strokeWidth={3} />
        )}
      </div>
      <div style={{ minWidth: 0 }}>
        <div
          style={{
            fontSize: "12px",
            fontWeight: 700,
            color: unknown
              ? "#f49d0d"
              : passed
                ? "var(--text-primary)"
                : "var(--accent-crimson)",
          }}
        >
          {item.title}
        </div>
        <div
          style={{
            fontSize: "11px",
            color: "var(--text-muted)",
            marginTop: "2px",
            lineHeight: "1.35",
            overflowWrap: "anywhere",
          }}
        >
          {item.detail}
        </div>
      </div>
    </div>
  );
}

const rowStyle: React.CSSProperties = {
  display: "flex",
  justifyContent: "space-between",
  alignItems: "baseline",
  gap: "8px",
  padding: "3px 0",
};

export default function PbuEpisodePanel({
  view,
  staged,
  livePrice,
  radarShortHref,
}: {
  view?: PbuEpisodeView | null;
  staged?: PbuWatchlistStage | null;
  livePrice?: number;
  radarShortHref?: string;
}) {
  if (!view && !staged) return null;

  // Staged PBU Watchlist View (Exhaustion Staging / Early Watch)
  if (!view && staged) {
    const checklist = pbuStageChecklist(staged);
    const passCount = checklist.filter((c) => c.passed).length;
    const totalCount = checklist.length || 5;
    const isStaging = staged.stage === "exhaustion_staging";
    const tick = staged.tick_size;
    const fmt = (v: number | null | undefined) =>
      v !== null && v !== undefined && Number.isFinite(v) && v > 0
        ? `$${formatCandidatePrice(v, tick)}`
        : "Pending";
    const displayPrice =
      livePrice !== undefined && Number.isFinite(livePrice) && livePrice > 0
        ? livePrice
        : staged.last_price ?? null;
    const targets = (staged.projected_targets ?? []).filter((t) => Number.isFinite(t) && t > 0);
    const targetLabels =
      targets.length === 3
        ? ["Target 1 (1.0R · BE)", "Target 2 (2.0R · Core)", "Target 3 (3.0R · Runner)"]
        : targets.map((_, i) => `Target ${i + 1}`);

    return (
      <aside
        aria-label="PBU staged verification"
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
        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            marginBottom: "10px",
            gap: "8px",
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
            PBU Verification
          </span>
          <span className="badge-pbu-verified">
            <ShieldCheck size={12} />
            PBU checks · {passCount}/{totalCount}
          </span>
        </div>

        {/* Lifecycle Card */}
        <section
          aria-label="PBU staged lifecycle"
          style={{
            padding: "12px",
            marginBottom: "12px",
            borderRadius: "8px",
            background: "rgba(15, 23, 42, 0.78)",
            border: "1px solid rgba(167, 139, 250, 0.35)",
            fontSize: "11px",
            lineHeight: 1.55,
            fontFamily: "var(--font-mono)",
            color: "#ffffff",
          }}
        >
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              gap: "8px",
              paddingBottom: "8px",
              marginBottom: "6px",
              borderBottom: "1px solid rgba(255, 255, 255, 0.08)",
            }}
          >
            <strong style={{ letterSpacing: "0.04em" }}>PBU WATCHLIST STAGE</strong>
            <span
              style={{
                color: isStaging ? "#facc15" : "#cbd5e1",
                background: isStaging ? "rgba(250, 204, 21, 0.14)" : "rgba(148, 163, 184, 0.14)",
                border: `1px solid ${isStaging ? "rgba(250, 204, 21, 0.35)" : "rgba(148, 163, 184, 0.3)"}`,
                padding: "2px 7px",
                borderRadius: "4px",
                fontWeight: 800,
                fontSize: "10px",
              }}
            >
              {isStaging ? "EXHAUSTION STAGING" : "EARLY WATCH"}
            </span>
          </div>
          <div style={rowStyle}>
            <span style={{ color: "#94a3b8" }}>Symbol</span>
            <strong>{staged.symbol} · SHORT</strong>
          </div>
          <div style={rowStyle}>
            <span style={{ color: "#94a3b8" }}>Live quote</span>
            <strong style={{ color: "#10b981" }}>{fmt(displayPrice)}</strong>
          </div>
          <div style={rowStyle}>
            <span style={{ color: "#94a3b8" }}>Pending gate</span>
            <span style={{ color: "#facc15", textAlign: "right" }}>
              {staged.reason.replaceAll("_", " ")}
            </span>
          </div>
          <div style={rowStyle}>
            <span style={{ color: "#94a3b8" }}>Observed</span>
            <span>{utc(staged.observed_at)}</span>
          </div>
          <div style={rowStyle}>
            <span style={{ color: "#94a3b8" }}>Stage expires</span>
            <span>{utc(staged.expires_at)}</span>
          </div>
        </section>

        {/* 5 Verification Gates */}
        <div style={{ display: "flex", flexDirection: "column", gap: "8px", marginBottom: "18px" }}>
          {checklist.map((item, idx) => (
            <PbuChecklistRow key={idx} item={item} />
          ))}
        </div>

        {/* Projected Trigger & Bracket */}
        <div style={{ marginBottom: "18px" }}>
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              marginBottom: "8px",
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
              Projected Execution Levels
            </span>
            {staged.risk_reward_ratio && (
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
                R:R (T2) {Number(staged.risk_reward_ratio).toFixed(2)}:1
              </span>
            )}
          </div>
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
            <div style={{ display: "flex", justifyContent: "space-between", padding: "8px 12px", borderBottom: "1px solid var(--border-subtle)" }}>
              <span style={{ color: "var(--accent-crimson)" }}>Projected Stop {staged.risk_pct ? `(+${staged.risk_pct}%)` : ""}</span>
              <strong style={{ color: "var(--accent-crimson)" }}>{fmt(staged.projected_stop)}</strong>
            </div>
            <div style={{ display: "flex", justifyContent: "space-between", padding: "8px 12px", borderBottom: "1px solid var(--border-subtle)", background: "rgba(255, 255, 255, 0.02)" }}>
              <span style={{ color: "var(--text-primary)", fontWeight: 600 }}>Projected Entry</span>
              <strong style={{ color: "var(--text-primary)" }}>{fmt(staged.projected_entry)}</strong>
            </div>
            <div style={{ display: "flex", justifyContent: "space-between", padding: "8px 12px", borderBottom: "1px solid var(--border-subtle)" }}>
              <div style={{ display: "flex", flexDirection: "column" }}>
                <span style={{ color: "#f49d0d", fontWeight: 700 }}>Projected 1H Trigger</span>
                <span style={{ fontSize: "9.5px", color: "var(--text-muted)" }}>4h shelf low − 0.05×ATR · freezes on EMA20 reject</span>
              </div>
              <strong style={{ color: "#f49d0d" }}>{fmt(staged.projected_trigger)}</strong>
            </div>
            {targets.map((t, i) => (
              <div
                key={i}
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  padding: "7px 12px",
                  borderBottom: i < targets.length - 1 ? "1px solid var(--border-subtle)" : "none",
                }}
              >
                <span style={{ color: "var(--accent-emerald)" }}>{targetLabels[i]}</span>
                <strong style={{ color: "var(--accent-emerald)" }}>{fmt(t)}</strong>
              </div>
            ))}
          </div>
        </div>

        {/* Telemetry Summary */}
        <div
          style={{
            padding: "10px 12px",
            borderRadius: "8px",
            background: "rgba(255, 255, 255, 0.02)",
            border: "1px solid var(--border-subtle)",
            fontSize: "11px",
            fontFamily: "var(--font-mono)",
          }}
        >
          <div style={rowStyle}>
            <span style={{ color: "#94a3b8" }}>Recent blow-off pump (72h)</span>
            <strong style={{ color: "#e9d5ff" }}>
              {typeof staged.pre_peak_pump_pct === "number"
                ? `+${staged.pre_peak_pump_pct.toFixed(1)}%`
                : "Unavailable"}
            </strong>
          </div>
          <div style={rowStyle}>
            <span style={{ color: "#94a3b8" }}>Peak drawdown</span>
            <span>{percent(staged.drawdown_from_peak_pct)}</span>
          </div>
          <div style={rowStyle}>
            <span style={{ color: "#94a3b8" }}>1H RSI</span>
            <span>{staged.rsi_1h !== null && staged.rsi_1h !== undefined ? staged.rsi_1h.toFixed(1) : "Unavailable"}</span>
          </div>
          <div style={rowStyle}>
            <span style={{ color: "#94a3b8" }}>6h vs BTC</span>
            <span>
              {staged.rel_ret_6h_vs_btc !== null && staged.rel_ret_6h_vs_btc !== undefined
                ? `${staged.rel_ret_6h_vs_btc > 0 ? "+" : ""}${staged.rel_ret_6h_vs_btc} pp`
                : "Unavailable"}
            </span>
          </div>
          <div style={rowStyle}>
            <span style={{ color: "#94a3b8" }}>1H EMA20 / EMA50</span>
            <span>{fmt(staged.ema20_1h)} / {fmt(staged.ema50_1h)}</span>
          </div>
        </div>
      </aside>
    );
  }

  // Confirmed PBU Episode View
  const { episode, current_policy_version } = view!;
  const resolved = episode.state !== "watching";
  const trigger = episode.breakdown_trigger;
  const breakdownLevel = pbuBreakdownLevel(episode);
  const observation = breakdownLevel === undefined ? undefined : episode.breakdown_observation;
  const checklist = pbuEffectiveChecklist(episode, current_policy_version);
  const passCount = episode.gates_passed ?? checklist.filter((c) => c.passed).length;
  const totalCount = episode.gates_total ?? checklist.length;
  const targets = pbuEffectiveTargets(episode);
  const targetLabels =
    targets.length === 3
      ? ["Target 1 (1.0R · BE)", "Target 2 (2.0R · Core)", "Target 3 (3.0R · Runner)"]
      : targets.length === 2
        ? ["Target 1 (1.0R · BE)", "Target 2 (2.0R · Core)"]
        : ["Target (2.0R · Core)"];
  const price = (value: number | string) => `$${formatCandidatePrice(Number(value), trigger?.price_tick)}`;
  const activeLivePrice =
    !resolved && livePrice !== undefined && Number.isFinite(livePrice) && livePrice > 0
      ? livePrice
      : episode.latest_price;
  const liveDirReturn =
    resolved
      ? episode.resolved_return_pct
      : episode.entry_price > 0 && activeLivePrice > 0
        ? ((episode.entry_price - activeLivePrice) / episode.entry_price) * 100
        : episode.current_return_pct;
  const riskDist = episode.stop_price - episode.entry_price;
  const rrRatio =
    episode.risk_reward_ratio ??
    (riskDist > 0 ? Number(((episode.entry_price - episode.target_price) / riskDist).toFixed(2)) : 2.0);
  const isTierA = episode.conviction_tier === "tier_a";

  const isWatchlist = episode.radar_lane === "WATCHLIST";
  const statusPillText = resolved
    ? episode.state.replaceAll("_", " ").toUpperCase()
    : "ACTIVE PBU";
  const statusColor = resolved
    ? episode.state === "target_reached" ? "#10b981" : "#f87171"
    : isWatchlist ? "#facc15" : "#94a3b8";

  const telemetryRows: [string, string][] = [
    ["Track", episode.track.replaceAll("_", " ")],
    ["Policy", episode.policy_version],
    ...(episode.graduation_reason
      ? [["Graduation gate", episode.graduation_reason.replaceAll("_", " ")] as [string, string]]
      : []),
    ...(episode.remaining_net_rr !== null && episode.remaining_net_rr !== undefined
      ? [["Remaining Shadow Net R:R", `${episode.remaining_net_rr.toFixed(2)}:1`] as [string, string]]
      : []),
    ["Peak to signal", percent(episode.drawdown_from_peak_pct)],
    ["6h return vs BTC", episode.rel_ret_6h_vs_btc === null ? "Unavailable" : `${episode.rel_ret_6h_vs_btc > 0 ? "+" : ""}${episode.rel_ret_6h_vs_btc} pp`],
    ["12h breakdown RVOL", episode.breakdown_rvol_12h === null ? "Unavailable" : `${episode.breakdown_rvol_12h}×`],
    ["Volume decay", episode.volume_decay_ratio === null ? "Unavailable" : `${episode.volume_decay_ratio}×`],
    ["1H RSI", episode.rsi_1h?.toFixed(1) ?? "Unavailable"],
    ["Below 1H EMA80", episode.below_ema80 === null ? "Unavailable" : episode.below_ema80 ? "Yes" : "No"],
    ["Observation coverage", episode.coverage_complete
      ? "Complete to last evaluation"
      : episode.coverage_gap_reason?.replaceAll("_", " ") ?? "Incomplete"],
  ];
  if (episode.be_simulated_r !== null && episode.be_simulated_r !== undefined) {
    telemetryRows.push([
      "Shadow BE @ +0.75R",
      `${episode.be_simulated_r > 0 ? "+" : ""}${episode.be_simulated_r.toFixed(2)}R`,
    ]);
  } else if (episode.be_stop_armed) {
    telemetryRows.push(["Shadow BE @ +0.75R", "Armed (stop at BE)"]);
  }
  if (episode.partial_t1_be_simulated_r !== null && episode.partial_t1_be_simulated_r !== undefined) {
    telemetryRows.push([
      "Shadow 50% T1 + BE",
      `${episode.partial_t1_be_simulated_r > 0 ? "+" : ""}${episode.partial_t1_be_simulated_r.toFixed(2)}R`,
    ]);
  } else if (episode.partial_t1_armed) {
    telemetryRows.push(["Shadow 50% T1 + BE", "T1 taken · rest at BE"]);
  }
  if (episode.partial_t1_075r_be_simulated_r !== null && episode.partial_t1_075r_be_simulated_r !== undefined) {
    telemetryRows.push([
      "Shadow 33% @0.75R + BE",
      `${episode.partial_t1_075r_be_simulated_r > 0 ? "+" : ""}${episode.partial_t1_075r_be_simulated_r.toFixed(2)}R`,
    ]);
  } else if (episode.partial_t1_075r_armed) {
    telemetryRows.push(["Shadow 33% @0.75R + BE", "33% taken · rest at BE"]);
  }
  if (episode.conviction_score_raw !== null && episode.conviction_score_raw !== undefined) {
    telemetryRows.push([
      "Raw score (shadow)",
      `${episode.conviction_score_raw}/${episode.conviction_score_max ?? 115}`,
    ]);
  }
  if (episode.enrollment_derivatives) {
    const d = episode.enrollment_derivatives;
    if (d.funding_rate !== null) {
      telemetryRows.push(["Enroll funding", `${(d.funding_rate * 100).toFixed(4)}%`]);
    }
    if (d.open_interest_change_4h !== null) {
      telemetryRows.push(["Enroll 4h OI Δ", `${d.open_interest_change_4h > 0 ? "+" : ""}${(d.open_interest_change_4h * 100).toFixed(2)}%`]);
    }
    if (d.taker_buy_sell_ratio_1h !== null) {
      telemetryRows.push(["Enroll 1h Taker B/S", `${d.taker_buy_sell_ratio_1h.toFixed(2)}×`]);
    }
    if (d.missing_reason) {
      telemetryRows.push(["Enroll deriv note", d.missing_reason.replaceAll("_", " ")]);
    }
  }
  if (resolved) {
    telemetryRows.push(["Modeled result", episode.realized_r === null ? "Unavailable" : `${episode.realized_r.toFixed(2)}R`]);
    if (episode.resolved_price_as_of) telemetryRows.push(["Exit observed", utc(episode.resolved_price_as_of)]);
    if (episode.resolution_reason) telemetryRows.push(["Resolution", episode.resolution_reason.replaceAll("_", " ")]);
  }

  return (
    <aside
      aria-label="PBU short verification"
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
      {/* Header with PBU Verification Badge */}
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          marginBottom: "10px",
          gap: "8px",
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
          PBU Verification
        </span>
        <span className="badge-pbu-verified">
          <ShieldCheck size={12} />
          PBU checks · {passCount}/{totalCount}
        </span>
      </div>

      {/* PBU Lifecycle Card */}
      <section
        aria-label="PBU lifecycle insights"
        style={{
          padding: "12px",
          marginBottom: "12px",
          borderRadius: "8px",
          background: "rgba(15, 23, 42, 0.78)",
          border: "1px solid rgba(167, 139, 250, 0.35)",
          fontSize: "11px",
          lineHeight: 1.55,
          overflowWrap: "anywhere",
          fontFamily: "var(--font-mono)",
          color: "#ffffff",
        }}
      >
        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            gap: "6px",
            flexWrap: "wrap",
            paddingBottom: "8px",
            marginBottom: "6px",
            borderBottom: "1px solid rgba(255, 255, 255, 0.08)",
          }}
        >
          <strong style={{ letterSpacing: "0.04em" }}>PBU LIFECYCLE</strong>
          <span
            style={{
              color: statusColor,
              background:
                statusColor === "#10b981"
                  ? "rgba(16, 185, 129, 0.14)"
                  : statusColor === "#f87171"
                    ? "rgba(248, 113, 113, 0.14)"
                    : "rgba(250, 204, 21, 0.14)",
              border: `1px solid ${
                statusColor === "#10b981"
                  ? "rgba(16, 185, 129, 0.35)"
                  : statusColor === "#f87171"
                    ? "rgba(248, 113, 113, 0.35)"
                    : "rgba(250, 204, 21, 0.35)"
              }`,
              padding: "2px 7px",
              borderRadius: "4px",
              fontWeight: 800,
              fontSize: "9.5px",
              letterSpacing: "0.04em",
            }}
          >
            {statusPillText}
          </span>
        </div>

        <div style={rowStyle}>
          <span style={{ color: "#94a3b8" }}>First observed</span>
          <strong>{utc(episode.enrolled_at)}</strong>
        </div>
        <div style={rowStyle}>
          <span style={{ color: "#94a3b8" }}>Reference entry</span>
          <strong style={{ color: "#facc15" }}>{price(episode.entry_price)}</strong>
        </div>
        <div style={rowStyle}>
          <span style={{ color: "#94a3b8" }}>Move from shadow entry</span>
          <strong
            style={{
              color:
                liveDirReturn === null || liveDirReturn === undefined
                  ? "#94a3b8"
                  : liveDirReturn >= 0
                    ? "#10b981"
                    : "#f87171",
            }}
          >
            {percent(liveDirReturn)}
          </strong>
        </div>
        <div style={rowStyle}>
          <span style={{ color: "#94a3b8" }}>Peak MFE / Worst MAE</span>
          <span>
            <strong style={{ color: "#10b981" }}>{percent(episode.peak_mfe_pct)}</strong>
            <span style={{ color: "#94a3b8" }}> / </span>
            <strong style={{ color: "#f87171" }}>{percent(episode.worst_mae_pct)}</strong>
          </span>
        </div>
        <div style={rowStyle}>
          <span style={{ color: "#94a3b8" }}>1H breakdown level</span>
          <strong style={{ color: breakdownLevel === undefined ? "#94a3b8" : "#facc15" }}>
            {breakdownLevel === undefined ? "No level recorded" : price(breakdownLevel)}
          </strong>
        </div>
        <div style={rowStyle}>
          <span style={{ color: "#94a3b8" }}>Breakdown status</span>
          <strong>{breakdownLevel === undefined ? "Unavailable for this episode"
            : observation ? "1H close observed"
            : resolved ? "No confirming close recorded" : "Awaiting a qualifying 1H close"}</strong>
        </div>
        {!resolved && <div style={rowStyle}>
          <span style={{ color: "#94a3b8" }}>PBU Radar publication</span>
          <strong>Research only</strong>
        </div>}
        {observation && (
          <div style={rowStyle}>
            <span style={{ color: "#94a3b8" }}>1H breakdown close</span>
            <strong style={{ color: "#10b981" }}>
              {price(observation.close_price)} · {utc(observation.bar_closed_at).slice(11, 16)} UTC
            </strong>
          </div>
        )}
        <div
          style={{
            marginTop: "6px",
            paddingTop: "6px",
            borderTop: "1px solid rgba(255, 255, 255, 0.08)",
          }}
        >
          <div style={rowStyle}>
            <span style={{ color: "#94a3b8" }}>{resolved ? "Resolved price" : "Live quote"}</span>
            <span>
              <strong>{price(resolved ? episode.resolved_price ?? episode.latest_price : activeLivePrice)}</strong>
              {!resolved && livePrice && livePrice > 0 && (
                <>
                  <span style={{ color: "#94a3b8" }}> · </span>
                  <strong style={{ color: "#10b981" }}>LIVE</strong>
                </>
              )}
            </span>
          </div>
          <div style={rowStyle}>
            <span style={{ color: "#94a3b8" }}>Last evaluation</span>
            <span>{utc(episode.updated_at)}</span>
          </div>
          <div style={rowStyle}>
            <span style={{ color: "#94a3b8" }}>{resolved ? "Resolved at" : "Window expires"}</span>
            <span>{utc(resolved ? episode.resolved_at : episode.expires_at)}</span>
          </div>
        </div>
      </section>

      {radarShortHref && (
        <Link href={radarShortHref} scroll={false} className="short-candidate-link" style={{ marginTop: 0 }}>
          View independently qualified 5/5 S1–S5 Radar short →
        </Link>
      )}

      {episode.policy_version !== current_policy_version && (
        <div
          style={{
            marginBottom: "10px",
            padding: "6px 10px",
            borderRadius: "6px",
            fontSize: "10.5px",
            background: "rgba(250, 204, 21, 0.1)",
            border: "1px solid rgba(250, 204, 21, 0.3)",
            color: "#facc15",
          }}
        >
          Prior-policy episode ({episode.policy_version}). Active policy: {current_policy_version}.
        </div>
      )}

      {/* 5 Verification Gates */}
      <div style={{ display: "flex", flexDirection: "column", gap: "8px", marginBottom: "18px" }}>
        {checklist.map((item, idx) => (
          <PbuChecklistRow key={idx} item={item} />
        ))}
      </div>

      {/* Execution Bracket Box */}
      <div style={{ marginBottom: "18px" }}>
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
          <div style={{ display: "flex", alignItems: "center", gap: "6px", flexWrap: "wrap" }}>
            <span
              style={{
                fontSize: "10px",
                fontFamily: "var(--font-mono)",
                color: isTierA ? "#e9d5ff" : "#cbd5e1",
                background: isTierA ? "rgba(139, 92, 246, 0.2)" : "rgba(148, 163, 184, 0.14)",
                border: `1px solid ${isTierA ? "rgba(167, 139, 250, 0.4)" : "rgba(148, 163, 184, 0.28)"}`,
                padding: "1px 6px",
                borderRadius: "4px",
                fontWeight: 700,
              }}
            >
              {isTierA ? "TIER A" : "TIER B"}
            </span>
            <span
              style={{
                fontSize: "10px",
                fontFamily: "var(--font-mono)",
                color: "#f49d0d",
                background: "rgba(244, 157, 13, 0.12)",
                border: "1px solid rgba(244, 157, 13, 0.25)",
                padding: "1px 6px",
                borderRadius: "4px",
                fontWeight: 700,
              }}
            >
              Risk {episode.risk_pct.toFixed(1)}%
            </span>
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
              R:R (T2) {rrRatio.toFixed(2)}:1
            </span>
          </div>
        </div>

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
            <span style={{ color: "var(--accent-crimson)" }}>Invalidation Stop</span>
            <strong style={{ color: "var(--accent-crimson)" }}>{price(episode.stop_price)}</strong>
          </div>

          {/* Reference Entry */}
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              padding: "8px 12px",
              borderBottom: "1px solid var(--border-subtle)",
              background: "rgba(255, 255, 255, 0.02)",
            }}
          >
            <span style={{ color: "var(--text-primary)", fontWeight: 600 }}>Reference Entry</span>
            <strong style={{ color: "var(--text-primary)" }}>{price(episode.entry_price)}</strong>
          </div>

          {/* 1H Breakdown Trigger */}
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              padding: "8px 12px",
              borderBottom: "1px solid var(--border-subtle)",
              gap: "8px",
            }}
          >
            <div style={{ display: "flex", flexDirection: "column" }}>
              <span style={{ color: "#f49d0d", fontWeight: 700 }}>1H Breakdown Trigger</span>
              <span style={{ fontSize: "9.5px", color: "var(--text-muted)" }}>
                {observation
                  ? `Confirmed · Closed ${price(observation.close_price)}`
                  : trigger
                    ? "1H close below retest/rejection shelf"
                    : pbuWatchlistStatusLabel(episode.watchlist_status)}
              </span>
            </div>
            <strong style={{ color: trigger ? "#f49d0d" : "var(--text-muted)" }}>
              {trigger ? price(trigger.price) : "Legacy N/A"}
            </strong>
          </div>

          {/* Multi-Tier Targets (T1 1.0R / T2 2.0R Core / T3 3.0R Runner) */}
          {targets.map((t, idx) => (
            <div
              key={idx}
              style={{
                display: "flex",
                justifyContent: "space-between",
                padding: "7px 12px",
                borderBottom: idx < targets.length - 1 ? "1px solid var(--border-subtle)" : "none",
              }}
            >
              <span style={{ color: "var(--accent-emerald)" }}>{targetLabels[idx] ?? `Target ${idx + 1}`}</span>
              <strong style={{ color: "var(--accent-emerald)" }}>{price(t)}</strong>
            </div>
          ))}
        </div>
      </div>

      {/* PBU Telemetry & Forensic Audit */}
      <div
        style={{
          padding: "10px 12px",
          borderRadius: "8px",
          background: "rgba(255, 255, 255, 0.02)",
          border: "1px solid var(--border-subtle)",
          fontSize: "11px",
          fontFamily: "var(--font-mono)",
        }}
      >
        <div
          style={{
            fontSize: "10px",
            fontWeight: 700,
            color: "var(--text-secondary)",
            letterSpacing: "0.05em",
            textTransform: "uppercase",
            marginBottom: "6px",
          }}
        >
          PBU Telemetry &amp; Audit
        </div>
        {telemetryRows.map(([label, value]) => (
          <div key={label} style={rowStyle}>
            <span style={{ color: "#94a3b8" }}>{label}</span>
            <span style={{ textAlign: "right", color: "var(--text-primary)" }}>{value}</span>
          </div>
        ))}
        <p style={{ fontSize: "10px", color: "#94a3b8", marginTop: "8px", lineHeight: 1.45 }}>
          A closed 1H candle through the frozen breakdown level confirms the trigger. Shorts Radar requires a separate qualification check.
        </p>
      </div>
    </aside>
  );
}
