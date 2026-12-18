"""Gap references for a 23-hour market: 16:00 close (default), 20:00 after-hours close, 04:00 handoff."""

import datetime as dt
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from tradekit.analysis.gaps import GapReferences, gap_pct, gap_references
from tradekit.data.massive import MassiveProvider

NY = ZoneInfo("America/New_York")


def bars(*rows):
    """(\"YYYY-MM-DD HH:MM\" New York time, close, volume) rows, as MassiveREST.aggs returns them."""
    index = pd.DatetimeIndex([pd.Timestamp(r[0], tz=NY) for r in rows], name="date")
    closes = [r[1] for r in rows]
    return pd.DataFrame(
        {"open": closes, "high": closes, "low": closes, "close": closes, "volume": [r[2] for r in rows]}, index=index
    )


#: Thursday 2026-12-17's regular and after-hours session, Friday's overnight, Friday's premarket.
FRIDAY = bars(
    ("2026-12-17 15:59", 100.0, 5_000),
    ("2026-12-17 16:30", 101.0, 800),
    ("2026-12-17 19:59", 102.0, 200),
    ("2026-12-17 22:00", 103.0, 300),
    ("2026-12-18 03:59", 104.0, 100),
    ("2026-12-18 08:00", 105.0, 1_000),
)


def test_references_for_a_weekday():
    refs = gap_references(FRIDAY, dt.date(2026, 12, 18))
    assert refs == GapReferences(dt.date(2026, 12, 18), 100.0, 102.0, 104.0, 400.0)
    assert [refs.price(r) for r in ("close", "after_hours", "handoff")] == [100.0, 102.0, 104.0]
    with pytest.raises(ValueError, match="unknown gap reference"):
        refs.price("open")


def test_monday_reaches_back_to_friday_and_sunday_evening():
    monday = bars(
        ("2026-12-18 15:59", 50.0, 1),
        ("2026-12-18 19:00", 51.0, 1),
        ("2026-12-20 21:30", 52.0, 7),  # Sunday evening: Monday's overnight
        ("2026-12-21 01:00", 53.0, 3),
        ("2026-12-21 07:00", 54.0, 10),
    )
    refs = gap_references(monday, dt.date(2026, 12, 21))
    assert (refs.close, refs.after_hours, refs.handoff, refs.overnight_volume) == (50.0, 51.0, 53.0, 10.0)


def test_early_close_and_holiday():
    # Thursday 2026-12-24 closes at 13:00; Friday is Christmas; Monday's gap looks back to Thursday.
    after_christmas = bars(
        ("2026-12-24 12:59", 70.0, 1),
        ("2026-12-24 13:05", 71.0, 1),
        ("2026-12-24 16:59", 72.0, 1),
        ("2026-12-28 06:00", 73.0, 1),
    )
    refs = gap_references(after_christmas, dt.date(2026, 12, 28))
    assert (refs.close, refs.after_hours, refs.handoff) == (70.0, 72.0, None)


def test_before_overnight_trading_there_is_no_handoff():
    pre_launch = bars(("2026-12-03 15:59", 10.0, 1), ("2026-12-03 19:59", 10.5, 1), ("2026-12-04 05:00", 11.0, 1))
    refs = gap_references(pre_launch, dt.date(2026, 12, 4))
    assert (refs.close, refs.after_hours, refs.handoff, refs.overnight_volume) == (10.0, 10.5, None, 0.0)


def test_no_bars_no_references():
    assert gap_references(pd.DataFrame(), dt.date(2026, 12, 18)) == GapReferences(
        dt.date(2026, 12, 18), None, None, None, 0.0
    )


def test_gap_pct_is_none_without_both_prices():
    assert gap_pct(105.0, 100.0) == 5.0
    assert gap_pct(None, 100.0) is None and gap_pct(105.0, None) is None and gap_pct(105.0, 0) is None


def test_gap_pct_reports_a_zero_price_instead_of_hiding_it():
    assert gap_pct(0.0, 100.0) == -100.0


# --- MassiveProvider.get_premarket ------------------------------------------------------------

FRI_0815 = dt.datetime(2026, 12, 18, 8, 15, tzinfo=NY)


def provider(minute_bars, gap_reference="close", prev_close=100.25, now=FRI_0815):
    rest = SimpleNamespace(
        stock_snapshot=lambda t: {"prevDay": {"c": prev_close}},
        aggs=lambda *a, **k: minute_bars,
    )
    return MassiveProvider(rest=rest, clock=lambda: now, gap_reference=gap_reference)


def test_default_gap_is_still_from_the_official_close():
    data = provider(FRIDAY).get_premarket("X")
    assert data["gap_pct"] == gap_pct(105.0, 100.25) and data["gap_ref"] == "close"
    assert data["prev_close"] == 100.25  # the snapshot's official close, not the 15:59 bar
    assert (data["gap_close_pct"], data["gap_after_hours_pct"], data["gap_handoff_pct"]) == (
        gap_pct(105.0, 100.25),
        gap_pct(105.0, 102.0),
        gap_pct(105.0, 104.0),
    )
    assert (data["ref_after_hours"], data["ref_handoff"], data["overnight_volume"]) == (102.0, 104.0, 400.0)
    assert data["pre_volume"] == 1_000 and data["pre_bars"] == 1  # overnight bars are not premarket


@pytest.mark.parametrize(("reference", "price"), [("after_hours", 102.0), ("handoff", 104.0)])
def test_gap_reference_can_be_chosen(reference, price):
    data = provider(FRIDAY, gap_reference=reference).get_premarket("X")
    assert (data["gap_pct"], data["gap_ref"]) == (gap_pct(105.0, price), reference)


def test_missing_handoff_falls_back_to_the_close_and_says_so():
    quiet_night = FRIDAY[FRIDAY["volume"].isin([5_000, 800, 200, 1_000])]  # no overnight trades
    data = provider(quiet_night, gap_reference="handoff").get_premarket("X")
    assert (data["gap_pct"], data["gap_ref"], data["gap_handoff_pct"]) == (gap_pct(105.0, 100.25), "close", None)


def test_no_premarket_still_means_none_for_every_gap():
    data = provider(FRIDAY, now=FRI_0815.replace(hour=10)).get_premarket("X")
    assert data["has_premarket"] is False
    assert data["gap_pct"] is data["gap_close_pct"] is data["gap_handoff_pct"] is None


def test_unknown_gap_reference_is_refused():
    with pytest.raises(ValueError, match="unknown gap reference"):
        provider(FRIDAY, gap_reference="open")


def test_get_provider_passes_the_gap_reference(monkeypatch):
    import tradekit.cli as cli
    import tradekit.data.massive as massive

    monkeypatch.setattr(massive, "MassiveREST", lambda: SimpleNamespace())
    assert cli.get_provider("massive")._gap_reference == "close"
    assert cli.get_provider("massive", gap_reference="handoff")._gap_reference == "handoff"
