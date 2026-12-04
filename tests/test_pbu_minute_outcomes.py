from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from algotrader.application.post_blowoff_unwind_watch import (
    MAX_MINUTE_WINDOWS_PER_CYCLE,
    PostBlowoffUnwindWatchService,
)
from algotrader.config import Settings
from algotrader.domain.models import Candle
from algotrader.domain.pbu_outcome_minutes import HOUR, MINUTE, PbuOutcomeMinutes
from algotrader.domain.post_blowoff_unwind_watch import (
    PbuWatchEpisode,
    PbuWatchState,
    advance_pbu_episode,
)
from algotrader.infrastructure.post_blowoff_unwind_watch import PostBlowoffUnwindWatchStore
from tests.test_post_blowoff_unwind_watch import _inst, _quote

D = Decimal
T0 = datetime(2026, 12, 4, 12, tzinfo=UTC)
ENTRY = T0 + timedelta(minutes=2, seconds=5)
EXPIRY = ENTRY + timedelta(hours=24)


def _episode() -> PbuWatchEpisode:
    return PbuWatchEpisode(
        "minute-fixture", "TESTUSDT", "TEST", PbuWatchState.WATCHING, ENTRY, EXPIRY, ENTRY,
        D("100"), D("110"), D("80"), D("2"), D("0.1"), D("40"), D("-20"), D("0.3"),
        D("40000000"), D("100"),
    )


def _bar(opened: datetime, width: timedelta, **kwargs) -> Candle:
    return Candle(
        opened, opened + width - timedelta(milliseconds=1), D("100"),
        kwargs.get("high", D("102")), kwargs.get("low", D("95")),
        kwargs.get("close", D("100")), D("10"),
    )


def _entry_bars() -> list[Candle]:
    return [_bar(T0 + i * MINUTE, MINUTE) for i in range(2, 60)]


def _hours() -> list[Candle]:
    return [_bar(T0 + HOUR * i, HOUR) for i in range(24)]


def _expiry_bars() -> list[Candle]:
    return [
        _bar(T0 + 24 * HOUR, MINUTE),
        _bar(T0 + 24 * HOUR + MINUTE, MINUTE, close=D("96")),
        _bar(T0 + 24 * HOUR + 2 * MINUTE, MINUTE, close=D("99")),
    ]


def test_entry_minute_recovers_first_stop_despite_later_hour_or_target():
    ep = replace(
        _episode(), coverage_complete=False, coverage_gap_reason="entry_hour_barrier_ambiguous",
        worst_mae_pct=D("-50"),
    )
    minutes = _entry_bars()
    minutes[19] = replace(minutes[19], high=D("112"))
    minutes[20] = replace(minutes[20], low=D("79"))
    result = advance_pbu_episode(
        ep, now=T0 + 3 * HOUR, quote=None, closed_1h_bars=[],
        outcome_minutes=PbuOutcomeMinutes(entry=minutes),
    )
    assert result.state is PbuWatchState.STOP_BREACHED
    assert result.resolved_at == minutes[19].closed_at
    assert result.resolved_price_as_of == result.resolved_at
    assert result.resolution_reason == "short_stop_breached_minute"
    assert result.worst_mae_pct == D("-12.00")
    assert result.coverage_complete


@pytest.mark.parametrize("input_error", ["straddles_entry", "missing_minute", "duplicate_minute", "future_close"])
def test_entry_minutes_fail_closed_on_uncertain_order_or_coverage(input_error):
    ep = _episode()
    bars = _entry_bars()
    if input_error == "straddles_entry":
        bars[0] = replace(bars[0], high=ep.stop_price)
    elif input_error == "missing_minute":
        del bars[3]
    elif input_error == "duplicate_minute":
        bars[5] = bars[4]
    else:
        bars[2] = replace(bars[2], closed=False)
    bars[-1] = replace(bars[-1], low=ep.target_price)
    result = advance_pbu_episode(
        ep, now=T0 + HOUR, quote=None, closed_1h_bars=[],
        outcome_minutes=PbuOutcomeMinutes(entry=bars),
    )
    assert result.state is PbuWatchState.WATCHING
    assert not result.coverage_complete
    assert result.realized_r is None


def test_expiry_uses_last_pre_expiry_close_and_fences_later_bars(tmp_path):
    ep = _episode()
    expiry = _expiry_bars()
    result = advance_pbu_episode(
        ep, now=EXPIRY + MINUTE, quote=None, closed_1h_bars=_hours(),
        outcome_minutes=PbuOutcomeMinutes(expiry=expiry),
    )
    assert result.state is PbuWatchState.EXPIRED_24H
    assert result.resolved_at == EXPIRY
    assert result.resolved_price_as_of == expiry[1].closed_at
    assert result.resolved_price == D("96")
    assert result.resolution_reason == "horizon_24h_sampled_minute_close"
    store = PostBlowoffUnwindWatchStore(tmp_path / "pbu.sqlite3")
    store.save_cycle({"cycle_id": "minute", "evaluated_at": EXPIRY.isoformat(), "status": "ok"}, [result])
    assert PostBlowoffUnwindWatchStore(store.path).get_episode(ep.episode_id) == result


def test_expiry_straddling_barrier_is_unknown_but_prior_full_minute_stop_remains_certified():
    expiry = _expiry_bars()
    expiry[-1] = replace(expiry[-1], high=D("112"))
    ep = _episode()
    def run():
        return advance_pbu_episode(
            ep, now=EXPIRY + MINUTE, quote=None, closed_1h_bars=_hours(),
            outcome_minutes=PbuOutcomeMinutes(expiry=expiry),
        )

    denied = run()
    assert denied.state is PbuWatchState.INVALIDATED
    assert denied.resolution_reason == "expiry_minute_barrier_ambiguous"
    assert denied.realized_r is None
    expiry[1] = replace(expiry[1], high=D("112"), low=D("79"))
    hit = run()
    assert hit.state is PbuWatchState.STOP_BREACHED
    assert hit.resolved_at == expiry[1].closed_at
    assert hit.resolution_reason == "stop_and_target_same_minute_conservative_stop"


@pytest.mark.asyncio
async def test_minute_collection_caps_calls_and_does_not_fetch_before_boundary_close(tmp_path):
    seen = []
    class Market:
        async def minute_candles_between(self, instrument, start, end):
            seen.append((instrument.id.symbol, start, end))
            return ()

    service = PostBlowoffUnwindWatchService(
        PostBlowoffUnwindWatchStore(tmp_path / "pbu.sqlite3"), Settings.model_construct(),
    )
    active = [replace(_episode(), symbol=f"TEST{i}USDT", episode_id=str(i)) for i in range(20)]
    instruments = {ep.symbol: _inst(ep.symbol) for ep in active}
    await service._load_outcome_minutes(Market(), T0 + MINUTE * 59, active, instruments, {})
    assert not seen
    _, stats = await service._load_outcome_minutes(Market(), T0 + HOUR, active, instruments, {})
    assert len(seen) == stats["minute_windows_requested"] == MAX_MINUTE_WINDOWS_PER_CYCLE
    assert stats["minute_windows_deferred"] == 20 - MAX_MINUTE_WINDOWS_PER_CYCLE
    assert all(end - start <= HOUR for _, start, end in seen)


def test_minute_mode_does_not_resolve_from_quote_before_a_partial_hour_is_covered():
    ep = _episode()
    at = T0 + HOUR + MINUTE * 15
    quote = _quote(ep.symbol, "112", now=at)
    result = advance_pbu_episode(
        ep, now=at, quote=quote, closed_1h_bars=_hours()[:1],
        outcome_minutes=PbuOutcomeMinutes(),
    )
    assert result.state is PbuWatchState.WATCHING
    assert result.current_return_pct == D("-12.00")


@pytest.mark.asyncio
async def test_shadow_cycle_retries_missing_expiry_and_persists_verified_sample(tmp_path):
    from tests.test_post_blowoff_unwind_watch import _FakePbuMarket

    ep = _episode()
    now = EXPIRY + MINUTE
    class Market(_FakePbuMarket):
        ready = False

        async def minute_candles_between(self, instrument, start, end):
            assert start == T0 + 24 * HOUR
            assert end == start + 3 * MINUTE
            return _expiry_bars() if self.ready else ()

    market = Market([_inst(ep.symbol)], [_quote(ep.symbol, "100", now=now)], {ep.symbol: _hours()})
    db_path = tmp_path / "pbu-service.sqlite3"
    store = PostBlowoffUnwindWatchStore(db_path)
    store.save_cycle({"cycle_id": "entry", "evaluated_at": ENTRY.isoformat(), "status": "ok"}, [ep])
    settings = Settings.model_construct(pbu_minute_outcomes_enabled=True)
    service = PostBlowoffUnwindWatchService(store, settings)
    cycle = await service.run_cycle(market, evaluated_at=now)
    assert cycle["minute_windows_failed"] == 1
    assert cycle["minute_expiries_pending"] == 1
    pending = PostBlowoffUnwindWatchStore(db_path).get_episode(ep.episode_id)
    assert pending is not None and pending.minute_expiry_pending and pending.realized_r is None

    market.ready = True
    service = PostBlowoffUnwindWatchService(PostBlowoffUnwindWatchStore(db_path), settings)
    cycle = await service.run_cycle(market, evaluated_at=now + HOUR)
    assert cycle["minute_windows_requested"] == 1
    assert cycle["minute_expiries_pending"] == 0
    done = service.store.get_episode(ep.episode_id)
    assert done is not None and done.state is PbuWatchState.EXPIRED_24H
    assert done.resolved_price_as_of == _expiry_bars()[1].closed_at
    assert not done.minute_expiry_pending
