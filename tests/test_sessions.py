"""Session tags for the 23-hour trading day (overnight trading since the 2026-12-07 session)."""

import datetime as dt
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from tradekit.analysis.sessions import (
    elapsed_since_overnight_open,
    session_of,
    tag_sessions,
    trading_dates,
)

NY = ZoneInfo("America/New_York")


def at(y, m, d, hh, mm=0):
    return dt.datetime(y, m, d, hh, mm, tzinfo=NY)


@pytest.mark.parametrize(
    ("ts", "session", "trading_date"),
    [
        (at(2026, 12, 13, 21, 0), "overnight", dt.date(2026, 12, 14)),  # Sunday evening belongs to Monday
        (at(2026, 12, 14, 3, 59), "overnight", dt.date(2026, 12, 14)),
        (at(2026, 12, 14, 4, 0), "premarket", dt.date(2026, 12, 14)),
        (at(2026, 12, 14, 9, 29), "premarket", dt.date(2026, 12, 14)),
        (at(2026, 12, 14, 9, 30), "regular", dt.date(2026, 12, 14)),
        (at(2026, 12, 14, 15, 59), "regular", dt.date(2026, 12, 14)),
        (at(2026, 12, 14, 16, 0), "after_hours", dt.date(2026, 12, 14)),
        (at(2026, 12, 14, 19, 59), "after_hours", dt.date(2026, 12, 14)),
        (at(2026, 12, 14, 20, 0), "pause", dt.date(2026, 12, 14)),
        (at(2026, 12, 14, 20, 59), "pause", dt.date(2026, 12, 14)),
        (at(2026, 12, 14, 21, 0), "overnight", dt.date(2026, 12, 15)),
        (at(2026, 12, 17, 23, 59), "overnight", dt.date(2026, 12, 18)),  # Thursday night: Friday's
        (at(2026, 12, 18, 20, 30), "closed", dt.date(2026, 12, 18)),  # no pause on a Friday
        (at(2026, 12, 18, 21, 0), "closed", dt.date(2026, 12, 19)),  # no overnight into Saturday
        (at(2026, 12, 19, 10, 0), "closed", dt.date(2026, 12, 19)),
        (at(2026, 12, 20, 20, 59), "closed", dt.date(2026, 12, 20)),
    ],
)
def test_sessions_and_trading_dates(ts, session, trading_date):
    tagged = tag_sessions(pd.DataFrame({"volume": [1]}, index=pd.DatetimeIndex([ts])))
    assert (tagged["session"].iloc[0], tagged["trading_date"].iloc[0]) == (session, trading_date)
    assert session_of(ts) == session


def test_early_close_ends_the_regular_session_at_13():
    assert session_of(at(2026, 12, 24, 12, 59)) == "regular"
    assert session_of(at(2026, 12, 24, 13, 0)) == "after_hours"


def test_history_before_overnight_trading_keeps_its_tags():
    days = [at(2026, 12, 3, h) for h in (4, 9, 12, 16, 19)]
    tagged = tag_sessions(pd.DataFrame({"volume": [1] * 5}, index=pd.DatetimeIndex(days)))
    assert tagged["session"].tolist() == ["premarket", "premarket", "regular", "after_hours", "after_hours"]
    assert set(tagged["trading_date"]) == {dt.date(2026, 12, 3)}


@pytest.mark.parametrize(
    "utc",
    [
        # Spring forward on Sunday 2027-03-14 at 02:00: 21:00 that evening is EDT (01:00 UTC).
        ["2027-03-12 13:00", "2027-03-15 01:00", "2027-03-15 12:00"],
        # Fall back on Sunday 2026-11-01 at 02:00: 08:00 is 12:00 UTC on Friday, 13:00 UTC on Monday.
        ["2026-10-30 12:00", "2026-11-02 02:00", "2026-11-02 13:00"],
    ],
)
def test_daylight_saving_follows_the_wall_clock(utc):
    index = pd.DatetimeIndex(utc, tz="UTC").tz_convert(NY)
    tagged = tag_sessions(pd.DataFrame({"volume": [1, 1, 1]}, index=index))
    assert tagged["session"].tolist() == ["premarket", "overnight", "premarket"]
    friday, monday = tagged["trading_date"].iloc[0], tagged["trading_date"].iloc[2]
    assert tagged["trading_date"].iloc[1] == monday and (monday - friday).days == 3
    # 08:00 is 11 hours after the 21:00 open on both sides of the change.
    assert elapsed_since_overnight_open(index[[0, 2]]).tolist() == [pd.Timedelta(hours=11)] * 2


def test_trading_dates_and_elapsed_time():
    index = pd.DatetimeIndex([at(2026, 12, 16, 22, 30), at(2026, 12, 17, 4, 0), at(2026, 12, 17, 9, 30)])
    assert [d.date() for d in trading_dates(index)] == [dt.date(2026, 12, 17)] * 3
    hours = [td / pd.Timedelta(hours=1) for td in elapsed_since_overnight_open(index)]
    assert hours == [1.5, 7.0, 12.5]


def test_empty_frame_gets_empty_columns():
    tagged = tag_sessions(pd.DataFrame({"volume": []}, index=pd.DatetimeIndex([], tz=NY)))
    assert list(tagged.columns) == ["volume", "session", "trading_date"] and tagged.empty
