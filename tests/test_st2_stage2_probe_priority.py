"""Tests for bounded ST2 OHLCV probe priority inside Core's existing Stage-2 budget."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from algotrader.application.crypto_screener import CryptoOpportunityScreener
from algotrader.application.ranked_st2_observer import RankedST2Observer
from algotrader.config import Settings
from algotrader.domain.models import (
    Candle,
    DerivativesSnapshot,
    Direction,
    MarketKind,
    Quote,
    Venue,
)
from algotrader.domain.scan_observations import RecordedCall, ScanDecisionJournal, ScanRecord
from algotrader.domain.st2_prequal import ST2_PROBE_CAP
from tests.conftest import make_instrument
from tests.test_scan_replay import Macro
from tests.test_screener_publication_policy import _opportunity

D = Decimal
START = datetime(2026, 12, 18, 8, 1, tzinfo=UTC)
DEFAULT_RS6_BOOST = D("0.045")
DEFAULT_VOL = D("5000000")
DEFAULT_CHG24 = D("4.5")
DEFAULT_FUNDING = D("0.00005")


def _btc_1h(now: datetime, count: int = 200) -> list[Candle]:
    end_close = now.replace(minute=0, second=0, microsecond=0)
    first_open = end_close - timedelta(hours=count)
    bars: list[Candle] = []
    px = D("45000")
    for idx in range(count):
        o_at = first_open + timedelta(hours=idx)
        c_at = o_at + timedelta(hours=1)
        bars.append(
            Candle(
                opened_at=o_at,
                closed_at=c_at,
                open=px,
                high=px * D("1.002"),
                low=px * D("0.998"),
                close=px,
                volume=D("1000"),
                quote_volume=D("45000000"),
                closed=True,
            )
        )
    return bars


def _st2_passing_candles(now: datetime, *, rs6_boost: Decimal = DEFAULT_RS6_BOOST) -> tuple[list[Candle], list[Candle]]:
    """Build deterministic 1h (180 bars) & 4h (60 bars) histories that pass all ST2 OHLCV rules."""
    end_close = now.replace(minute=0, second=0, microsecond=0)
    count_1h = 180
    first_open_1h = end_close - timedelta(hours=count_1h)
    c1h: list[Candle] = []
    base = D("1.00")
    for idx in range(count_1h):
        o_at = first_open_1h + timedelta(hours=idx)
        c_at = o_at + timedelta(hours=1)
        # Linear ramp over the last 10 bars with slope rs6_boost / 6 per bar so every 6-bar
        # window across back=0..3 has rs6 >= rs6_boost (>= +3.5pp) and close > 1h EMA20,
        # while ret24 stays <= +7.5% (inside [-2%, +8.5%]).
        rel = idx - (count_1h - 10)
        close = base if rel <= 0 else base * (D("1") + rs6_boost * D(rel) / D("6"))
        c1h.append(
            Candle(
                opened_at=o_at,
                closed_at=c_at,
                open=close * D("0.999"),
                high=close * D("1.004"),
                low=close * D("0.996"),
                close=close,
                volume=D("500000"),
                quote_volume=D("500000"),
                closed=True,
            )
        )

    # 4h candles: tight compression (bw <= 0.22) with final close below current 1h close
    aligned_4h_close = end_close - timedelta(hours=end_close.hour % 4)
    count_4h = 60
    first_open_4h = aligned_4h_close - timedelta(hours=4 * count_4h)
    c4h: list[Candle] = []
    for idx in range(count_4h):
        o_at = first_open_4h + timedelta(hours=4 * idx)
        c_at = o_at + timedelta(hours=4)
        close = base * (D("1") + D("0.0005") * D(idx) / D(count_4h))
        c4h.append(
            Candle(
                opened_at=o_at,
                closed_at=c_at,
                open=close * D("0.999"),
                high=close * D("1.005"),
                low=close * D("0.995"),
                close=close,
                volume=D("2000000"),
                quote_volume=D("2000000"),
                closed=True,
            )
        )
    return c1h, c4h


class _FakeMarket:
    def __init__(
        self,
        instruments: list[Any],
        quotes: list[Quote],
        candles_by_key: dict[tuple[str, str], list[Candle]],
    ) -> None:
        self._instruments = instruments
        self._quotes = quotes
        self._candles = candles_by_key

    async def instruments(self) -> list[Any]:
        return list(self._instruments)

    async def quotes(self, _: Any) -> list[Quote]:
        return list(self._quotes)

    async def candles(self, instrument: Any, interval: str, limit: int) -> list[Candle]:
        return list(self._candles.get((instrument.id.symbol, interval), ()))[-limit:]


class _FakeDerivatives:
    def __init__(self, observed_at: datetime) -> None:
        self.calls: list[str] = []
        self._observed_at = observed_at

    async def derivatives_snapshot(self, instrument: Any) -> DerivativesSnapshot:
        self.calls.append(instrument.id.symbol)
        return DerivativesSnapshot(
            funding_rate=D("0.00005"),
            basis_rate=D("0.0001"),
            open_interest=D("2000000"),
            open_interest_change_1h=D("0.005"),
            open_interest_change_4h=D("0.01"),
            open_interest_change_7d=D("0.03"),
            taker_buy_sell_ratio=D("1.05"),
            bid_depth_notional=D("500000"),
            ask_depth_notional=D("500000"),
            observed_at=self._observed_at,
            component_observed_at={
                "premium": self._observed_at,
                "open_interest": self._observed_at,
                "depth": self._observed_at,
                "depth_event": self._observed_at,
            },
        )


def _quote(inst: Any, *, vol: Decimal = DEFAULT_VOL, chg24: Decimal = DEFAULT_CHG24, funding: Decimal = DEFAULT_FUNDING) -> Quote:
    return Quote(
        instrument_id=inst.id,
        bid=D("1.044"),
        ask=D("1.045"),
        last=D("1.0445"),
        quote_volume_24h=vol,
        price_change_pct_24h=chg24,
        funding_rate=funding,
        basis_pct=D("0.0001"),
        observed_at=START,
    )


@pytest.mark.parametrize("base_v3_enabled", [False, True])
async def test_st2_ohlcv_leader_admitted_to_stage2_and_picked_by_observer_without_core_weakening(
    base_v3_enabled: bool,
) -> None:
    """An ST2 OHLCV leader with no Core Stage-1 setup and no funding anomaly gets Stage-2 derivatives
    inside the existing budget, emits zero false Core Radar cards, and is picked by RankedST2Observer."""
    btc_inst = make_instrument(symbol="BTCUSDT", venue=Venue.BINANCE_USDM, market_kind=MarketKind.FUTURES)
    kava_inst = make_instrument(symbol="KAVAUSDT", venue=Venue.BINANCE_USDM, market_kind=MarketKind.FUTURES)
    noise_insts = [
        make_instrument(symbol=f"NOISE{i:02d}USDT", venue=Venue.BINANCE_USDM, market_kind=MarketKind.FUTURES)
        for i in range(40)
    ]
    all_insts = [btc_inst, kava_inst, *noise_insts]

    kava_1h, kava_4h = _st2_passing_candles(START, rs6_boost=D("0.045"))
    candles: dict[tuple[str, str], list[Candle]] = {
        ("BTCUSDT", "1h"): _btc_1h(START),
        ("KAVAUSDT", "1h"): kava_1h,
        ("KAVAUSDT", "4h"): kava_4h,
    }
    quotes = [
        _quote(btc_inst, vol=D("500000000"), chg24=D("0.0")),
        # KAVA has neutral funding/basis (would NOT enter ranked_probes on its own)
        _quote(kava_inst, vol=D("9500000"), chg24=D("4.5"), funding=D("0.00005")),
        # 40 generic class-0 funding anomaly probes (more than DISCOVERY_PROBE_LIMIT=30)
        *(_quote(i, vol=D("3000000"), chg24=D("1.0"), funding=D("-0.0002")) for i in noise_insts),
    ]

    class _NoCoreSetupScreener(CryptoOpportunityScreener):
        async def _evaluate_single(self, **kw: Any) -> list[Any]:
            inst = kw["inst"]
            if kw.get("candle_cache") is not None:
                c1 = await kw["market"].candles(inst, "1h", 240)
                c4 = await kw["market"].candles(inst, "4h", 480)
                kw["candle_cache"][inst.id.symbol] = (c1, c4, ())
            return []

    settings = Settings(
        _env_file=None,
        stage2_capacity_rollover_enabled=False,  # probe_limit = 30, forced contention with 40 noise probes
        kinetic_ignition_v33_enabled=False,
        early_recovery_enabled=True,
        st2_v3_shadow_enabled=base_v3_enabled,
        st2_entry_shadow_enabled=base_v3_enabled,
    )
    journal = ScanDecisionJournal()
    screener = _NoCoreSetupScreener(
        settings, Macro(), journal=journal, feature_contract="discovery_v2", evaluated_at=START,
    )
    class _RecordingMarket(_FakeMarket):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.recorded: list[RecordedCall] = []

        async def instruments(self) -> list[Any]:
            res = await super().instruments()
            self.recorded.append(RecordedCall("instruments", len(self.recorded), {}, res))
            return res

        async def quotes(self, insts: Any) -> list[Quote]:
            res = await super().quotes(insts)
            self.recorded.append(RecordedCall("quotes", len(self.recorded), {}, res))
            return res

        async def candles(self, instrument: Any, interval: str, limit: int) -> list[Candle]:
            res = await super().candles(instrument, interval, limit)
            self.recorded.append(
                RecordedCall(
                    "candles",
                    len(self.recorded),
                    {"instrument": instrument, "interval": interval, "limit": limit},
                    res,
                )
            )
            return res

    class _RecordingDerivatives(_FakeDerivatives):
        def __init__(self, observed_at: datetime) -> None:
            super().__init__(observed_at)
            self.recorded: list[RecordedCall] = []

        async def derivatives_snapshot(self, instrument: Any) -> DerivativesSnapshot:
            res = await super().derivatives_snapshot(instrument)
            self.recorded.append(
                RecordedCall(
                    "derivatives_snapshot",
                    len(self.recorded),
                    {"instrument": instrument},
                    res,
                )
            )
            return res

    market = _RecordingMarket(all_insts, quotes, candles)
    derivs = _RecordingDerivatives(observed_at=START)
    opps = await screener.screen(market, derivs, max_symbols=100, enforce_quality=True)

    # 1. Core Radar stays clean (0 false Core candidates published)
    assert opps == []
    # 2. KAVAUSDT admitted into Stage-2 probes ahead of class-0 funding noise, within probe_limit=30
    assert "KAVAUSDT" in derivs.calls
    assert len(derivs.calls) == 30
    assert screener.scan_counts["st2_ohlcv_ready"] == 1
    assert screener.scan_counts["st2_probe_admitted"] == 1
    # 3. No false recovery displacement blame when recovery_probe_admitted == 0
    assert screener.scan_counts["recovery_probe_admitted"] == 0
    assert screener.scan_counts["recovery_displaced_probes"] == 0

    # 4. RankedST2Observer sees KAVAUSDT's fresh derivatives in the captured ScanRecord and picks it!
    record = ScanRecord(
        scan_id="test-st2-probe-scan",
        started_at=START,
        completed_at=START + timedelta(seconds=5),
        status="complete",
        identity={"policy": "test"},
        request={"configuration": {"policy": "test"}},
        inputs=tuple(market.recorded + derivs.recorded),
        decisions=tuple(journal.snapshot()),
        opportunities=(),
        counts=dict(screener.scan_counts),
        cohort=(),
    )
    observer = RankedST2Observer()
    report = observer.observe(record)
    assert report["status"] == "observed"
    assert report["eligible_count"] == 1
    alerts = report["alerts"]
    assert isinstance(alerts, dict)
    assert alerts["rs6"]["symbol"] == "KAVAUSDT"


async def test_st2_probes_never_displace_core_shortlist_recovery_or_track_b_and_respect_cap() -> None:
    """ST2 probes sit strictly below shortlist, recovery, and Track-B (ready/VVI), and cap at ST2_PROBE_CAP."""
    btc_inst = make_instrument(symbol="BTCUSDT", venue=Venue.BINANCE_USDM, market_kind=MarketKind.FUTURES)
    shortlist_insts = [
        make_instrument(symbol=f"SHORT{i:02d}USDT", venue=Venue.BINANCE_USDM, market_kind=MarketKind.FUTURES)
        for i in range(10)
    ]
    ready_insts = [
        make_instrument(symbol=f"READY{i:02d}USDT", venue=Venue.BINANCE_USDM, market_kind=MarketKind.FUTURES)
        for i in range(25)
    ]
    # 14 ST2 OHLCV passers — should be capped at ST2_PROBE_CAP (10) AND only get remaining probe_limit slots
    st2_insts = [
        make_instrument(symbol=f"STLEAD{i:02d}USDT", venue=Venue.BINANCE_USDM, market_kind=MarketKind.FUTURES)
        for i in range(14)
    ]
    all_insts = [btc_inst, *shortlist_insts, *ready_insts, *st2_insts]

    candles: dict[tuple[str, str], list[Candle]] = {("BTCUSDT", "1h"): _btc_1h(START)}
    for idx, inst in enumerate(st2_insts):
        c1, c4 = _st2_passing_candles(START, rs6_boost=D("0.036") + D(idx) * D("0.001"))
        candles[(inst.id.symbol, "1h")] = c1
        candles[(inst.id.symbol, "4h")] = c4

    quotes = [
        _quote(btc_inst, vol=D("500000000"), chg24=D("0.0")),
        *(_quote(i, vol=D("8000000"), chg24=D("2.0")) for i in shortlist_insts),
        *(_quote(i, vol=D("6000000"), chg24=D("2.0"), funding=D("-0.0002")) for i in ready_insts),
        *(_quote(i, vol=D("4000000"), chg24=D("4.0"), funding=D("0.00005")) for i in st2_insts),
    ]

    proto = replace(
        _opportunity(Direction.LONG),
        suggested_stop=D("95"),
        suggested_targets=(D("110"), D("115"), D("120")),
        risk_reward_ratio=D("3"),
        taker_ratio=D("1.1"),
        evaluated_at=START,
    )

    class _PriorityScreener(CryptoOpportunityScreener):
        async def _evaluate_single(self, **kw: Any) -> list[Any]:
            inst = kw["inst"]
            sym = inst.id.symbol
            if kw.get("explicit_derivatives") is not None:
                return []
            if kw.get("candle_cache") is not None:
                c1 = await kw["market"].candles(inst, "1h", 240)
                c4 = await kw["market"].candles(inst, "4h", 480)
                kw["candle_cache"][sym] = (c1, c4, ())
            if sym.startswith("SHORT"):
                return [replace(proto, instrument=inst)]
            if sym.startswith("READY"):
                self._stage1_ready_symbols.add(sym)
            return []

    # Case 1: rollover disabled -> probe_limit = 30. 25 READY probes take 25 slots, leaving only 5 for ST2 (< ST2_PROBE_CAP=10)
    settings_tight = Settings(
        _env_file=None,
        stage2_capacity_rollover_enabled=False,
        kinetic_ignition_v33_enabled=False,
        early_recovery_enabled=False,
    )
    scr1 = _PriorityScreener(settings_tight, Macro(), feature_contract="discovery_v2", evaluated_at=START)
    derivs1 = _FakeDerivatives(observed_at=START)
    await scr1.screen(_FakeMarket(all_insts, quotes, candles), derivs1, max_symbols=100, enforce_quality=True)

    admitted1 = set(derivs1.calls)
    assert all(i.id.symbol in admitted1 for i in shortlist_insts)
    assert all(i.id.symbol in admitted1 for i in ready_insts)  # Zero Track-B displaced!
    assert scr1.scan_counts["st2_ohlcv_ready"] == 14
    assert scr1.scan_counts["st2_probe_admitted"] == 5
    # Highest-rs6 ST2 leaders (STLEAD13..STLEAD09) got the 5 remaining slots
    assert {f"STLEAD{i:02d}USDT" for i in range(9, 14)}.issubset(admitted1)
    assert len(derivs1.calls) == 10 + 30

    # Case 2: rollover enabled -> probe_limit = 65 (plenty of room), ST2 still capped at ST2_PROBE_CAP = 10
    settings_rollover = Settings(
        _env_file=None,
        stage2_capacity_rollover_enabled=True,
        kinetic_ignition_v33_enabled=False,
        early_recovery_enabled=False,
    )
    scr2 = _PriorityScreener(settings_rollover, Macro(), feature_contract="discovery_v2", evaluated_at=START)
    derivs2 = _FakeDerivatives(observed_at=START)
    await scr2.screen(_FakeMarket(all_insts, quotes, candles), derivs2, max_symbols=100, enforce_quality=True)

    assert scr2.scan_counts["st2_ohlcv_ready"] == 14
    assert scr2.scan_counts["st2_probe_admitted"] == ST2_PROBE_CAP == 10
    assert len(derivs2.calls) <= scr2.scan_counts["stage2_budget"]


async def test_st2_probe_exclusions_block_top10_wide_spread_and_short_scans() -> None:
    """Already-Top-10 coins, wide-spread coins, and SHORT-only scans never enter ST2 probes."""
    btc_inst = make_instrument(symbol="BTCUSDT", venue=Venue.BINANCE_USDM, market_kind=MarketKind.FUTURES)
    top10_inst = make_instrument(symbol="PUMPEDUSDT", venue=Venue.BINANCE_USDM, market_kind=MarketKind.FUTURES)
    wide_inst = make_instrument(symbol="WIDEUSDT", venue=Venue.BINANCE_USDM, market_kind=MarketKind.FUTURES)
    clean_inst = make_instrument(symbol="CLEANUSDT", venue=Venue.BINANCE_USDM, market_kind=MarketKind.FUTURES)
    all_insts = [btc_inst, top10_inst, wide_inst, clean_inst]

    c1, c4 = _st2_passing_candles(START, rs6_boost=D("0.045"))
    candles: dict[tuple[str, str], list[Candle]] = {
        ("BTCUSDT", "1h"): _btc_1h(START),
        ("PUMPEDUSDT", "1h"): c1,
        ("PUMPEDUSDT", "4h"): c4,
        ("WIDEUSDT", "1h"): c1,
        ("WIDEUSDT", "4h"): c4,
        ("CLEANUSDT", "1h"): c1,
        ("CLEANUSDT", "4h"): c4,
    }
    quotes = [
        _quote(btc_inst, vol=D("500000000"), chg24=D("0.0")),
        _quote(top10_inst, vol=D("5000000"), chg24=D("15.0"), funding=D("0.00005")),  # already top10 >= +10%
        Quote(
            instrument_id=wide_inst.id,
            bid=D("1.000"),
            ask=D("1.010"),  # ~100 bps spread > 25 bps
            last=D("1.005"),
            quote_volume_24h=D("5000000"),
            price_change_pct_24h=D("4.5"),
            funding_rate=D("0.00005"),
            observed_at=START,
        ),
        _quote(clean_inst, vol=D("5000000"), chg24=D("4.5"), funding=D("0.00005")),
    ]

    class _NoCoreSetupScreener(CryptoOpportunityScreener):
        async def _evaluate_single(self, **kw: Any) -> list[Any]:
            inst = kw["inst"]
            if kw.get("candle_cache") is not None:
                cc1 = await kw["market"].candles(inst, "1h", 240)
                cc4 = await kw["market"].candles(inst, "4h", 480)
                kw["candle_cache"][inst.id.symbol] = (cc1, cc4, ())
            return []

    settings = Settings(_env_file=None, kinetic_ignition_v33_enabled=False, early_recovery_enabled=False)

    # Normal scan: only CLEANUSDT enters ST2 probes
    scr_long = _NoCoreSetupScreener(settings, Macro(), feature_contract="discovery_v2", evaluated_at=START)
    derivs_long = _FakeDerivatives(observed_at=START)
    await scr_long.screen(_FakeMarket(all_insts, quotes, candles), derivs_long, max_symbols=20)
    assert derivs_long.calls == ["CLEANUSDT"]
    assert scr_long.scan_counts["st2_ohlcv_ready"] == 1
    assert scr_long.scan_counts["st2_probe_admitted"] == 1

    # SHORT-only scan: ST2 long probe priority stays off
    scr_short = _NoCoreSetupScreener(settings, Macro(), feature_contract="discovery_v2", evaluated_at=START)
    derivs_short = _FakeDerivatives(observed_at=START)
    await scr_short.screen(
        _FakeMarket(all_insts, quotes, candles),
        derivs_short,
        max_symbols=20,
        target_direction=Direction.SHORT,
    )
    assert derivs_short.calls == []
    assert scr_short.scan_counts["st2_ohlcv_ready"] == 0
    assert scr_short.scan_counts["st2_probe_admitted"] == 0


async def test_bw055_uptrend_uses_unused_st2_probe_cap_without_displacing_baseline_st2() -> None:
    """Liquid `BW_055_UPTREND` Stage-1 leaders share unused slots inside `ST2_PROBE_CAP` (10)
    so they are not omitted at Stage 2, while never displacing baseline ST2 or exceeding the cap."""
    btc_inst = make_instrument(symbol="BTCUSDT", venue=Venue.BINANCE_USDM, market_kind=MarketKind.FUTURES)
    base_inst = make_instrument(symbol="BASEUSDT", venue=Venue.BINANCE_USDM, market_kind=MarketKind.FUTURES)
    wide_inst = make_instrument(symbol="FRAXUSDT", venue=Venue.BINANCE_USDM, market_kind=MarketKind.FUTURES)
    all_insts = [btc_inst, base_inst, wide_inst]

    c1_base, c4_base = _st2_passing_candles(START, rs6_boost=D("0.045"))
    c1_wide, _ = _st2_passing_candles(START, rs6_boost=D("0.055"))
    last_close = c1_wide[-1].close
    interval = timedelta(hours=4)
    end4 = START.replace(hour=START.hour - START.hour % 4, minute=0, second=0, microsecond=0)
    wide_4h: list[Candle] = []
    for idx in range(200):
        opened = end4 - (200 - idx) * interval
        if idx < 180:
            close = last_close * (D("0.68") + D("0.0004") * idx)
        else:
            step = idx - 180
            close = last_close * (D("0.76") + D("0.012") * step)
        wide_4h.append(
            Candle(
                opened,
                opened + interval - timedelta(milliseconds=1),
                close,
                close * D("1.015"),
                close * D("0.985"),
                close,
                D("100"),
                D("10000"),
            )
        )

    candles = {
        ("BTCUSDT", "1h"): _btc_1h(START),
        ("BASEUSDT", "1h"): c1_base,
        ("BASEUSDT", "4h"): c4_base,
        ("FRAXUSDT", "1h"): c1_wide,
        ("FRAXUSDT", "4h"): wide_4h,
    }
    quotes = [
        _quote(btc_inst, vol=D("500000000"), chg24=D("0.0"), funding=D("0.0001")),
        _quote(base_inst, vol=D("8000000"), chg24=D("4.5"), funding=D("0.00005")),
        _quote(wide_inst, vol=D("12000000"), chg24=D("5.5"), funding=D("0.00005")),
    ]

    class _NoCoreSetupScreener(CryptoOpportunityScreener):
        async def _evaluate_single(self, **kw: Any) -> list[Any]:
            inst = kw["inst"]
            if kw.get("candle_cache") is not None:
                cc1 = await kw["market"].candles(inst, "1h", 240)
                cc4 = await kw["market"].candles(inst, "4h", 480)
                kw["candle_cache"][inst.id.symbol] = (cc1, cc4, ())
            return []

    settings = Settings(_env_file=None, kinetic_ignition_v33_enabled=False, early_recovery_enabled=False)
    scr = _NoCoreSetupScreener(settings, Macro(), feature_contract="discovery_v2", evaluated_at=START)
    derivs = _FakeDerivatives(observed_at=START)
    await scr.screen(_FakeMarket(all_insts, quotes, candles), derivs, max_symbols=20)
    assert "BASEUSDT" in derivs.calls
    assert "FRAXUSDT" in derivs.calls
    assert scr.scan_counts["st2_ohlcv_ready"] == 1
    assert scr.scan_counts["st2_probe_admitted"] == 1
    assert scr.scan_counts["st2_bw055_ohlcv_ready"] == 1
    assert scr.scan_counts["st2_bw055_probe_admitted"] == 1
