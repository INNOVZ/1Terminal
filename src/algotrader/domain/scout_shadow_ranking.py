"""Compare Scout priority within existing staged-coil slots."""

from collections.abc import Mapping, Sequence
from datetime import timedelta
from decimal import Decimal

from algotrader.domain.models import Candle


def relative_strength_persistence(
    candles: Sequence[Candle], benchmark: Sequence[Candle],
) -> int | None:
    """Count four hourly observations with six-hour relative strength of at least 1pp."""
    own, btc = candles[-36:], benchmark[-36:]
    if (
        len(own) != 36 or len(btc) != 36
        or any(a.closed_at != b.closed_at for a, b in zip(own, btc, strict=True))
        or any(b.opened_at - a.opened_at != timedelta(minutes=15) for a, b in zip(own, own[1:], strict=False))
        or any(
            not bar.closed or not bar.open.is_finite() or bar.open <= 0
            or not bar.close.is_finite() or bar.close <= 0
            for bar in (*own, *btc)
        )
    ):
        return None
    return sum(
        (own[-1-offset].close / own[-24-offset].open
         - btc[-1-offset].close / btc[-24-offset].open) * 100 >= 1
        for offset in (0, 4, 8, 12)
    )


def rank_staged_coils(
    baseline_order: Sequence[str],
    keys: Mapping[str, tuple[int, Decimal, Decimal, Decimal]],
    confirmed: set[str],
    limit: int,
) -> list[str]:
    """Rerank comparable slots, preserving movers and candidates lacking evidence."""
    selected = list(baseline_order[:limit])
    for has_hold in (True, False):
        comparable = [
            symbol for symbol in baseline_order
            if symbol in keys and (symbol in confirmed) == has_hold
        ]
        ordered = iter(sorted(comparable, key=lambda symbol: (*keys[symbol], symbol)))
        for i, symbol in enumerate(selected):
            if symbol in keys and (symbol in confirmed) == has_hold:
                selected[i] = next(ordered)
    return selected
