"""Time-of-day relative volume: is a name trading more than usual *by this time of day*?

In-play means volume first, then the gap, then the catalyst (operator rule, 2026-11-30). A gap on
normal volume invites painted prints and stop runs; it is not in play. Daily RVOL can't answer the
premarket question, because a session's volume is U-shaped: comparing 08:00 volume with a full
day's average makes every name look dead, and comparing it with yesterday's total is skewed by a
half-day (the 2026-11-30 plan compared against the post-Thanksgiving half-session).

So this compares like with like: today's cumulative volume from 04:00 ET up to the cutoff, against
the mean of the same window over the last ``lookback`` full sessions. Half-days are left out of
the baseline. Pure computation over a minute-bar DataFrame indexed by New York time; the caller
fetches the bars.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import asdict, dataclass

import pandas as pd

#: Extended hours open at 04:00 ET; volume is counted from there.
SESSION_START = dt.time(4, 0)
#: Overnight trading from 21:00 ET belongs to the next session (Massive bars include it since 2026-12-07).
OVERNIGHT_LEAD = pd.Timedelta(hours=3)
#: Fewer prior sessions than this and the baseline is noise.
MIN_SESSIONS = 5

DEFAULT_LOOKBACK = 20
#: The in-play gate (MorningGamePlan): premarket RVOL ≥ 2.0; mega-caps ≥ 1.5 with news about that company.
DEFAULT_MIN_RVOL = 2.0


class RvolError(ValueError):
    """Not enough history, or no baseline volume, to compute a time-of-day RVOL."""


@dataclass(frozen=True)
class RvolResult:
    ticker: str
    as_of: dt.datetime
    volume: float
    baseline: float
    rvol: float
    sessions: int
    half_days_skipped: tuple[dt.date, ...]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["as_of"] = self.as_of.isoformat()
        d["half_days_skipped"] = [str(x) for x in self.half_days_skipped]
        return d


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


def half_days(sessions: list[dt.date]) -> set[dt.date]:
    """The early-close sessions among ``sessions``."""
    closes = set().union(*(early_closes(y) for y in {d.year for d in sessions})) if sessions else set()
    return {d for d in sessions if d in closes}


def cumulative_by_session(bars: pd.DataFrame, cutoff: dt.time) -> pd.Series:
    """Volume per session from 04:00 ET up to ``cutoff`` (bars that *start* before it)."""
    if bars.empty:
        return pd.Series(dtype=float)
    times = bars.index.time
    window = bars[(times >= SESSION_START) & (times < cutoff)]
    vol = window["volume"].groupby(window.index.date).sum()
    # A session with bars but none inside the window traded zero shares there; keep it as 0.
    # Sunday 21:00 bars are Monday's: counted as a Sunday, they would add a zero-volume session.
    sessions = sorted(set((bars.index + OVERNIGHT_LEAD).date))
    return vol.reindex(sessions, fill_value=0.0).astype(float)


def time_of_day_rvol(
    bars: pd.DataFrame, as_of: dt.datetime, *, ticker: str = "", lookback: int = DEFAULT_LOOKBACK
) -> RvolResult:
    """Today's volume to ``as_of`` over the mean of the same window across prior full sessions.

    ``bars`` are minute bars indexed by tz-aware New York time, extended hours included, covering
    today and enough history for ``lookback`` sessions. ``as_of`` must be New York time.
    """
    cutoff = as_of.time()
    if cutoff <= SESSION_START:
        raise RvolError(f"{ticker}: {cutoff:%H:%M} ET is before the 04:00 ET session start")
    today = as_of.date()
    cum = cumulative_by_session(bars, cutoff)
    history = [d for d in cum.index if d < today]
    skipped = half_days(history)
    prior = [d for d in history if d not in skipped][-lookback:]
    if len(prior) < MIN_SESSIONS:
        raise RvolError(f"{ticker}: only {len(prior)} prior full sessions (need {MIN_SESSIONS})")
    baseline = float(cum.loc[prior].mean())
    if baseline <= 0:
        raise RvolError(f"{ticker}: no volume before {cutoff:%H:%M} ET in the last {len(prior)} sessions")
    volume = float(cum.get(today, 0.0))
    return RvolResult(
        ticker=ticker,
        as_of=as_of,
        volume=volume,
        baseline=baseline,
        rvol=volume / baseline,
        sessions=len(prior),
        half_days_skipped=tuple(sorted(d for d in skipped if d >= prior[0])),
    )
