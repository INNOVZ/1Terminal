import Link from "next/link";
import { formatCandidatePrice } from "./CandidateSidebar";
import { pbuWatchlistStatusLabel, type PbuEpisodeView } from "../lib/pbuEpisode";

function percent(value: number | null) {
  return value === null ? "Unavailable" : `${value > 0 ? "+" : ""}${value.toFixed(2)}%`;
}

function utc(value: string | null) {
  return value === null ? "Unavailable" : `${new Date(value).toISOString().slice(0, 19).replace("T", " ")} UTC`;
}

export default function PbuEpisodePanel({
  view, radarShortHref,
}: { view: PbuEpisodeView; radarShortHref?: string }) {
  const { episode, current_policy_version } = view;
  const resolved = episode.state !== "watching";
  const trigger = episode.breakdown_trigger;
  const observation = episode.breakdown_observation;
  const price = (value: number | string) => `$${formatCandidatePrice(Number(value), trigger?.price_tick)}`;
  const triggerRows: string[][] = [];
  if (trigger) {
    triggerRows.push(
      ["Breakdown trigger", price(trigger.price)],
      ["Trigger rule", "1h close below the retest and rejection shelf"],
      ["Level frozen", utc(trigger.frozen_at)],
      ["EMA20 retest bar close", utc(trigger.source_bars[0]?.closed_at ?? null)],
      ["Rejection bar close", utc(trigger.source_bars.at(-1)?.closed_at ?? null)],
      ["Breakdown status", observation ? "Observed"
        : !episode.coverage_complete ? "Coverage incomplete"
        : resolved ? "No eligible close recorded" : "Awaiting 1h close"],
    );
    if (observation) {
      triggerRows.push(
        ["Confirming close", `${price(observation.close_price)} · ${utc(observation.bar_closed_at)}`],
        ["Breakdown observed at", utc(observation.observed_at)],
      );
    }
  } else {
    triggerRows.push(["Breakdown trigger", "Unavailable in this episode record"]);
  }
  const rows = [
    ["Track", episode.track.replaceAll("_", " ")],
    ["State", episode.state.replaceAll("_", " ")],
    ["Watchlist status", pbuWatchlistStatusLabel(episode.watchlist_status)],
    ["Policy", episode.policy_version],
    ["First observed", utc(episode.enrolled_at)],
    ["Last evaluation", utc(episode.updated_at)],
    [resolved ? "Resolved" : "Expires", utc(resolved ? episode.resolved_at : episode.expires_at)],
    ...triggerRows,
    ["Reference entry", price(episode.entry_price)],
    ["Reference stop", price(episode.stop_price)],
    ["Reference target", price(episode.target_price)],
    ["Peak to signal", percent(episode.drawdown_from_peak_pct)],
    ["6h return vs BTC", episode.rel_ret_6h_vs_btc === null ? "Unavailable" : `${episode.rel_ret_6h_vs_btc} pp`],
    ["12h breakdown RVOL", episode.breakdown_rvol_12h === null ? "Unavailable" : `${episode.breakdown_rvol_12h}×`],
    ["1h RSI", episode.rsi_1h?.toFixed(1) ?? "Unavailable"],
    [resolved ? "Modeled outcome" : "Move at last evaluation",
      percent(resolved ? episode.resolved_return_pct : episode.current_return_pct)],
    ["Most favorable move", percent(episode.peak_mfe_pct)],
    ["Most adverse move", percent(episode.worst_mae_pct)],
    ["Observation coverage", episode.coverage_complete
      ? "Complete to last evaluation"
      : episode.coverage_gap_reason?.replaceAll("_", " ") ?? "Incomplete"],
  ];
  if (resolved) {
    rows.push(["Modeled result", episode.realized_r === null ? "Unavailable" : `${episode.realized_r.toFixed(2)}R`]);
    if (episode.resolved_price_as_of) rows.push(["Exit price observed at", utc(episode.resolved_price_as_of)]);
    if (episode.resolution_reason) rows.push(["Resolution reason", episode.resolution_reason.replaceAll("_", " ")]);
  }
  return (
    <aside aria-label="PBU short episode" style={{ height: "100%", overflowY: "auto", padding: 16 }}>
      <p style={{ color: "#c4b5fd", fontSize: 12, fontWeight: 700 }}>PBU SCOUT · SHADOW</p>
      <h2 style={{ fontSize: 18, fontWeight: 800 }}>{episode.symbol}</h2>
      {radarShortHref && (
        <Link href={radarShortHref} scroll={false} className="short-candidate-link">
          View independently qualified Radar short
        </Link>
      )}
      {episode.policy_version !== current_policy_version && (
        <p style={{ fontSize: 12, color: "var(--text-secondary)" }}>
          Prior-policy episode. Current scout policy is {current_policy_version}.
        </p>
      )}
      <dl style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "8px 12px", fontSize: 12, marginTop: 14 }}>
        {rows.map(([label, value]) => (
          <div key={label} style={{ display: "contents" }}>
            <dt style={{ color: "var(--text-secondary)" }}>{label}</dt>
            <dd style={{ overflowWrap: "anywhere" }}>{value}</dd>
          </div>
        ))}
      </dl>
      <p style={{ fontSize: 12, color: "var(--text-secondary)", marginTop: 14 }}>
        Shadow analytics use recorded market observations and modeled price levels.
      </p>
    </aside>
  );
}
