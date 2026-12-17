import datetime as dt

import pandas as pd
import pytest

from tradekit.analysis.rs_filter import RSFilterError, RSFilterParams, compute_rs_filter

DAYS = [dt.date(2026, 11, 2) + dt.timedelta(days=i) for i in range(60)]


def _series(ticker: str, closes: list[float], volume: float = 5e6, rng: float = 0.01) -> list[dict]:
    return [
        {"ticker": ticker, "date": d, "high": c * (1 + rng), "low": c * (1 - rng), "close": c, "volume": volume}
        for d, c in zip(DAYS, closes)
    ]


def _bars(**extra: list[float]) -> pd.DataFrame:
    flat = [100.0] * 59
    rows = _series("SPY", flat + [100.0])  # benchmark flat
    for t, closes in extra.items():
        rows += _series(t, closes)
    return pd.DataFrame(rows)


def test_leader_laggard_and_neutral():
    base = [50.0] * 54
    up = base + [51, 52, 53, 54, 55, 57]  # +3.6% today, +11.8% over 5
    down = base + [49, 48, 47, 46, 45, 43]
    flat = [50.0] * 60
    out = compute_rs_filter(_bars(UPP=up, DWN=down, FLT=flat), RSFilterParams(min_dollar_volume=0))
    assert out.loc["UPP", "signal"] == 1
    assert out.loc["DWN", "signal"] == -1
    assert out.loc["FLT", "signal"] == 0
    assert list(out.index) == ["UPP", "FLT", "DWN"]  # sorted by score
    assert "SPY" not in out.index
    assert out.attrs["benchmark"] == "SPY"


def test_spreads_are_relative_to_benchmark():
    spy = [100.0] * 54 + [100, 100, 100, 100, 100, 102]  # +2% today
    rows = _series("SPY", spy) + _series("ABC", [50.0] * 59 + [51.0])  # +2% today
    out = compute_rs_filter(pd.DataFrame(rows), RSFilterParams(min_dollar_volume=0))
    assert out.loc["ABC", "spread_today"] == pytest.approx(0.0)
    assert out.loc["ABC", "signal"] == 0


def test_market_gate_blocks_leaders_in_a_down_tape():
    spy = [100.0] * 54 + [99, 98, 97, 96, 95, 95]
    up = [50.0] * 54 + [51, 52, 53, 54, 55, 57]
    rows = _series("SPY", spy) + _series("UPP", up)
    p_off = RSFilterParams(min_dollar_volume=0)
    p_on = RSFilterParams(min_dollar_volume=0, market_gate=True)
    assert compute_rs_filter(pd.DataFrame(rows), p_off).loc["UPP", "signal"] == 1
    assert compute_rs_filter(pd.DataFrame(rows), p_on).loc["UPP", "signal"] == 0


def test_gates_drop_cheap_illiquid_and_odd_symbols():
    cheap = [2.0] * 60
    thin = [50.0] * 60
    rows = _series("SPY", [100.0] * 60) + _series("CHP", cheap) + _series("THN", thin, volume=1000)
    rows += _series("AB.WS", [50.0] * 60)
    out = compute_rs_filter(pd.DataFrame(rows), RSFilterParams())
    assert "CHP" not in out.index  # under min price
    assert "THN" not in out.index  # under min dollar volume
    assert "AB.WS" not in out.index  # not a common-stock symbol


def test_errors():
    with pytest.raises(RSFilterError, match="benchmark"):
        compute_rs_filter(pd.DataFrame(_series("ABC", [1.0] * 60)))
    with pytest.raises(RSFilterError, match="missing"):
        compute_rs_filter(pd.DataFrame({"ticker": ["SPY"], "close": [1.0]}))
