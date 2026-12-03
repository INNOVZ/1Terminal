export interface Candle {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

export type CandleInterval = "1h" | "4h" | "1d" | "1w";

export interface VolumeProfileResult {
  pocPrice: number;
  vahPrice: number;
  valPrice: number;
  totalVolume: number;
  valueAreaVolume: number;
}

export function computeVolumeProfile(
  candles: Candle[],
  bins = 50,
  valueAreaPct = 0.70,
  useExtendedWindow = true,
): VolumeProfileResult | null {
  if (!candles || candles.length === 0) return null;

  const lastTime = candles[candles.length - 1].time;
  const cutoffTime = lastTime - 30 * 86400;
  const windowCandles = candles.filter((c) => c.time >= cutoffTime);
  const activeWindow = useExtendedWindow && windowCandles.length < 10 ? candles.slice(-180) : windowCandles;

  let minLow = Infinity;
  let maxHigh = -Infinity;
  let totalVol = 0;

  for (const c of activeWindow) {
    if (c.low < minLow) minLow = c.low;
    if (c.high > maxHigh) maxHigh = c.high;
    totalVol += c.volume || 0;
  }

  if (maxHigh <= minLow || totalVol <= 0 || bins <= 0) return null;

  const binWidth = (maxHigh - minLow) / bins;
  const binVolumes = new Float64Array(bins);
  const binMids = new Float64Array(bins);
  for (let i = 0; i < bins; i++) {
    binMids[i] = minLow + (i + 0.5) * binWidth;
  }

  for (const c of activeWindow) {
    const cVol = c.volume || 0;
    if (cVol <= 0) continue;
    const span = c.high - c.low;
    if (span <= 0) {
      const idx = Math.min(bins - 1, Math.max(0, Math.floor((c.low - minLow) / binWidth)));
      binVolumes[idx] += cVol;
      continue;
    }

    const lowIdx = Math.min(bins - 1, Math.max(0, Math.floor((c.low - minLow) / binWidth)));
    const highIdx = Math.min(bins - 1, Math.max(0, Math.floor((c.high - minLow) / binWidth)));

    for (let i = lowIdx; i <= highIdx; i++) {
      const bLow = minLow + i * binWidth;
      const bHigh = bLow + binWidth;
      const overlap = Math.max(0, Math.min(c.high, bHigh) - Math.max(c.low, bLow));
      binVolumes[i] += cVol * (overlap / span);
    }
  }

  let pocIdx = 0;
  let maxBinVol = -1;
  for (let i = 0; i < bins; i++) {
    if (binVolumes[i] > maxBinVol) {
      maxBinVol = binVolumes[i];
      pocIdx = i;
    }
  }
  const pocPrice = binMids[pocIdx];

  const targetVol = totalVol * valueAreaPct;
  let curVol = binVolumes[pocIdx];
  let minVaIdx = pocIdx;
  let maxVaIdx = pocIdx;
  let up = pocIdx + 1;
  let down = pocIdx - 1;

  while (curVol < targetVol && (up < bins || down >= 0)) {
    const upVol = up < bins ? binVolumes[up] : -1;
    const downVol = down >= 0 ? binVolumes[down] : -1;

    if (upVol >= downVol && up < bins) {
      curVol += upVol;
      maxVaIdx = Math.max(maxVaIdx, up);
      up++;
    } else if (down >= 0) {
      curVol += downVol;
      minVaIdx = Math.min(minVaIdx, down);
      down--;
    } else {
      break;
    }
  }

  return {
    pocPrice,
    vahPrice: binMids[maxVaIdx],
    valPrice: binMids[minVaIdx],
    totalVolume: totalVol,
    valueAreaVolume: curVol,
  };
}

export const intervalSeconds: Record<CandleInterval, number> = {
  "1h": 3600,
  "4h": 14400,
  "1d": 86400,
  "1w": 604800,
};

export function normalizeChartHistory(candles: Candle[], interval: CandleInterval): Candle[] {
  // Atlas returns the floored close timestamp. Binance charts use the open.
  return candles.map((candle) => ({
    ...candle,
    time: candle.time + 1 - intervalSeconds[interval],
  }));
}

function latestEma(closes: number[], length: number): number | null {
  if (closes.length < length) return null;
  let ema = closes.slice(0, length).reduce((sum, close) => sum + close, 0) / length;
  const weight = 2 / (length + 1);
  for (const close of closes.slice(length)) ema += weight * (close - ema);
  return ema;
}

function latestRsi(closes: number[], length: number): number | null {
  if (closes.length <= length) return null;
  let averageGain = 0;
  let averageLoss = 0;
  for (let i = 1; i < closes.length; i++) {
    const change = closes[i] - closes[i - 1];
    const gain = Math.max(change, 0);
    const loss = Math.max(-change, 0);
    if (i <= length) {
      averageGain += gain / length;
      averageLoss += loss / length;
    } else {
      averageGain += (gain - averageGain) / length;
      averageLoss += (loss - averageLoss) / length;
    }
  }
  if (averageLoss === 0) return averageGain > 0 ? 100 : 50;
  return 100 - 100 / (1 + averageGain / averageLoss);
}

export function analyzeClosedCandles(candles: Candle[]) {
  const latest = candles.at(-1);
  if (!latest) return null;

  const closes = candles.map((candle) => candle.close);
  const recent = candles.slice(-20);
  const priorVolumes = candles.slice(-21, -1);
  const meanVolume = priorVolumes.reduce((sum, candle) => sum + candle.volume, 0) / 20;

  return {
    close: latest.close,
    ema20: latestEma(closes, 20),
    ema50: latestEma(closes, 50),
    rsi14: latestRsi(closes, 14),
    relativeVolume: priorVolumes.length === 20 && meanVolume > 0 ? latest.volume / meanVolume : null,
    profile: computeVolumeProfile(candles, 50, 0.70, false),
    range: recent.length === 20 ? {
      high: Math.max(...recent.map((candle) => candle.high)),
      low: Math.min(...recent.map((candle) => candle.low)),
    } : null,
  };
}

export function validChartCandle(candle: Candle): boolean {
  return Number.isInteger(candle.time)
    && [candle.open, candle.high, candle.low, candle.close].every((price) => Number.isFinite(price) && price > 0)
    && candle.high >= Math.max(candle.open, candle.close)
    && candle.low <= Math.min(candle.open, candle.close)
    && Number.isFinite(candle.volume) && candle.volume >= 0;
}
