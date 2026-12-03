"use client";

import { useEffect, useRef, useState } from "react";
import styles from "./SymbolInsightsPanel.module.css";

type Verdict = "passed" | "failed" | "unknown";

interface DirectionChecks {
  archetype: string | null;
  reasons: string[];
  gates: Record<string, Verdict>;
}

interface SymbolInsight {
  record_kind: "symbol_insight";
  symbol: string;
  status: "setup_detected" | "no_setup" | "partial";
  observed_at: string;
  screening_policy_version: string;
  input_issues: string[];
  liquidity: Record<"24h_volume" | "spread", Verdict>;
  market: {
    last_4h_close_at: string | null;
    ema50_4h: string | null;
    rsi14_4h: string | null;
    funding_bps: string | null;
    oi_change_7d_pct: string | null;
    taker_ratio_4h: string | null;
    volume_profile: { poc: string; vah: string; val: string } | null;
  };
  directions: { long: DirectionChecks; short: DirectionChecks };
  family_checks: { family: string; reason: string; gates: Record<string, boolean | null> }[];
  notes: string[];
  setup: {
    direction: "long" | "short";
    archetype: string;
    regime: string;
    score: string;
    checklist: { title: string; passed: boolean; detail: string }[];
    levels: { entry: string; trigger: string | null; invalidation: string; targets: string[] } | null;
  } | null;
}

type AnalysisState =
  | { kind: "idle" | "loading" }
  | { kind: "error"; message: string }
  | { kind: "ready"; result: SymbolInsight };

const statusLabels = {
  setup_detected: "Setup detected",
  no_setup: "No setup detected",
  partial: "Partial analysis",
} as const;

const gateLabels: Record<string, string> = {
  L1: "Trend baseline",
  L2: "Anti-chasing",
  L3: "Base and ceiling",
  L4: "Value acceptance",
  L5: "Volatility compression",
  L6: "Order flow and ignition",
  S1: "Prior run-up",
  S2: "Distribution structure",
  S3: "Floor protection",
  S4: "Reversal confirmation",
  S5: "Derivatives crowding",
  "24h_volume": "24h turnover",
  spread: "Spread",
};

const inputLabels: Record<string, string> = {
  current_quote: "current quote",
  closed_history: "core candle history",
  btc_benchmark: "BTC benchmark",
  derivatives: "derivatives",
  weekly_history: "weekly history",
  macro_context: "macro context",
  discovery_inputs: "discovery features",
};

const priceFormat = new Intl.NumberFormat(undefined, { maximumFractionDigits: 12 });
const indicatorFormat = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });

function numeric(value: string | null | undefined, suffix = "", format = priceFormat) {
  if (value == null || !Number.isFinite(Number(value))) return "—";
  return format.format(Number(value)) + suffix;
}

function humanize(value: string) {
  return value.toLowerCase().replaceAll("_", " ")
    .replace(/\b(oi|vcp|ema|macd|rsi|poc|vah|val)\b/g, (term) => term.toUpperCase());
}

function Checks({ gates }: { gates: Record<string, Verdict> }) {
  return (
    <dl className={styles.checks}>
      {Object.entries(gates).map(([code, verdict]) => (
        <div key={code}>
          <dt>{gateLabels[code] ?? code}</dt>
          <dd className={styles[verdict]}>{verdict === "unknown" ? "Unevaluated" : verdict === "passed" ? "Pass" : "Fail"}</dd>
        </div>
      ))}
    </dl>
  );
}

function InsightResult({ result }: { result: SymbolInsight }) {
  const { setup, market } = result;
  const levels = setup?.levels;
  return (
    <>
      <div role="status" className={styles.resultStatus}>
        <strong>{statusLabels[result.status]}</strong>
        <time dateTime={result.observed_at}>
          {new Date(result.observed_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
        </time>
      </div>
      {result.input_issues.length > 0 && (
        <p>Limited data · {result.input_issues.map((issue) => inputLabels[issue] ?? humanize(issue)).join(", ")}</p>
      )}
      {setup && (
        <section className={styles.section} aria-label="Detected setup">
          <h3>{humanize(setup.archetype)}</h3>
          <p>{setup.direction.toUpperCase()} · {humanize(setup.regime)} · Score {numeric(setup.score)}</p>
          {levels && (
            <dl className={styles.metrics}>
              <div><dt>Entry reference</dt><dd>{numeric(levels.entry)}</dd></div>
              <div><dt>{setup.direction === "short" ? "Breakdown trigger" : "Breakout trigger"}</dt><dd>{numeric(levels.trigger)}</dd></div>
              <div><dt>Invalidation</dt><dd>{numeric(levels.invalidation)}</dd></div>
              {levels.targets.map((target, index) => (
                <div key={index}><dt>Target {index + 1}</dt><dd>{numeric(target)}</dd></div>
              ))}
            </dl>
          )}
          {setup.checklist.length > 0 && (
            <ul className={styles.checklist}>
              {setup.checklist.map((check) => (
                <li key={check.title}>
                  <strong className={check.passed ? styles.passed : styles.failed}>{check.title}</strong>
                  <span>{check.detail}</span>
                </li>
              ))}
            </ul>
          )}
        </section>
      )}
      <section className={styles.section}>
        <h3>Market evidence</h3>
        <dl className={styles.metrics}>
          <div><dt>4H EMA 50</dt><dd>{numeric(market.ema50_4h)}</dd></div>
          <div><dt>4H RSI 14</dt><dd>{numeric(market.rsi14_4h, "", indicatorFormat)}</dd></div>
          <div><dt>Atlas POC</dt><dd>{numeric(market.volume_profile?.poc)}</dd></div>
          <div><dt>VAH / VAL</dt><dd>{numeric(market.volume_profile?.vah)} / {numeric(market.volume_profile?.val)}</dd></div>
          <div><dt>Funding</dt><dd>{numeric(market.funding_bps, " bps", indicatorFormat)}</dd></div>
          <div><dt>7d open interest</dt><dd>{numeric(market.oi_change_7d_pct, "%", indicatorFormat)}</dd></div>
          <div><dt>4H taker ratio</dt><dd>{numeric(market.taker_ratio_4h, "×", indicatorFormat)}</dd></div>
        </dl>
        <Checks gates={result.liquidity} />
      </section>
      {result.notes.length > 0 && <p>{result.notes.map(humanize).join(" · ")}</p>}
      {(["long", "short"] as const).map((direction) => {
        const checks = result.directions[direction];
        return (
          <details key={direction} className={styles.section} open>
            <summary>{direction === "long" ? "Long" : "Short"} checks</summary>
            {checks.archetype && <p>{humanize(checks.archetype)}</p>}
            {checks.reasons.length > 0 && <p>{checks.reasons.map(humanize).join(" · ")}</p>}
            <Checks gates={checks.gates} />
          </details>
        );
      })}
      {result.family_checks.map((family, index) => (
        <details key={`${family.family}-${index}`} className={styles.section}>
          <summary>{humanize(family.family)}</summary>
          <p>{humanize(family.reason)}</p>
          <Checks gates={Object.fromEntries(Object.entries(family.gates).map(([gate, passed]) => [
            gate, passed === null ? "unknown" : passed ? "passed" : "failed",
          ]))} />
        </details>
      ))}
      <small title="Atlas screening policy used for this snapshot">{result.screening_policy_version}</small>
    </>
  );
}

export default function SymbolInsightsPanel({ symbol }: { symbol: string }) {
  const [state, setState] = useState<AnalysisState>({ kind: "idle" });
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);

  const analyze = async () => {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setState({ kind: "loading" });
    try {
      const response = await fetch(`/api/insights/${encodeURIComponent(symbol)}`, {
        cache: "no-store",
        signal: controller.signal,
      });
      if (!response.ok) {
        const message = response.status === 429
          ? "Atlas is busy. Try again shortly."
          : response.status === 404
            ? "Analysis is unavailable for this contract."
            : "Market data is unavailable. Try again shortly.";
        throw new Error(message);
      }
      const result = await response.json() as SymbolInsight;
      if (result.record_kind !== "symbol_insight" || result.symbol !== symbol) {
        throw new Error("Atlas returned an unexpected analysis response.");
      }
      if (!controller.signal.aborted) setState({ kind: "ready", result });
    } catch (error) {
      if (!controller.signal.aborted) {
        setState({ kind: "error", message: error instanceof Error ? error.message : "Analysis unavailable." });
      }
    } finally {
      if (request.current === controller) request.current = null;
    }
  };

  return (
    <section className={styles.insights} aria-labelledby="symbol-insights-title" aria-busy={state.kind === "loading"}>
      <div className={styles.header}>
        <h2 id="symbol-insights-title">Atlas insights</h2>
        <button type="button" disabled={state.kind === "loading"} onClick={() => void analyze()}>
          {state.kind === "loading" ? "Analyzing…" : state.kind === "ready" ? "Analyze again" : "Analyze"}
        </button>
      </div>
      <p>Single-contract analysis using Atlas setup rules and current futures data.</p>
      {state.kind === "error" && <p role="alert" className={styles.error}>{state.message}</p>}
      {state.kind === "ready" && <InsightResult result={state.result} />}
    </section>
  );
}
