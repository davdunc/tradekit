"""Which price a premarket gap is measured from, now that the market trades 23 hours.

Until 2026-12-07 a gap had one natural reference: the previous regular close at 16:00 ET. With
overnight trading (21:00-04:00 ET) there are three prices a trader might mean:

- ``close``: the previous session's 16:00 ET regular close (13:00 on an early close). The
  default, unchanged: it is what the snapshot's ``prevDay.c`` and the daily bar report.
- ``after_hours``: the last after-hours trade before 20:00 ET in the previous session.
- ``handoff``: the last overnight trade before 04:00 ET today, where premarket takes over.
  Overnight trading began 2026-12-07; before that, and on a quiet night, there is none.

Pure functions over one-minute bars indexed by New York time, extended hours and overnight included.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

import pandas as pd

from tradekit.analysis.sessions import AFTER_HOURS, OVERNIGHT, REGULAR, tag_sessions

CLOSE = "close"
AFTER_HOURS_CLOSE = "after_hours"
HANDOFF = "handoff"
#: Gap references, the default first.
GAP_REFERENCES = (CLOSE, AFTER_HOURS_CLOSE, HANDOFF)
DEFAULT_GAP_REFERENCE = CLOSE


@dataclass(frozen=True)
class GapReferences:
    """Reference prices for one trading date's gap; ``None`` where nothing traded."""

    trading_date: dt.date
    close: float | None
    after_hours: float | None
    handoff: float | None
    overnight_volume: float

    def price(self, reference: str) -> float | None:
        if reference not in GAP_REFERENCES:
            raise ValueError(f"unknown gap reference {reference!r}; use one of {', '.join(GAP_REFERENCES)}")
        value: float | None = getattr(self, reference)
        return value


def _last_close(bars: pd.DataFrame) -> float | None:
    return float(bars["close"].iloc[-1]) if len(bars) else None


def gap_references(bars: pd.DataFrame, trading_date: dt.date) -> GapReferences:
    """Reference prices for ``trading_date`` from minute bars.

    ``close`` and ``after_hours`` come from the latest earlier trading date that has regular-session
    bars; ``handoff`` and ``overnight_volume`` from ``trading_date``'s own overnight bars. The
    ``close`` here is the last regular-session minute bar, which can differ by a few cents from the
    official closing auction price; callers that have ``prevDay.c`` should prefer it.
    """
    if bars.empty:
        return GapReferences(trading_date, None, None, None, 0.0)
    tagged = tag_sessions(bars).sort_index()
    session, tdate = tagged["session"], tagged["trading_date"]
    earlier_regular = tagged[(session == REGULAR) & (tdate < trading_date)]
    previous = earlier_regular["trading_date"].iloc[-1] if len(earlier_regular) else None
    overnight = tagged[(session == OVERNIGHT) & (tdate == trading_date)]
    return GapReferences(
        trading_date=trading_date,
        close=_last_close(tagged[(session == REGULAR) & (tdate == previous)]) if previous else None,
        after_hours=_last_close(tagged[(session == AFTER_HOURS) & (tdate == previous)]) if previous else None,
        handoff=_last_close(overnight),
        overnight_volume=float(overnight["volume"].sum()) if len(overnight) else 0.0,
    )


def gap_pct(price: float | None, reference: float | None) -> float | None:
    """Percent move from ``reference`` to ``price``, rounded to 2 places; None if either is missing."""
    if price is None or not reference:
        return None
    return round((price - reference) / reference * 100, 2)
