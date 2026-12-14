"""Tests for the session volume profile. Synthetic bars only — no network."""

from __future__ import annotations

import datetime as dt

import pytest

from tradekit.analysis.volume_profile import (
    Bar,
    VolumeProfileError,
    compute_profile,
    default_tick,
    format_markdown,
    to_dict,
)
from tradekit.config import ET

DAY = dt.date(2026, 10, 22)


def bar(hhmm: str, low: float, high: float, vol: float, close: float | None = None) -> Bar:
    h, m = map(int, hhmm.split(":"))
    t = dt.datetime(DAY.year, DAY.month, DAY.day, h, m, tzinfo=ET)
    return Bar(t=t, high=high, low=low, close=close if close is not None else (low + high) / 2, volume=vol)


def test_poc_is_heaviest_bin():
    bars = [bar("09:30", 10.00, 10.00, 100), bar("09:31", 10.10, 10.10, 900), bar("09:32", 10.20, 10.20, 100)]
    p = compute_profile("TEST", DAY, bars, tick=0.05)
    assert p.poc == pytest.approx(10.10)


def test_value_area_covers_at_least_the_share_and_brackets_poc():
    vols = [10, 20, 40, 80, 40, 20, 10]
    bars = [bar(f"09:{30 + i}", 10.0 + 0.05 * i, 10.0 + 0.05 * i, v) for i, v in enumerate(vols)]
    p = compute_profile("TEST", DAY, bars, tick=0.05)
    assert p.val <= p.poc < p.vah
    assert p.value_share >= 0.70
    assert p.poc == pytest.approx(10.15)


def test_volume_spread_evenly_across_bar_range():
    # One wide bar: every bin gets an equal share, so the POC is the lowest bin (deterministic tie-break).
    p = compute_profile("TEST", DAY, [bar("10:00", 20.00, 20.20, 500)], tick=0.05)
    assert p.poc == pytest.approx(20.00)
    assert p.volume == pytest.approx(500)


def test_premarket_and_after_hours_bars_are_excluded():
    bars = [
        bar("08:00", 50.0, 50.0, 10_000),
        bar("09:45", 40.0, 40.0, 100),
        bar("16:05", 60.0, 60.0, 10_000),
    ]
    p = compute_profile("TEST", DAY, bars, tick=0.05)
    assert p.poc == pytest.approx(40.0)
    assert p.bars == 1


def test_no_rth_bars_raises():
    with pytest.raises(VolumeProfileError):
        compute_profile("TEST", DAY, [bar("07:00", 1.0, 1.0, 5)])


def test_bad_value_share_raises():
    with pytest.raises(ValueError):
        compute_profile("TEST", DAY, [bar("10:00", 1.0, 1.0, 5)], value_share=1.5)


def test_default_tick_scales_with_price():
    assert default_tick(5.0) == 0.01
    assert default_tick(550.0) == 0.55


def test_render_and_dict():
    p = compute_profile("TEST", DAY, [bar("10:00", 9.9, 10.1, 100)], tick=0.05)
    assert "Point of control" in format_markdown(p)
    assert to_dict(p)["session"] == "2026-10-22"
