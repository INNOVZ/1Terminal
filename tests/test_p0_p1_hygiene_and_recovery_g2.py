from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from algotrader.adapters.binance.base import classify_binance_instrument
from algotrader.adapters.binance.futures import BinanceUsdmAdapter
from algotrader.application.macro_service import MacroIntelligenceService
from algotrader.application.radar_service import reconcile_radar_cohort
from algotrader.application.ranked_st2_observer import ARMS, RankedST2Observer
from algotrader.domain.models import (
    AssetClass,
    Candle,
    Instrument,
    InstrumentId,
    MarketKind,
    Venue,
)
from algotrader.domain.scan_observations import RecordedCall
from tests.test_early_recovery import (
    _build_recovery_history,
    _FakeMarket,
    _make_derivs,
    _make_inst,
    _make_quote,
)
from tests.test_ranked_st2_observer import AT as ST2_AT
from tests.test_ranked_st2_observer import _record as _st2_record

D = Decimal


def _binance_symbol_item(
    symbol: str,
    base: str,
    *,
    quote: str = "USDT",
    status: str = "TRADING",
    contract_type: str | None = "PERPETUAL",
    underlying_type: str | None = "COIN",
    underlying_subtypes: list[str] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "symbol": symbol,
        "baseAsset": base,
        "quoteAsset": quote,
        "status": status,
        "filters": [
            {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
            {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
            {"filterType": "MIN_NOTIONAL", "notional": "5"},
        ],
    }
    if contract_type is not None:
        item["contractType"] = contract_type
    if underlying_type is not None:
        item["underlyingType"] = underlying_type
    if underlying_subtypes is not None:
        item["underlyingSubType"] = underlying_subtypes
    return item


def test_classify_binance_instrument_gates_tradfi_and_index_perps() -> None:
    # Real crypto COIN perpetuals (including ALLOUSDT) -> CRYPTO & trading=True
    for sym, base, subs in (
        ("BTCUSDT", "BTC", ["PoW", "Crypto"]),
        ("ALLOUSDT", "ALLO", ["AI", "Crypto"]),
        ("LITUSDT", "LIT", ["DeFi", "Crypto"]),
    ):
        asset_class, trading = classify_binance_instrument(
            MarketKind.FUTURES,
            _binance_symbol_item(sym, base, underlying_type="COIN", underlying_subtypes=subs),
        )
        assert asset_class is AssetClass.CRYPTO
        assert trading is True

    # Crypto Index perpetuals (BTCDOMUSDT, ALLUSDT) -> INDEX & trading=False
    for sym, base in (("BTCDOMUSDT", "BTCDOM"), ("ALLUSDT", "ALL")):
        asset_class, trading = classify_binance_instrument(
            MarketKind.FUTURES,
            _binance_symbol_item(
                sym, base, underlying_type="INDEX", underlying_subtypes=["Index", "Crypto"]
            ),
        )
        assert asset_class is AssetClass.INDEX
        assert trading is False

    # TradFi Equity perpetuals (SOXLUSDT, TSLAUSDT) -> EQUITY & trading=False
    for sym, base, ut in (
        ("SOXLUSDT", "SOXL", "EQUITY"),
        ("HK0700USDT", "HK0700", "HK_EQUITY"),
        ("TSMCUSDT", "TSMC", "TW_EQUITY"),
    ):
        asset_class, trading = classify_binance_instrument(
            MarketKind.FUTURES,
            _binance_symbol_item(
                sym,
                base,
                contract_type="TRADIFI_PERPETUAL",
                underlying_type=ut,
                underlying_subtypes=["TradFi"],
            ),
        )
        assert asset_class is AssetClass.EQUITY
        assert trading is False

    # TradFi Commodity / FX / Pre-IPO perpetuals -> FUTURE & trading=False
    for sym, base, ut in (
        ("XAUUSDT", "XAU", "COMMODITY"),
        ("USDBRLUSDT", "USDBRL", "FX"),
        ("OPENAIUSDT", "OPENAI", "PREMARKET"),
    ):
        asset_class, trading = classify_binance_instrument(
            MarketKind.FUTURES,
            _binance_symbol_item(
                sym,
                base,
                contract_type="TRADIFI_PERPETUAL",
                underlying_type=ut,
                underlying_subtypes=["TradFi"],
            ),
        )
        assert asset_class is AssetClass.FUTURE
        assert trading is False

    # Delivery contract with COIN underlying -> CRYPTO & trading=False
    asset_class, trading = classify_binance_instrument(
        MarketKind.FUTURES,
        _binance_symbol_item(
            "BTCUSDT_261225", "BTC", contract_type="CURRENT_QUARTER", underlying_type="COIN"
        ),
    )
    assert asset_class is AssetClass.CRYPTO
    assert trading is False

    # Backward-compatible minimal fixture (omits underlyingType/underlyingSubType)
    asset_class, trading = classify_binance_instrument(
        MarketKind.FUTURES,
        _binance_symbol_item("ETHUSDT", "ETH", underlying_type=None, underlying_subtypes=None),
    )
    assert asset_class is AssetClass.CRYPTO
    assert trading is True

    # Spot market always remains CRYPTO
    asset_class, trading = classify_binance_instrument(
        MarketKind.SPOT,
        _binance_symbol_item(
            "BTCUSDT", "BTC", contract_type=None, underlying_type=None, underlying_subtypes=None
        ),
    )
    assert asset_class is AssetClass.CRYPTO
    assert trading is True


def test_binance_usdm_parse_instrument_applies_coin_classification() -> None:
    adapter = BinanceUsdmAdapter(client=None)  # type: ignore[arg-type]
    allo = adapter._parse_instrument(
        _binance_symbol_item("ALLOUSDT", "ALLO", underlying_type="COIN", underlying_subtypes=["Crypto"])
    )
    all_idx = adapter._parse_instrument(
        _binance_symbol_item("ALLUSDT", "ALL", underlying_type="INDEX", underlying_subtypes=["Index"])
    )
    soxl = adapter._parse_instrument(
        _binance_symbol_item(
            "SOXLUSDT",
            "SOXL",
            contract_type="TRADIFI_PERPETUAL",
            underlying_type="EQUITY",
            underlying_subtypes=["TradFi"],
        )
    )
    assert allo.asset_class is AssetClass.CRYPTO and allo.trading is True
    assert all_idx.asset_class is AssetClass.INDEX and all_idx.trading is False
    assert soxl.asset_class is AssetClass.EQUITY and soxl.trading is False


@pytest.mark.asyncio
async def test_macro_active_crypto_perps_excludes_index_and_tradfi() -> None:
    svc = MacroIntelligenceService()
    payload = {
        "symbols": [
            _binance_symbol_item("BTCUSDT", "BTC", underlying_type="COIN", underlying_subtypes=["Crypto"]),
            _binance_symbol_item("ALLOUSDT", "ALLO", underlying_type="COIN", underlying_subtypes=["Crypto"]),
            _binance_symbol_item("BTCDOMUSDT", "BTCDOM", underlying_type="INDEX", underlying_subtypes=["Index"]),
            _binance_symbol_item("ALLUSDT", "ALL", underlying_type="INDEX", underlying_subtypes=["Index"]),
            _binance_symbol_item(
                "SOXLUSDT",
                "SOXL",
                contract_type="TRADIFI_PERPETUAL",
                underlying_type="EQUITY",
                underlying_subtypes=["TradFi"],
            ),
            _binance_symbol_item("DEFIUSDT", "DEFI", underlying_type="COIN", underlying_subtypes=["DeFi"]),
        ]
    }

    async def _fake_fetch(_url: str, timeout: float = 4.0) -> Any:
        return payload

    svc._fetch_url_json = _fake_fetch  # type: ignore[method-assign]
    active = await svc._get_active_crypto_perps()
    assert active == {"BTCUSDT", "ALLOUSDT"}


def test_st2_observer_excludes_all_index_and_non_crypto_instruments() -> None:
    # 1. ALLUSDT (Binance ALL Index) is excluded even on older archives without an instruments call
    all_idx_report = RankedST2Observer().observe(_st2_record(ST2_AT, symbol="ALLUSDT"))
    assert all_idx_report["alerts"] == {}
    assert all_idx_report["eligible_count"] == 0

    # 2. ALLOUSDT (real crypto token) remains eligible and fires normally
    allo_report = RankedST2Observer().observe(_st2_record(ST2_AT, symbol="ALLOUSDT"))
    assert set(allo_report["alerts"]) == set(ARMS)

    # 3. Non-crypto instrument metadata in recorded instruments() call blocks both top10 and pool
    base_rec = _st2_record(ST2_AT, symbol="SOXLUSDT")
    soxl_inst = Instrument(
        id=InstrumentId(Venue.BINANCE_USDM, "SOXLUSDT"),
        base_asset="SOXL",
        quote_asset="USDT",
        asset_class=AssetClass.EQUITY,
        market_kind=MarketKind.FUTURES,
        trading=False,
        price_tick=D("0.01"),
        quantity_step=D("0.001"),
        min_quantity=D("0.001"),
        min_notional=D("5"),
    )
    inst_call = RecordedCall("instruments", 0, {}, [soxl_inst])
    # Give SOXLUSDT a +25% 24h move to ensure it also cannot pollute observed_top10
    quotes_call = base_rec.inputs[0]
    pumped_quotes = replace(
        quotes_call,
        result=[replace(quotes_call.result[0], price_change_pct_24h=D("25.0"))],
    )
    amended = replace(base_rec, inputs=(inst_call, pumped_quotes, *base_rec.inputs[1:]))
    report = RankedST2Observer().observe(amended)
    assert report["alerts"] == {}
    assert report["observed_top10"] == []
    assert report["eligibility_counts"] == {"non_crypto_pegged_asset": 1}


def test_compose_yaml_enables_p1_recovery_graduation_and_t10() -> None:
    compose_text = (Path(__file__).resolve().parent.parent / "compose.yaml").read_text(encoding="utf-8")
    assert "ATLAS_COIL_TRIGGER_15M_FUTURES_HOLD_ENABLED: ${ATLAS_COIL_TRIGGER_15M_FUTURES_HOLD_ENABLED:-true}" in compose_text
    assert "ATLAS_COIL_TRIGGER_15M_SHELF_STOP_ENABLED: ${ATLAS_COIL_TRIGGER_15M_SHELF_STOP_ENABLED:-true}" in compose_text
    assert "ATLAS_COIL_TRIGGER_15M_RECOVERY_GRADUATION_ENABLED: ${ATLAS_COIL_TRIGGER_15M_RECOVERY_GRADUATION_ENABLED:-true}" in compose_text
    assert "ATLAS_T10_DIRECT_ADMISSION_ENABLED: ${ATLAS_T10_DIRECT_ADMISSION_ENABLED:-true}" in compose_text


def _build_recovery_radar_fixture() -> tuple[
    datetime,
    Instrument,
    Instrument,
    list[Candle],
    list[Candle],
    list[Candle],
    dict[str, Any],
]:
    now = datetime(2026, 12, 17, 0, 0, tzinfo=UTC)
    c1h, c4h, btc_1h = _build_recovery_history(now)
    inst = _make_inst("RECVUSDT")
    btc_inst = _make_inst("BTCUSDT", "0.1")
    from algotrader.application.early_recovery import score_early_recovery

    opp, _ = score_early_recovery(
        inst,
        _make_quote("RECVUSDT", now),
        c1h,
        c4h,
        btc_1h,
        now=now,
        derivatives=_make_derivs(now),
        is_btc_cascade=False,
        macro_multiplier=D("1.0"),
        macro_narrative="Neutral",
        beta=D("1.0"),
        residual_24h=D("0.02"),
        is_discovery_tier=True,
        note=lambda *_a, **_kw: None,
    )
    assert opp is not None
    assert opp.recovery_evidence is not None
    cand = opp.as_dict()
    cand["first_seen_at"] = now.isoformat()
    cand["radar_status"] = "FRESH_COIL"
    return now, inst, btc_inst, c1h, c4h, btc_1h, cand


def _extend_bars(
    c1h: list[Candle],
    c4h: list[Candle],
    btc_1h: list[Candle],
    start: datetime,
    hours: int,
    *,
    price: Decimal,
    low: Decimal,
    high: Decimal,
) -> tuple[list[Candle], list[Candle], list[Candle]]:
    out_sym = list(c1h)
    out_4h = list(c4h)
    out_btc = list(btc_1h)
    for step in range(hours):
        opened = start + timedelta(hours=step)
        closed = opened + timedelta(hours=1)
        out_sym.append(
            Candle(
                opened_at=opened,
                closed_at=closed,
                open=price,
                high=high,
                low=low,
                close=price,
                volume=D("240000"),
                quote_volume=D("250000"),
                closed=True,
            )
        )
        out_btc.append(
            Candle(
                opened_at=opened,
                closed_at=closed,
                open=D("90000"),
                high=D("90100"),
                low=D("89900"),
                close=D("90000"),
                volume=D("100"),
                quote_volume=D("9000000"),
                closed=True,
            )
        )
    last_4h_close = out_4h[-1].closed_at
    end_at = start + timedelta(hours=hours)
    while last_4h_close + timedelta(hours=4) <= end_at:
        opened_4h = last_4h_close
        closed_4h = opened_4h + timedelta(hours=4)
        out_4h.append(
            Candle(
                opened_at=opened_4h,
                closed_at=closed_4h,
                open=price,
                high=high,
                low=low,
                close=price,
                volume=D("960000"),
                quote_volume=D("1000000"),
                closed=True,
            )
        )
        last_4h_close = closed_4h
    return out_sym, out_4h, out_btc


@pytest.mark.asyncio
async def test_g2_graduated_recovery_reclaim_retains_past_12h_and_enforces_shelf_stop() -> None:
    """P1 end-to-end retention & anti-fakeout verification for G2-graduated RECOVERY_RECLAIM_LONG."""
    t0, inst, btc_inst, c1h, c4h, btc_1h, base_cand = _build_recovery_radar_fixture()
    orig_stop = D(base_cand["suggested_stop"])
    t1_target = D(base_cand["suggested_targets"][0])
    # Tighten G2 breakout shelf stop strictly above original recovery stop
    grad_entry = (D(base_cand["breakout_trigger"]) * D("1.005")).quantize(D("0.0001"))
    grad_stop = (orig_stop + (grad_entry - orig_stop) * D("0.40")).quantize(D("0.0001"))
    assert orig_stop < grad_stop < grad_entry < t1_target

    # Simulate episode staging at t0, waiting 14h (> 12h untriggered wait), graduating at t0+14h,
    # then being re-verified on the next hourly scan at t0+15h.
    grad_at = t0 + timedelta(hours=14)
    check_at = t0 + timedelta(hours=15)
    ext_sym, ext_4h, ext_btc = _extend_bars(
        c1h,
        c4h,
        btc_1h,
        t0,
        15,
        price=grad_entry * D("1.006"),
        low=grad_stop * D("1.010"),
        high=grad_entry * D("1.012"),
    )

    grad_cand = {
        **base_cand,
        "first_seen_at": grad_at.isoformat(),
        "evaluated_at": grad_at.isoformat(),
        "suggested_entry": str(grad_entry),
        "suggested_stop": str(grad_stop),
        "coil_graduation_evidence": {
            "verified": True,
            "mode": "futures_hold",
            "require_hold": True,
            "frozen_trigger": base_cand["breakout_trigger"],
            "entry_price": str(grad_entry),
            "breakout_stop": str(grad_stop),
            "stop_anchor": "15m_breakout_shelf",
            "shelf_low": str(grad_stop),
            "target_1": base_cand["suggested_targets"][0],
            "target_2": base_cand["suggested_targets"][1],
            "net_rr_t2": "2.10",
            "gross_rr_t2": "2.30",
            "spot_aligned": False,
            "confirmed_at": grad_at.isoformat(),
            "staging_episode_id": "ep-recovery-g2",
        },
    }

    # 1. Valid G2-graduated RECOVERY_RECLAIM_LONG holding above shelf stop -> RETAINED 5/5!
    mkt_ok = _FakeMarket(
        [btc_inst, inst],
        [
            _make_quote("BTCUSDT", check_at, price=D("90000")),
            _make_quote("RECVUSDT", check_at, price=grad_entry * D("1.006")),
        ],
        {"BTCUSDT": (ext_btc, ext_4h), "RECVUSDT": (ext_sym, ext_4h)},
        {"RECVUSDT": _make_derivs(check_at)},
        check_at,
    )
    retained_ok = await reconcile_radar_cohort(
        [grad_cand], set(), mkt_ok, now=check_at, early_recovery_enabled=True
    )
    assert len(retained_ok) == 1
    assert retained_ok[0]["gates_passed"] == 5
    assert retained_ok[0]["failed_gates"] == []

    # 2. Anti-fakeout: price breaches the tighter G2 shelf stop (still above original stop!) -> EVICTED!
    breached_price = (orig_stop + grad_stop) / D("2")
    assert orig_stop < breached_price < grad_stop
    breached_sym = list(ext_sym)
    breached_sym[-1] = replace(breached_sym[-1], low=breached_price, close=breached_price)
    mkt_breach = _FakeMarket(
        [btc_inst, inst],
        [
            _make_quote("BTCUSDT", check_at, price=D("90000")),
            _make_quote("RECVUSDT", check_at, price=breached_price),
        ],
        {"BTCUSDT": (ext_btc, ext_4h), "RECVUSDT": (breached_sym, ext_4h)},
        {"RECVUSDT": _make_derivs(check_at)},
        check_at,
    )
    retained_breach = await reconcile_radar_cohort(
        [grad_cand], set(), mkt_breach, now=check_at, early_recovery_enabled=True
    )
    assert retained_breach == []

    # 3. Anti-forgery: G2 evidence attempting to loosen stop below original recovery stop -> FAIL CLOSED!
    forged_stop = (orig_stop * D("0.97")).quantize(D("0.0001"))
    forged_cand = {
        **grad_cand,
        "coil_graduation_evidence": {
            **grad_cand["coil_graduation_evidence"],
            "breakout_stop": str(forged_stop),
        },
    }
    retained_forged = await reconcile_radar_cohort(
        [forged_cand], set(), mkt_ok, now=check_at, early_recovery_enabled=True
    )
    assert not retained_forged or (
        retained_forged[0]["gates_passed"] == 0
        and len(retained_forged[0]["failed_gates"]) == 5
    )

    # 4. Anti-weakening: regular untriggered RECOVERY_RECLAIM_LONG (no G2) STILL expires at 12h!
    # Keep price strictly between orig_stop and breakout_trigger (never crossing trigger) for 15h.
    orig_trig = D(base_cand["breakout_trigger"])
    mid_wait = (orig_stop + (orig_trig - orig_stop) * D("0.75")).quantize(D("0.0001"))
    assert orig_stop < mid_wait < orig_trig
    untrig_sym, untrig_4h, untrig_btc = _extend_bars(
        c1h,
        c4h,
        btc_1h,
        t0,
        15,
        price=mid_wait,
        low=mid_wait,
        high=mid_wait,
    )
    mkt_untrig = _FakeMarket(
        [btc_inst, inst],
        [
            _make_quote("BTCUSDT", check_at, price=D("90000")),
            _make_quote("RECVUSDT", check_at, price=mid_wait),
        ],
        {"BTCUSDT": (untrig_btc, untrig_4h), "RECVUSDT": (untrig_sym, untrig_4h)},
        {"RECVUSDT": _make_derivs(check_at)},
        check_at,
    )
    untriggered_events: list[dict[str, Any]] = []
    retained_expired = await reconcile_radar_cohort(
        [base_cand],
        set(),
        mkt_untrig,
        now=check_at,
        events=untriggered_events,
        early_recovery_enabled=True,
    )
    assert retained_expired == []
    assert any(e.get("state") == "EXPIRED" for e in untriggered_events)
