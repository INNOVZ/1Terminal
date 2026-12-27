"""Shared quote diagnostics for Watchlist attention and first-cross research."""
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from algotrader.domain.auto_watchlist import AutoWatchEpisode
from algotrader.domain.coil_graduation import (
    GRADUATION_FRICTION_RATIO,
    MAX_G2_SPREAD_BPS,
    MAX_HOLD_EXTENSION_RATIO,
    MIN_G2_QUOTE_VOLUME,
    MIN_GRADUATION_NET_RR_T1,
    MIN_GRADUATION_NET_RR_T2,
    confirmed_coil_cross,
    has_graduatable_trigger_room,
    resolve_breakout_shelf_stop,
)
from algotrader.domain.models import Candle, Quote

WATCHLIST_DISPLAY_QUOTE_MAX_AGE_SECONDS = 960
ATTENTION_RANK: dict[str, int] = {
    "NEAR_VIABLE_TRIGGER": 0,
    "AWAITING_PULLBACK": 1,
    "BUILDING_BASE": 2,
    "AWAITING_FRESH_BOOK": 3,
    "INSUFFICIENT_PAYOFF_ROOM": 4,
    "BELOW_BOOK_REQUIREMENTS": 5,
}


def watchlist_quote_attention(
    episode: AutoWatchEpisode,
    quote: Quote | None,
    now: datetime,
    *,
    max_quote_age_seconds: int = 60,
) -> str:
    if quote is None or not quote.is_valid_book or not quote.is_fresh_at(
        now, max_age_seconds=max_quote_age_seconds, max_future_seconds=0
    ):
        return "AWAITING_FRESH_BOOK"
    if quote.quote_volume_24h < MIN_G2_QUOTE_VOLUME or quote.spread_bps > MAX_G2_SPREAD_BPS:
        return "BELOW_BOOK_REQUIREMENTS"
    trigger = episode.trigger_price
    if trigger is None or not trigger.is_finite() or trigger <= 0:
        return "BUILDING_BASE"
    if quote.ask < trigger / MAX_HOLD_EXTENSION_RATIO:
        return "BUILDING_BASE"
    if quote.ask > trigger * MAX_HOLD_EXTENSION_RATIO:
        return "AWAITING_PULLBACK"
    if not has_graduatable_trigger_room(max(trigger, quote.ask), episode.target_1, episode.target_2):
        return "INSUFFICIENT_PAYOFF_ROOM"
    return "NEAR_VIABLE_TRIGGER"


def first_cross_probe_room(
    episode: AutoWatchEpisode, quote: Quote | None, bars: Sequence[Candle], now: datetime,
) -> Decimal | None:
    """Cheap pre-enrichment test. The graduated plan still requires fresh Stage 2."""
    if quote is None or watchlist_quote_attention(episode, quote, now) != "NEAR_VIABLE_TRIGGER":
        return None
    trigger, stop, t1, t2 = episode.trigger_price, episode.stop_price, episode.target_1, episode.target_2
    if trigger is None or t2 is None or not all(
        p.is_finite() for p in (trigger, stop, t1, t2)
    ) or not (0 < stop < trigger <= quote.ask < t1 < t2) or episode.expires_at <= now:
        return None
    closed = sorted((b for b in bars if b.closed and b.closed_at <= now), key=lambda b: b.opened_at)
    if not confirmed_coil_cross(closed, trigger, now=now) or closed[-1].opened_at < episode.published_at:
        return None
    post = [b for b in closed if b.closed_at > episode.published_at]
    period = timedelta(minutes=15)
    if (
        not post or post[0].opened_at > episode.published_at + period
        or any(b.opened_at - a.opened_at != period for a, b in zip(post, post[1:], strict=False))
        or any(b.low <= stop or b.high >= t1 for b in post)
    ):
        return None
    shelf = resolve_breakout_shelf_stop(
        closed, entry=quote.ask, tick_size=episode.tick_size, fallback_stop=stop, require_hold=False,
    )
    if shelf is None:
        return None
    fee = quote.ask * GRADUATION_FRICTION_RATIO
    risk = quote.ask - shelf[0] + fee
    room = (t1 - quote.ask - fee) / risk
    if room < MIN_GRADUATION_NET_RR_T1 or (t2 - quote.ask - fee) / risk < MIN_GRADUATION_NET_RR_T2:
        return None
    return room
