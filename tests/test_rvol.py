"""Time-of-day RVOL (#in-play gate, 2026-11-30): like-for-like windows, half-days out of the baseline."""

import datetime as dt
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from tradekit.analysis.rvol import RvolError, early_closes, half_days, time_of_day_rvol
from tradekit.screener.rvol_gate import apply_rvol_gate

NY = ZoneInfo("America/New_York")


def _bars(day_volumes: dict[dt.date, float], times=("04:00", "08:00", "09:30", "15:59")) -> pd.DataFrame:
    """One bar per (day, time); each day's volume split evenly across its bars."""
    rows, idx = [], []
    for day, vol in day_volumes.items():
        for t in times:
            hh, mm = (int(x) for x in t.split(":"))
            idx.append(dt.datetime.combine(day, dt.time(hh, mm), tzinfo=NY))
            rows.append({"open": 1, "high": 1, "low": 1, "close": 1, "volume": vol / len(times)})
    return pd.DataFrame(rows, index=pd.DatetimeIndex(idx, name="date"))


def _sessions(end: dt.date, n: int) -> list[dt.date]:
    days, d = [], end
    while len(days) < n:
        d -= dt.timedelta(days=1)
        if d.weekday() < 5:
            days.append(d)
    return sorted(days)


TODAY = dt.date(2026, 11, 30)
AS_OF = dt.datetime(2026, 11, 30, 8, 30, tzinfo=NY)


def test_early_closes_follow_the_nyse_rule():
    assert early_closes(2026) == {dt.date(2026, 11, 27), dt.date(2026, 12, 24)}  # July 3 2026 is a Friday holiday
    assert dt.date(2025, 7, 3) in early_closes(2025)
    assert dt.date(2025, 11, 28) in early_closes(2025)


def test_half_days_picks_only_early_closes():
    assert half_days([dt.date(2026, 11, 26), dt.date(2026, 11, 27)]) == {dt.date(2026, 11, 27)}


def test_counts_only_the_window_before_the_cutoff():
    prior = {d: 400.0 for d in _sessions(TODAY, 20) if d != dt.date(2026, 11, 26)}  # Thanksgiving closed
    bars = _bars({**prior, TODAY: 400.0})
    # 08:30 cutoff: the 04:00 and 08:00 bars count (100 + 100 each day), so equal days give RVOL 1.
    r = time_of_day_rvol(bars, AS_OF, ticker="X")
    assert r.volume == 200 and r.baseline == 200 and r.rvol == pytest.approx(1.0)


def test_sunday_overnight_bars_are_not_a_session():
    """Since 2026-12-07 Massive returns overnight trading, so Sundays have bars from 21:00 ET."""
    today = dt.date(2026, 12, 14)
    half_day = dt.date(2026, 11, 27)
    regular = _bars({**{d: 400.0 for d in _sessions(today, 12) if d != half_day}, today: 800.0})
    overnight = _bars({dt.date(2026, 12, 6): 50.0, dt.date(2026, 12, 13): 50.0}, times=("21:00", "23:59"))
    as_of = dt.datetime(2026, 12, 14, 8, 30, tzinfo=NY)
    r = time_of_day_rvol(pd.concat([regular, overnight]).sort_index(), as_of, ticker="X")
    assert r == time_of_day_rvol(regular, as_of, ticker="X")
    assert r.rvol == pytest.approx(2.0)


def test_half_day_is_left_out_of_the_baseline():
    prior = {d: 400.0 for d in _sessions(TODAY, 20)}
    prior[dt.date(2026, 11, 27)] = 40.0  # thin post-Thanksgiving half-day would drag the baseline down
    bars = _bars({**prior, TODAY: 800.0})
    r = time_of_day_rvol(bars, AS_OF, ticker="X")
    assert dt.date(2026, 11, 27) in r.half_days_skipped
    assert r.rvol == pytest.approx(2.0)


def test_lookback_uses_the_most_recent_sessions():
    days = _sessions(TODAY, 30)
    prior = {d: (100.0 if i < 10 else 400.0) for i, d in enumerate(days)}
    r = time_of_day_rvol(_bars({**prior, TODAY: 400.0}), AS_OF, lookback=10)
    assert r.baseline == 200 and r.sessions == 10


def test_too_little_history_is_an_error_not_a_number():
    bars = _bars({d: 400.0 for d in _sessions(TODAY, 3)})
    with pytest.raises(RvolError):
        time_of_day_rvol(bars, AS_OF)


def test_cutoff_before_the_session_is_an_error():
    with pytest.raises(RvolError):
        time_of_day_rvol(_bars({}), dt.datetime(2026, 11, 30, 3, 0, tzinfo=NY))


def test_no_trades_today_is_rvol_zero():
    bars = _bars({d: 400.0 for d in _sessions(TODAY, 20)})
    assert time_of_day_rvol(bars, AS_OF).rvol == 0


class FakeClient:
    def __init__(self, today_volume: dict[str, float]):
        self.today_volume = today_volume

    def aggs(self, ticker, multiplier, timespan, start, end):
        if ticker not in self.today_volume:
            from tradekit.data.massive_rest import MassiveError

            raise MassiveError(404, f"https://example.invalid/{ticker}")
        prior = {d: 400.0 for d in _sessions(TODAY, 20)}
        return _bars({**prior, TODAY: self.today_volume[ticker]})


def test_gate_drops_low_rvol_and_unknowns_and_ranks_by_rvol_then_gap():
    df = pd.DataFrame(
        [
            {"ticker": "BIGGAP", "gap_pct": 12.0},  # gap on normal volume: not in play
            {"ticker": "HOT", "gap_pct": 3.0},
            {"ticker": "HOTTER", "gap_pct": -2.0},
            {"ticker": "GONE", "gap_pct": 9.0},  # no data: fails the gate
        ]
    )
    client = FakeClient({"BIGGAP": 400.0, "HOT": 1000.0, "HOTTER": 1600.0})
    out = apply_rvol_gate(df, client, AS_OF, min_rvol=2.0)
    assert out["ticker"].tolist() == ["HOTTER", "HOT"]
    assert out["rvol"].tolist() == pytest.approx([4.0, 2.5])


def test_gate_works_without_a_gap_column():
    df = pd.DataFrame([{"ticker": "HOT"}, {"ticker": "HOTTER"}])
    out = apply_rvol_gate(df, FakeClient({"HOT": 1000.0, "HOTTER": 1600.0}), AS_OF, min_rvol=2.0)
    assert out["ticker"].tolist() == ["HOTTER", "HOT"]


# --- Overnight trading (21:00-04:00 ET, since the 2026-12-07 session) --------------------------

LAUNCH = dt.date(2026, 12, 7)


def _overnight_bars(days, *, overnight=300.0, premarket=100.0) -> pd.DataFrame:
    """Each weekday: premarket bars, plus overnight bars (22:00 the evening before, 02:00) from LAUNCH."""
    idx, vol = [], []
    for day in days:
        if day >= LAUNCH:
            evening = day - dt.timedelta(days=1)  # Monday's opens on Sunday evening
            idx += [dt.datetime.combine(evening, dt.time(22, 0), tzinfo=NY)]
            idx += [dt.datetime.combine(day, dt.time(2, 0), tzinfo=NY)]
            vol += [overnight / 2, overnight / 2]
        for t in (dt.time(5, 0), dt.time(8, 0), dt.time(12, 0)):
            idx.append(dt.datetime.combine(day, t, tzinfo=NY))
            vol.append(premarket / 2 if t < dt.time(9, 30) else 1_000.0)
    df = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": vol}, index=pd.DatetimeIndex(idx))
    return df.sort_index()


def _weekdays(start: dt.date, end: dt.date) -> list[dt.date]:
    return [
        start + dt.timedelta(days=i)
        for i in range((end - start).days + 1)
        if (start + dt.timedelta(days=i)).weekday() < 5
    ]


DEC18_0830 = dt.datetime(2026, 12, 18, 8, 30, tzinfo=NY)


def test_overnight_volume_stays_out_of_the_default_window():
    days = _weekdays(dt.date(2026, 11, 16), dt.date(2026, 12, 18))
    with_overnight = _overnight_bars(days)
    without = with_overnight[with_overnight.index.time >= dt.time(4, 0)]
    without = without[without.index.time < dt.time(21, 0)]
    a = time_of_day_rvol(with_overnight, DEC18_0830)
    b = time_of_day_rvol(without, DEC18_0830)
    assert (a.volume, a.baseline, a.sessions) == (b.volume, b.baseline, b.sessions) == (100.0, 100.0, 20)
    assert a.overnight is False and a.to_dict()["overnight"] is False


def test_include_overnight_counts_from_21_and_uses_only_sessions_since_launch():
    days = _weekdays(dt.date(2026, 11, 16), dt.date(2026, 12, 18))
    bars = _overnight_bars(days)
    bars.loc[bars.index >= pd.Timestamp("2026-12-17 21:00", tz=NY), "volume"] *= 2  # a busy night and morning
    r = time_of_day_rvol(bars, DEC18_0830, include_overnight=True)
    assert r.sessions == 9  # Dec 7-11 and Dec 14-17: nothing from before overnight trading
    assert r.baseline == 400.0 and r.volume == 800.0 and r.rvol == 2.0
    assert r.to_dict()["overnight"] is True


def test_include_overnight_on_a_monday_counts_sunday_evening():
    days = _weekdays(dt.date(2026, 12, 7), dt.date(2026, 12, 21))
    bars = _overnight_bars(days)
    r = time_of_day_rvol(bars, dt.datetime(2026, 12, 21, 8, 30, tzinfo=NY), include_overnight=True)
    assert r.volume == 400.0 and r.rvol == 1.0


def test_include_overnight_in_the_evening_belongs_to_the_next_trading_date():
    days = _weekdays(dt.date(2026, 12, 7), dt.date(2026, 12, 17))
    bars = _overnight_bars(days)
    as_of = dt.datetime(2026, 12, 16, 22, 30, tzinfo=NY)  # Wednesday night: Thursday's session
    r = time_of_day_rvol(bars, as_of, include_overnight=True)
    assert (r.volume, r.baseline, r.sessions) == (150.0, 150.0, 8)  # only the 22:00 bar is in by 22:30


def test_include_overnight_needs_enough_sessions_since_launch():
    days = _weekdays(dt.date(2026, 11, 16), dt.date(2026, 12, 10))
    with pytest.raises(RvolError, match="since overnight trading began 2026-12-07"):
        time_of_day_rvol(_overnight_bars(days), dt.datetime(2026, 12, 10, 8, 30, tzinfo=NY), include_overnight=True)


def test_include_overnight_at_the_open_has_nothing_to_compare():
    with pytest.raises(RvolError, match="overnight open"):
        time_of_day_rvol(pd.DataFrame(), dt.datetime(2026, 12, 16, 21, 0, tzinfo=NY), include_overnight=True)


def test_fetch_asks_for_the_trading_date_after_21():
    from tradekit.screener.rvol_gate import fetch_rvol

    seen = {}

    class Client:
        def aggs(self, ticker, multiplier, timespan, start, end):
            seen["end"] = end
            return _overnight_bars(_weekdays(dt.date(2026, 12, 7), dt.date(2026, 12, 17)))

    fetch_rvol(Client(), "X", dt.datetime(2026, 12, 16, 22, 30, tzinfo=NY), include_overnight=True)
    assert seen["end"] == dt.date(2026, 12, 17)
