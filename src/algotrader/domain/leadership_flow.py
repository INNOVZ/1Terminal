"""Market-Leadership + Smart-Money Flow scoring for Radar & Watchlist finalists.

Pure, zero-I/O, strictly closed-bar domain scorer combining the four empirical
leader-separation signals:
1. 6h BTC-relative strength (`RS6`, percentage points vs BTC)
2. 1h & 6h turnover surge (`VA1` vs prior 23h avg, `VA6` vs prior 18h avg) with climax taper
3. Spot-vs-Perp CVD absorption (perp taker net flow + optional Binance Spot 1H CVD lead)
4. Binance Top-Trader Position vs Global Retail Account L/S ratio divergence + 6h delta

Direction-aware (`LONG` vs `SHORT`) and fail-open: when optional Spot or positioning
series are unavailable (perp-only symbols or offline archive replay), component weights
renormalize cleanly onto the same 0–100 scale without degrading telemetry.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from algotrader.domain.models import Candle, Direction

WEIGHT_RS6 = 0.35
WEIGHT_TURNOVER = 0.25
WEIGHT_CVD = 0.20
WEIGHT_POSITIONING = 0.20

BAR_INTERVAL_SECONDS = 3600
BAR_STEP_TOLERANCE_SECONDS = 2
BAR_FRESHNESS_MAX_AGE_SECONDS = 7200  # Latest closed 1H bar must be within 2h of reference_at
SPOT_MIN_VOLUME_SHARE_PCT = 5.0  # Minimum Spot share of 6h combined volume to blend Spot CVD
SPOT_FOMO_LIFT_MIN_SHARE_PCT = 10.0  # Minimum Spot share required to lift Perp >+8% FOMO penalty
POSITIONING_MAX_AGE_SECONDS = 9000  # 2.5h max age for 1h Binance L/S ratios
POSITIONING_6H_MIN_SECONDS = 5 * 3600
POSITIONING_6H_MAX_SECONDS = 7 * 3600


@dataclass(frozen=True, slots=True)
class SmartMoneyPositioning:
    """Latest and 6h-ago Binance public top-trader vs global retail L/S ratios."""

    top_trader_ls_ratio: float
    global_ls_ratio: float
    top_trader_prev_6h_ratio: float | None = None
    global_prev_6h_ratio: float | None = None
    observed_at: datetime | None = None
    oldest_observed_at: datetime | None = None
    prev_6h_observed_at: datetime | None = None


def _clamp(val: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, val))


def _bar_close_sec(dt: datetime) -> int:
    """Exact-second UTC bar close key: snaps only Binance's 1ms xx:59:59.999 close to xx:00:00."""
    ts_ms = int(round(dt.timestamp() * 1000.0))
    return (ts_ms + 1) // 1000


def _closed_bars(candles: Sequence[Candle], reference_at: datetime) -> list[Candle]:
    by_close: dict[int, Candle] = {}
    for c in candles:
        if not c.closed or c.closed_at > reference_at:
            continue
        by_close[_bar_close_sec(c.closed_at)] = c
    return sorted(by_close.values(), key=lambda c: c.closed_at)


def _contiguous_fresh_tail(
    candles: Sequence[Candle],
    reference_at: datetime,
    *,
    min_bars: int = 7,
) -> list[Candle]:
    """Return the latest strictly contiguous, fresh 1H closed-bar tail ending within 2h of reference_at."""
    closed = _closed_bars(candles, reference_at)
    if not closed:
        return []
    age_sec = (reference_at - closed[-1].closed_at).total_seconds()
    if age_sec < 0.0 or age_sec > BAR_FRESHNESS_MAX_AGE_SECONDS:
        return []
    tail = [closed[-1]]
    for idx in range(len(closed) - 2, -1, -1):
        step = (tail[-1].closed_at - closed[idx].closed_at).total_seconds()
        if abs(step - BAR_INTERVAL_SECONDS) <= BAR_STEP_TOLERANCE_SECONDS:
            tail.append(closed[idx])
        else:
            break
    tail.reverse()
    return tail if len(tail) >= min_bars else []


def _score_rs6(directional_rs6_pp: float) -> float:
    """Map directional 6h BTC-relative strength (pp) -> 0..100.

    -6pp -> 5, 0pp -> 45, +3pp -> 72, +6pp -> 88, +10pp+ -> 100.
    """
    if directional_rs6_pp <= 0.0:
        return _clamp(45.0 + directional_rs6_pp * 6.5, 5.0, 45.0)
    if directional_rs6_pp <= 3.0:
        return _clamp(45.0 + directional_rs6_pp * 9.0, 45.0, 72.0)
    if directional_rs6_pp <= 8.0:
        return _clamp(72.0 + (directional_rs6_pp - 3.0) * 4.8, 72.0, 96.0)
    return _clamp(96.0 + (directional_rs6_pp - 8.0) * 1.5, 96.0, 100.0)


def _score_turnover(va1: float, va6: float) -> float:
    """Map 1h & 6h turnover surge (VA1, VA6) -> 0..100 with >4.0x VA6 climax penalty."""
    # VA1 component (0..100): quiet coils preserved, sweet spot 1.5x..5.0x, blowoff >5.0x tapers
    if va1 <= 1.0:
        s1 = _clamp(45.0 - (1.0 - va1) * 35.0, 15.0, 45.0)
    elif va1 <= 3.0:
        s1 = _clamp(45.0 + (va1 - 1.0) * 22.0, 45.0, 89.0)
    elif va1 <= 5.0:
        s1 = _clamp(89.0 + (va1 - 3.0) * 1.5, 89.0, 92.0)
    else:
        s1 = _clamp(92.0 - (va1 - 5.0) * 3.0, 62.0, 92.0)

    # VA6 component (0..100): sweet spot 1.5x..4.0x; >4.0x climax penalized sharply
    # (38d backtest: VA6 > 4.0x had 35%-54% stop rate vs 8.6%-18% below 4.0x)
    if va6 <= 1.0:
        s6 = _clamp(45.0 - (1.0 - va6) * 35.0, 15.0, 45.0)
    elif va6 <= 3.0:
        s6 = _clamp(45.0 + (va6 - 1.0) * 24.0, 45.0, 93.0)
    elif va6 <= 4.0:
        s6 = _clamp(93.0 - (va6 - 3.0) * 5.0, 88.0, 93.0)
    elif va6 <= 6.0:
        s6 = _clamp(88.0 - (va6 - 4.0) * 19.0, 50.0, 88.0)
    else:
        s6 = _clamp(50.0 - (va6 - 6.0) * 8.0, 20.0, 50.0)

    return round(0.50 * s1 + 0.50 * s6, 2)


def _net_taker_cvd_ratio(bars: Sequence[Candle]) -> tuple[float | None, float]:
    """Return signed net taker buy ratio in [-1, +1] and total quote volume across bars."""
    total_qv = 0.0
    total_buy_qv = 0.0
    has_taker = False
    for bar in bars:
        qv = float(bar.quote_volume)
        if not math.isfinite(qv) or qv <= 0.0:
            continue
        total_qv += qv
        tb = float(bar.taker_buy_quote_volume)
        if math.isfinite(tb) and tb > 0.0:
            has_taker = True
            total_buy_qv += min(tb, qv)
    if total_qv <= 0.0 or not has_taker:
        return None, total_qv
    ratio = (2.0 * total_buy_qv - total_qv) / total_qv
    return max(-1.0, min(1.0, ratio)), total_qv


def _score_cvd(
    perp_dir_cvd_pct: float | None,
    spot_dir_cvd_pct: float | None,
    spot_volume_share_pct: float | None,
) -> float | None:
    """Map directional Perp CVD & Spot-vs-Perp lead (%) -> 0..100.

    Empirical calibration (38d backtest, n=696):
    - Perp CVD 0%..+8% is the healthy absorption sweet spot (50.3% win, 39.0% T1 on trigger).
    - Perp CVD > +8% without Spot leading is retail leverage FOMO (PF 0.53-0.63) and is penalized.
    - When Spot CVD actively leads Perp CVD (spot_dir_cvd_pct >= perp_dir_cvd_pct > 0),
      the FOMO penalty is lifted and Spot leadership is rewarded.
    """
    if perp_dir_cvd_pct is None and spot_dir_cvd_pct is None:
        return None
    if perp_dir_cvd_pct is None:
        return round(_clamp(50.0 + (spot_dir_cvd_pct or 0.0) * 1.85, 5.0, 98.0), 2)

    spot_leads_perp = (
        spot_dir_cvd_pct is not None
        and spot_dir_cvd_pct > 0.0
        and spot_dir_cvd_pct >= perp_dir_cvd_pct
        and spot_volume_share_pct is not None
        and spot_volume_share_pct >= SPOT_FOMO_LIFT_MIN_SHARE_PCT
    )
    if perp_dir_cvd_pct < 0.0:
        perp_score = _clamp(50.0 + perp_dir_cvd_pct * 2.2, 10.0, 50.0)
    elif perp_dir_cvd_pct <= 8.0:
        # Healthy 0%..+8% absorption sweet spot: 0% -> 50, +4% -> 68, +8% -> 86
        perp_score = _clamp(50.0 + perp_dir_cvd_pct * 4.5, 50.0, 86.0)
    elif spot_leads_perp:
        # Spot is leading the surge -> genuine demand, not perp-only FOMO
        perp_score = _clamp(86.0 + (perp_dir_cvd_pct - 8.0) * 0.4, 86.0, 92.0)
    else:
        # Perp-only FOMO penalty above +8%: +12% -> 73.2, +16% -> 60.4, +22% -> 41.2, +26%+ -> 28
        perp_score = _clamp(86.0 - (perp_dir_cvd_pct - 8.0) * 3.2, 28.0, 86.0)

    if spot_dir_cvd_pct is None:
        return round(perp_score, 2)

    spot_score = _clamp(50.0 + spot_dir_cvd_pct * 1.85, 5.0, 98.0)
    spot_lead_pp = spot_dir_cvd_pct - perp_dir_cvd_pct
    lead_bonus = 0.0
    if spot_dir_cvd_pct > 0.0 and spot_lead_pp > 0.0:
        lead_bonus = min(10.0, spot_lead_pp * 0.45)
    elif spot_dir_cvd_pct < -5.0 and spot_lead_pp < -5.0:
        # Spot actively distributing against perp long (or accumulating against perp short)
        lead_bonus = max(-14.0, spot_lead_pp * 0.50)
    elif perp_dir_cvd_pct > 8.0 and spot_lead_pp < -4.0:
        # Perp-overheated while Spot lags meaningfully behind
        lead_bonus = max(-14.0, (spot_lead_pp + 4.0) * 0.60)

    # Weight Spot more when Spot carries real liquidity (>= 10% of combined volume)
    spot_weight = 0.55 if (spot_volume_share_pct is not None and spot_volume_share_pct >= 10.0) else 0.35
    blended = (1.0 - spot_weight) * perp_score + spot_weight * spot_score + lead_bonus
    return round(_clamp(blended, 5.0, 100.0), 2)


def _score_positioning(
    positioning: SmartMoneyPositioning,
    *,
    is_short: bool,
    reference_at: datetime,
) -> tuple[float, float, float | None] | None:
    """Score Binance Top-Trader vs Global Retail L/S ratio divergence -> (score, div_ratio, delta_6h_pct).

    Requires an explicit timezone-aware `observed_at` (newest constituent timestamp) that is
    not after `reference_at` and not stale (> 2.5h). When `oldest_observed_at` is also provided,
    validates that the older constituent is neither in the future nor stale. Requires an explicit
    `prev_6h_observed_at` within 5h-7h prior before crediting any 6h positioning delta.
    """
    if positioning.observed_at is None or positioning.observed_at.tzinfo is None:
        return None
    newest_age_sec = (reference_at - positioning.observed_at).total_seconds()
    if newest_age_sec < 0.0 or newest_age_sec > POSITIONING_MAX_AGE_SECONDS:
        return None
    if positioning.oldest_observed_at is not None:
        if positioning.oldest_observed_at.tzinfo is None:
            return None
        oldest_age_sec = (reference_at - positioning.oldest_observed_at).total_seconds()
        if oldest_age_sec < 0.0 or oldest_age_sec > POSITIONING_MAX_AGE_SECONDS:
            return None

    top_r = max(0.05, float(positioning.top_trader_ls_ratio))
    glob_r = max(0.05, float(positioning.global_ls_ratio))
    div_ratio = top_r / glob_r
    # Positive log_div means whales are more LONG than retail crowd.
    log_div = math.log(div_ratio)
    dir_log_div = -log_div if is_short else log_div

    delta_6h_pct: float | None = None
    dir_delta_bonus = 0.0
    if (
        positioning.prev_6h_observed_at is not None
        and positioning.prev_6h_observed_at.tzinfo is not None
        and positioning.top_trader_prev_6h_ratio is not None
        and positioning.top_trader_prev_6h_ratio > 0.05
    ):
        span_sec = (positioning.observed_at - positioning.prev_6h_observed_at).total_seconds()
        if POSITIONING_6H_MIN_SECONDS <= span_sec <= POSITIONING_6H_MAX_SECONDS:
            prev_r = float(positioning.top_trader_prev_6h_ratio)
            delta_6h_pct = (top_r - prev_r) / prev_r * 100.0
            dir_delta = -delta_6h_pct if is_short else delta_6h_pct
            dir_delta_bonus = max(-18.0, min(20.0, dir_delta * 1.1))

    # dir_log_div: 0 -> 50, +0.35 (~1.42x) -> 76, +0.60 (~1.82x) -> 95, -0.35 -> 24
    base_score = 50.0 + dir_log_div * 75.0 + dir_delta_bonus
    return round(_clamp(base_score, 5.0, 100.0), 2), round(div_ratio, 3), (
        round(delta_6h_pct, 2) if delta_6h_pct is not None else None
    )


def leadership_tier(score: float) -> str:
    if score >= 75.0:
        return "LEADER"
    if score >= 60.0:
        return "STRONG"
    if score >= 45.0:
        return "NEUTRAL"
    return "LAGGARD"


def compute_leadership_flow(
    *,
    direction: Direction,
    perp_candles_1h: Sequence[Candle],
    btc_candles_1h: Sequence[Candle],
    reference_at: datetime,
    spot_candles_1h: Sequence[Candle] | None = None,
    positioning: SmartMoneyPositioning | None = None,
) -> dict[str, Any] | None:
    """Compute strictly closed-bar, contiguous, synchronized Market-Leadership + Smart-Money Flow dict.

    Returns ``None`` when fewer than 7 contiguous fresh closed 1H perp bars exist.
    Never fabricates RS6 from absolute return when BTC is missing, stale, or misaligned;
    never blends stale, gapped, or sub-5%-volume-share Spot bars.
    """
    closed_perp = _contiguous_fresh_tail(perp_candles_1h, reference_at, min_bars=7)
    if len(closed_perp) < 7:
        return None
    closed_btc = _contiguous_fresh_tail(btc_candles_1h, reference_at, min_bars=7)
    is_short = direction is Direction.SHORT

    perp_now_bar = closed_perp[-1]
    perp_6h_bar = closed_perp[-7]
    c_now = float(perp_now_bar.close)
    c_6h = float(perp_6h_bar.close)
    if not (math.isfinite(c_now) and math.isfinite(c_6h) and c_6h > 0.0):
        return None
    abs_6h_pct = (c_now - c_6h) / c_6h * 100.0

    # Strict Perp-BTC timestamp synchronization: only compute RS6 when BTC has contiguous
    # closed bars matching the exact same now & 6h-ago timestamps as the candidate.
    rs6_pp: float | None = None
    rs6_score: float | None = None
    if closed_btc:
        btc_by_key = {_bar_close_sec(b.closed_at): b for b in closed_btc}
        b_now_bar = btc_by_key.get(_bar_close_sec(perp_now_bar.closed_at))
        b_6h_bar = btc_by_key.get(_bar_close_sec(perp_6h_bar.closed_at))
        if b_now_bar is not None and b_6h_bar is not None:
            b_now = float(b_now_bar.close)
            b_6h = float(b_6h_bar.close)
            if math.isfinite(b_now) and math.isfinite(b_6h) and b_6h > 0.0:
                btc_6h_pct = (b_now - b_6h) / b_6h * 100.0
                rs6_pp = abs_6h_pct - btc_6h_pct
                dir_rs6_pp = -rs6_pp if is_short else rs6_pp
                rs6_score = round(_score_rs6(dir_rs6_pp), 2)

    # 1h & 6h turnover surge (VA1 vs prior 23h avg, VA6 vs prior 18h avg) on contiguous tail
    recent24 = closed_perp[-24:]
    va1 = 1.0
    if len(recent24) >= 8:
        last_1h_qv = float(recent24[-1].quote_volume)
        prev_bars = recent24[:-1]
        avg_prev_1h = sum(float(b.quote_volume) for b in prev_bars) / len(prev_bars)
        if math.isfinite(last_1h_qv) and math.isfinite(avg_prev_1h) and avg_prev_1h > 0.0:
            va1 = max(0.1, min(15.0, last_1h_qv / avg_prev_1h))
    va6 = 1.0
    if len(recent24) >= 12:
        last6_avg = sum(float(b.quote_volume) for b in recent24[-6:]) / 6.0
        prior_bars = recent24[:-6]
        prior_avg = sum(float(b.quote_volume) for b in prior_bars) / len(prior_bars)
        if math.isfinite(last6_avg) and math.isfinite(prior_avg) and prior_avg > 0.0:
            va6 = max(0.1, min(10.0, last6_avg / prior_avg))
    turnover_score = _score_turnover(va1, va6)

    # 6h Perp & optional strictly-aligned, material-share Spot CVD absorption
    sources = ["ohlcv_1h"]
    perp_last6 = closed_perp[-6:]
    perp_cvd_raw, perp_6h_qv = _net_taker_cvd_ratio(perp_last6)
    perp_dir_cvd_pct = (
        ((-perp_cvd_raw if is_short else perp_cvd_raw) * 100.0)
        if perp_cvd_raw is not None
        else None
    )

    spot_dir_cvd_pct: float | None = None
    spot_lead_pp: float | None = None
    spot_volume_share_pct: float | None = None
    if spot_candles_1h:
        spot_by_key = {_bar_close_sec(b.closed_at): b for b in _closed_bars(spot_candles_1h, reference_at)}
        aligned_spot = [spot_by_key.get(_bar_close_sec(b.closed_at)) for b in perp_last6]
        if all(bar is not None for bar in aligned_spot):
            spot_bars_6 = [bar for bar in aligned_spot if bar is not None]
            spot_cvd_raw, spot_6h_qv = _net_taker_cvd_ratio(spot_bars_6)
            combined_6h_qv = spot_6h_qv + perp_6h_qv
            share_pct = (spot_6h_qv / combined_6h_qv * 100.0) if (spot_6h_qv > 0.0 and combined_6h_qv > 0.0) else 0.0
            if spot_cvd_raw is not None and share_pct >= SPOT_MIN_VOLUME_SHARE_PCT:
                sources.append("spot_1h")
                spot_dir_cvd_pct = (-spot_cvd_raw if is_short else spot_cvd_raw) * 100.0
                spot_volume_share_pct = share_pct
                if perp_dir_cvd_pct is not None:
                    spot_lead_pp = spot_dir_cvd_pct - perp_dir_cvd_pct

    cvd_score = _score_cvd(perp_dir_cvd_pct, spot_dir_cvd_pct, spot_volume_share_pct)

    # Optional timestamp-validated Binance Top-Trader vs Global Retail positioning divergence
    pos_score: float | None = None
    whale_div_ratio: float | None = None
    top_delta_6h_pct: float | None = None
    pos_valid = False
    if positioning is not None:
        pos_res = _score_positioning(positioning, is_short=is_short, reference_at=reference_at)
        if pos_res is not None:
            pos_score, whale_div_ratio, top_delta_6h_pct = pos_res
            pos_valid = True
            sources.append("binance_ls_ratios")

    # Renormalize weights cleanly across available, verified components
    weighted_terms: list[tuple[float, float]] = [
        (WEIGHT_TURNOVER, turnover_score),
    ]
    if rs6_score is not None:
        weighted_terms.append((WEIGHT_RS6, rs6_score))
    if cvd_score is not None:
        weighted_terms.append((WEIGHT_CVD, cvd_score))
    if pos_score is not None:
        weighted_terms.append((WEIGHT_POSITIONING, pos_score))

    total_weight = sum(w for w, _ in weighted_terms)
    composite = round(
        _clamp(sum(w * s for w, s in weighted_terms) / total_weight if total_weight > 0 else 50.0),
        1,
    )

    components: dict[str, float | None] = {
        "rs6": rs6_score,
        "turnover": turnover_score,
        "cvd": cvd_score,
        "positioning": pos_score,
    }
    return {
        "score": composite,
        "tier": leadership_tier(composite),
        "direction": direction.value,
        "computed_at": reference_at.isoformat(),
        "rs6_pp": round(rs6_pp, 2) if rs6_pp is not None else None,
        "abs_6h_pct": round(abs_6h_pct, 2),
        "va1": round(va1, 2),
        "va6": round(va6, 2),
        "perp_cvd_6h_pct": round(perp_dir_cvd_pct, 1) if perp_dir_cvd_pct is not None else None,
        "spot_cvd_6h_pct": round(spot_dir_cvd_pct, 1) if spot_dir_cvd_pct is not None else None,
        "spot_lead_pp": round(spot_lead_pp, 1) if spot_lead_pp is not None else None,
        "spot_volume_share_pct": (
            round(spot_volume_share_pct, 1) if spot_volume_share_pct is not None else None
        ),
        "top_trader_ls_ratio": (
            round(float(positioning.top_trader_ls_ratio), 3)
            if (positioning is not None and pos_valid)
            else None
        ),
        "global_ls_ratio": (
            round(float(positioning.global_ls_ratio), 3)
            if (positioning is not None and pos_valid)
            else None
        ),
        "whale_divergence_ratio": whale_div_ratio,
        "top_trader_delta_6h_pct": top_delta_6h_pct,
        "components": components,
        "sources": sources,
    }


def is_leadership_flow_fresh(
    payload: Mapping[str, Any] | None,
    reference_at: datetime,
    *,
    max_age_hours: float = 6.0,
) -> bool:
    """Return True only when payload has a valid `computed_at` within `max_age_hours` of reference_at."""
    if not isinstance(payload, Mapping):
        return False
    raw_ts = payload.get("computed_at")
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return False
    try:
        dt = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    if dt.tzinfo is None:
        return False
    age_sec = (reference_at - dt).total_seconds()
    return -60.0 <= age_sec <= max_age_hours * 3600.0


def extract_leadership_flow_score(payload: Mapping[str, Any] | None) -> float | None:
    """Safely extract numeric leadership_flow score from an opportunity/episode dict."""
    if not isinstance(payload, Mapping):
        return None
    raw = payload.get("score")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
        return float(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = float(raw.strip())
            return parsed if math.isfinite(parsed) else None
        except ValueError:
            return None
    return None

