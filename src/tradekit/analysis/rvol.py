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

Overnight trading (21:00-04:00 ET, since the 2026-12-07 session) is grouped with the trading date
it belongs to and, by default, left out: the window still starts at 04:00 ET, so a baseline that
reaches back before 2026-12-07 compares like with like. ``include_overnight=True`` counts from the
21:00 ET overnight open the evening before instead, and builds its baseline only from sessions
that had overnight trading.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import asdict, dataclass

import pandas as pd

from tradekit.analysis.sessions import (
    EXTENDED_DAY,
    OVERNIGHT,
    OVERNIGHT_FIRST_SESSION,
    early_closes,
    elapsed_since_overnight_open,
    tag_sessions,
    trading_dates,
)

__all__ = [
    "DEFAULT_LOOKBACK",
    "DEFAULT_MIN_RVOL",
    "MIN_SESSIONS",
    "SESSION_START",
    "RvolError",
    "RvolResult",
    "cumulative_by_session",
    "early_closes",
    "half_days",
    "time_of_day_rvol",
]

#: Extended hours open at 04:00 ET; by default volume is counted from there.
SESSION_START = dt.time(4, 0)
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
    #: True when the window starts at the 21:00 ET overnight open, not 04:00 ET.
    overnight: bool = False

    def to_dict(self) -> dict:
        d = asdict(self)
        d["as_of"] = self.as_of.isoformat()
        d["half_days_skipped"] = [str(x) for x in self.half_days_skipped]
        return d


def half_days(sessions: list[dt.date]) -> set[dt.date]:
    """The early-close sessions among ``sessions``."""
    closes = set().union(*(early_closes(y) for y in {d.year for d in sessions})) if sessions else set()
    return {d for d in sessions if d in closes}


def cumulative_by_session(
    bars: pd.DataFrame, cutoff: dt.time | pd.Timedelta, *, include_overnight: bool = False
) -> pd.Series:
    """Volume per trading date up to ``cutoff`` (bars that *start* before it).

    By default the window is 04:00 ET to ``cutoff`` (a time of day), overnight bars left out. With
    ``include_overnight`` it opens at 21:00 ET the evening before, and ``cutoff`` is the time elapsed
    since then (see :func:`~tradekit.analysis.sessions.elapsed_since_overnight_open`).

    A trading date counts as a session when it has bars between 04:00 and 20:00 ET. A session with
    bars but none in the window traded zero shares there and is kept as 0. Sunday-evening overnight
    bars belong to Monday, so they never make a Sunday session.
    """
    if bars.empty:
        return pd.Series(dtype=float)
    tagged = tag_sessions(bars)
    in_day = tagged["session"].isin(EXTENDED_DAY)
    sessions = sorted(set(tagged.loc[in_day, "trading_date"]))
    if include_overnight:
        elapsed = elapsed_since_overnight_open(tagged.index)
        keep = (in_day | (tagged["session"] == OVERNIGHT)) & (elapsed < cutoff)
    else:
        times = pd.Series(tagged.index.time, index=tagged.index)
        keep = in_day & (times >= SESSION_START) & (times < cutoff)
    window = tagged[keep]
    vol = window["volume"].groupby(window["trading_date"]).sum()
    return vol.reindex(sessions, fill_value=0.0).astype(float)


def time_of_day_rvol(
    bars: pd.DataFrame,
    as_of: dt.datetime,
    *,
    ticker: str = "",
    lookback: int = DEFAULT_LOOKBACK,
    include_overnight: bool = False,
) -> RvolResult:
    """Today's volume to ``as_of`` over the mean of the same window across prior full sessions.

    ``bars`` are minute bars indexed by tz-aware New York time, extended hours included, covering
    today and enough history for ``lookback`` sessions. ``as_of`` must be New York time.

    With ``include_overnight`` the window opens at 21:00 ET the evening before, "today" is the
    trading date ``as_of`` belongs to (22:00 on a Wednesday counts toward Thursday), and only
    sessions since overnight trading began (2026-12-07) make the baseline.
    """
    if include_overnight:
        stamp = pd.DatetimeIndex([pd.Timestamp(as_of)])
        today = trading_dates(stamp)[0].date()
        cutoff: dt.time | pd.Timedelta = elapsed_since_overnight_open(stamp)[0]
        if cutoff <= pd.Timedelta(0):
            raise RvolError(f"{ticker}: {as_of:%H:%M} ET is the overnight open; nothing has traded yet")
        start_label = "21:00 ET the evening before"
    else:
        cutoff = as_of.time()
        if cutoff <= SESSION_START:
            raise RvolError(f"{ticker}: {cutoff:%H:%M} ET is before the 04:00 ET session start")
        today = as_of.date()
        start_label = "04:00 ET"
    cum = cumulative_by_session(bars, cutoff, include_overnight=include_overnight)
    history = [d for d in cum.index if d < today]
    if include_overnight:
        history = [d for d in history if d >= OVERNIGHT_FIRST_SESSION]
    skipped = half_days(history)
    prior = [d for d in history if d not in skipped][-lookback:]
    if len(prior) < MIN_SESSIONS:
        since = f" since overnight trading began {OVERNIGHT_FIRST_SESSION}" if include_overnight else ""
        raise RvolError(f"{ticker}: only {len(prior)} prior full sessions{since} (need {MIN_SESSIONS})")
    baseline = float(cum.loc[prior].mean())
    if baseline <= 0:
        raise RvolError(f"{ticker}: no volume from {start_label} to {as_of:%H:%M} ET in the last {len(prior)} sessions")
    volume = float(cum.get(today, 0.0))
    return RvolResult(
        ticker=ticker,
        as_of=as_of,
        volume=volume,
        baseline=baseline,
        rvol=volume / baseline,
        sessions=len(prior),
        half_days_skipped=tuple(sorted(d for d in skipped if d >= prior[0])),
        overnight=include_overnight,
    )
