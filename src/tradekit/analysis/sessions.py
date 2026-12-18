"""US equity trading sessions by New York wall clock, overnight trading included.

Since the 2026-12-07 session, Nasdaq and NYSE Arca trade overnight from 21:00 ET (Sunday to
Thursday evenings) to 04:00 ET, and Massive's minute bars include those trades. A trading day now
runs 23 hours:

====================  ===============  =============================================
session               New York time    trading date
====================  ===============  =============================================
``overnight``         21:00-04:00      the next calendar day before midnight, same day after
``premarket``         04:00-09:30      same day
``regular``           09:30-16:00      same day (to 13:00 on an early close)
``after_hours``       16:00-20:00      same day (from 13:00 on an early close)
``pause``             20:00-21:00      nothing trades
``closed``            Friday 20:00 to Sunday 21:00
====================  ===============  =============================================

Everything is wall-clock New York time, so daylight saving needs no special case: the clocks change
at 02:00 on a Sunday, when the market is shut. Bars before 2026-12-07 carry no overnight trades and
get the same tags as before. Pure functions over a DataFrame indexed by tz-aware New York time.
"""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

NY = ZoneInfo("America/New_York")
#: Overnight trading opens this long before its trading date's own midnight (21:00 ET). The same
#: offset as ``tradekit.data.massive_rest.OVERNIGHT_LEAD``, which dates Massive's daily bars.
OVERNIGHT_LEAD = pd.Timedelta(hours=3)

OVERNIGHT = "overnight"
PREMARKET = "premarket"
REGULAR = "regular"
AFTER_HOURS = "after_hours"
PAUSE = "pause"
CLOSED = "closed"
SESSIONS = (OVERNIGHT, PREMARKET, REGULAR, AFTER_HOURS, PAUSE, CLOSED)
#: Sessions that existed before overnight trading: the 04:00-20:00 extended day.
EXTENDED_DAY = (PREMARKET, REGULAR, AFTER_HOURS)

OVERNIGHT_OPEN = dt.time(21, 0)
PREMARKET_OPEN = dt.time(4, 0)
REGULAR_OPEN = dt.time(9, 30)
REGULAR_CLOSE = dt.time(16, 0)
EARLY_CLOSE = dt.time(13, 0)
AFTER_HOURS_CLOSE = dt.time(20, 0)
#: First evening of overnight trading (a Sunday) and the first trading date it belongs to.
OVERNIGHT_LAUNCH_EVENING = dt.date(2026, 12, 6)
OVERNIGHT_FIRST_SESSION = dt.date(2026, 12, 7)


def early_closes(year: int) -> set[dt.date]:
    """NYSE 13:00 ET early closes: July 3, the day after Thanksgiving, and Christmas Eve.

    July 3 and December 24 close early only Monday to Thursday; on a Friday they are the
    observed holiday and the market is shut. A minute-bar heuristic can't find these: extended
    hours still run to 17:00 ET on a half-day.
    """
    days = set()
    for month, day in ((7, 3), (12, 24)):
        d = dt.date(year, month, day)
        if d.weekday() <= 3:
            days.add(d)
    nov1 = dt.date(year, 11, 1)
    thanksgiving = nov1 + dt.timedelta(days=(3 - nov1.weekday()) % 7 + 21)
    days.add(thanksgiving + dt.timedelta(days=1))
    return days


def _minutes(t: dt.time) -> int:
    return t.hour * 60 + t.minute


def _wall_clock(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """``index`` as naive New York wall-clock time."""
    if index.tz is None:
        return index
    return index.tz_convert(NY).tz_localize(None)


def trading_dates(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """Midnight of the trading date each timestamp belongs to (wall clock, naive).

    21:00-23:59 is the next day's overnight trading, so Sunday 21:00 belongs to Monday.
    """
    return (_wall_clock(index) + OVERNIGHT_LEAD).normalize()


def session_of(ts: dt.datetime) -> str:
    """The session one New York timestamp falls in."""
    return str(tag_sessions(pd.DataFrame(index=pd.DatetimeIndex([pd.Timestamp(ts)])))["session"].iloc[0])


def tag_sessions(bars: pd.DataFrame) -> pd.DataFrame:
    """A copy of ``bars`` with ``session`` and ``trading_date`` columns added.

    ``bars`` is indexed by New York time (tz-aware, or naive wall clock). Early closes (13:00 ET)
    end the regular session three hours sooner; the rest of the day is after-hours.
    """
    out = bars.copy()
    if len(out.index) == 0:
        out["session"] = pd.Series(dtype=object)
        out["trading_date"] = pd.Series(dtype=object)
        return out
    local = _wall_clock(out.index)
    minute = np.asarray(local.hour * 60 + local.minute)
    weekday = np.asarray(local.weekday)
    tdate = trading_dates(out.index)
    tdays = [d.date() for d in tdate]
    closes = set().union(*(early_closes(y) for y in {d.year for d in tdays}))
    close_at = np.array([_minutes(EARLY_CLOSE if d in closes else REGULAR_CLOSE) for d in tdays])

    evening = minute >= _minutes(OVERNIGHT_OPEN)
    early = minute < _minutes(PREMARKET_OPEN)
    overnight = (evening & (weekday <= 3)) | (evening & (weekday == 6)) | (early & (weekday <= 4))
    premarket = (minute >= _minutes(PREMARKET_OPEN)) & (minute < _minutes(REGULAR_OPEN))
    regular = (minute >= _minutes(REGULAR_OPEN)) & (minute < close_at)
    after = (minute >= close_at) & (minute < _minutes(AFTER_HOURS_CLOSE))
    pause = (minute >= _minutes(AFTER_HOURS_CLOSE)) & (minute < _minutes(OVERNIGHT_OPEN))
    weekday_day = weekday <= 4
    session = np.select(
        [
            overnight,
            premarket & weekday_day,
            regular & weekday_day,
            after & weekday_day,
            pause & (weekday <= 3),
        ],
        [OVERNIGHT, PREMARKET, REGULAR, AFTER_HOURS, PAUSE],
        default=CLOSED,
    )
    out["session"] = session
    out["trading_date"] = tdays
    return out


def elapsed_since_overnight_open(index: pd.DatetimeIndex) -> pd.TimedeltaIndex:
    """Wall-clock time since the trading date's 21:00 overnight open the evening before.

    04:00 is 7 hours in, 09:30 is 12.5 hours in. Comparing elapsed time lets a cutoff fall on either
    side of midnight.
    """
    return pd.TimedeltaIndex(_wall_clock(index) + OVERNIGHT_LEAD - trading_dates(index))
