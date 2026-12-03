import assert from "node:assert/strict";
import { test } from "node:test";
import {
  analyzeClosedCandles,
  normalizeChartHistory,
  validChartCandle,
} from "../app/lib/chartAnalysis.ts";

const candles = Array.from({ length: 60 }, (_, i) => ({
  time: 3600 * i,
  open: 100 + i,
  high: 102 + i,
  low: 99 + i,
  close: 101 + i,
  volume: i === 59 ? 40 : 10,
}));

test("technicals use the closed 20-bar range and prior volume baseline", () => {
  const analysis = analyzeClosedCandles(candles);
  assert.deepEqual(analysis.range, { high: 161, low: 139 });
  assert.equal(analysis.relativeVolume, 4);
  assert.equal(analysis.ema20, 150.5);
  assert.equal(analysis.ema50, 135.5);
  assert.equal(analysis.rsi14, 100);
  assert.ok(analysis.profile.pocPrice >= analysis.profile.valPrice);
  assert.ok(analysis.profile.pocPrice <= analysis.profile.vahPrice);
  assert.equal(analysis.profile.totalVolume, 630);
});

test("limited history leaves indicators without warm-up unavailable", () => {
  assert.equal(analyzeClosedCandles([]), null);
  const analysis = analyzeClosedCandles(candles.slice(0, 14));
  assert.equal(analysis.range, null);
  assert.equal(analysis.relativeVolume, null);
  assert.equal(analysis.ema20, null);
  assert.equal(analysis.ema50, null);
  assert.equal(analysis.rsi14, null);
});

test("profile ignores out-of-window candles and invalid prices are rejected", () => {
  const older = { ...candles[0], time: -31 * 86400, volume: 1e9 };
  assert.deepEqual(analyzeClosedCandles([older, ...candles]).profile, analyzeClosedCandles(candles).profile);
  assert.equal(validChartCandle({ ...candles[0], volume: NaN }), false);
  assert.equal(validChartCandle({ ...candles[0], high: 50 }), false);
});

test("Atlas close times align with Binance open times on every chart interval", () => {
  for (const [interval, seconds] of Object.entries({ "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800 })) {
    const candle = { ...candles[0], time: 2000000 };
    assert.deepEqual(normalizeChartHistory([{ ...candle, time: candle.time + seconds - 1 }], interval), [candle]);
  }
});
