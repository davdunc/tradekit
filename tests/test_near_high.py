"""``tradekit scan --near-high``: stocks within N% of their 52-week high (#69).

No network: the Finviz Elite export is replaced by a frame shaped like the live one
(headers verified 2026-12-10; ``52-Week High`` is a percentage distance, ``Average Volume``
in thousands, ``Market Cap`` in millions).
"""

from __future__ import annotations

import json

import pandas as pd
import pytest
from click.testing import CliRunner

from tradekit import cli as cli_mod
from tradekit.data import finviz_elite
from tradekit.data.finviz_elite import near_52w_high, near_high_band
from tradekit.screener import premarket


def _export() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "Ticker": ["ATH", "NEAR", "EDGE", "FAR", "THIN", "CHEAP", "BLANK"],
            "Company": ["At High", "Near Co", "Edge Co", "Far Co", "Thin Co", "Cheap Co", "Blank Co"],
            "Sector": ["Technology"] * 7,
            "Industry": ["Software"] * 7,
            "Market Cap": [1000.5, 2000.0, 3000.0, 4000.0, 500.0, 100.0, 700.0],
            "Price": [50.0, 40.0, 30.0, 20.0, 25.0, 1.5, 60.0],
            "Change": ["1.20%", "-0.50%", "0.00%", "2.00%", "0.10%", "3.00%", "0.40%"],
            "52-Week High": ["0.00%", "-1.25%", "-5.00%", "-7.50%", "-2.00%", "-1.00%", "-"],
            "52-Week Low": ["50.00%", "25.00%", "20.00%", "10.00%", "-", "200.00%", "30.00%"],
            "Average Volume": [900.0, 1500.0, 600.0, 800.0, 40.0, 2000.0, 900.0],
            "Relative Volume": [1.3, 0.8, 1.0, 2.1, 0.5, 1.1, 0.9],
        }
    )


@pytest.mark.parametrize(
    "pct,band",
    [(0.5, "b0to3h"), (3, "b0to3h"), (3.01, "b0to5h"), (5, "b0to5h"), (7.5, "b0to10h"), (10, "b0to10h")],
)
def test_band_is_the_narrowest_that_covers_pct(pct, band):
    assert near_high_band(pct) == band


@pytest.mark.parametrize("pct", [0, -1, 10.01, 25])
def test_band_refuses_pct_outside_zero_to_ten(pct):
    with pytest.raises(ValueError):
        near_high_band(pct)


def test_local_cut_is_exact_and_closest_first():
    out = near_52w_high(_export(), 5.0)
    # FAR (-7.5) is outside 5%; EDGE (-5.00) is on the boundary and kept; BLANK has no value.
    assert out["Ticker"].tolist() == ["ATH", "CHEAP", "NEAR", "THIN", "EDGE"]


def test_a_blank_distance_is_dropped_not_read_as_at_the_high():
    assert "BLANK" not in near_52w_high(_export(), 10.0)["Ticker"].tolist()


def test_price_and_volume_floors_apply():
    out = near_52w_high(_export(), 5.0, min_price=2.0, min_avg_volume=500_000)
    assert out["Ticker"].tolist() == ["ATH", "NEAR", "EDGE"]  # CHEAP under $2, THIN under 500K


def test_local_cut_needs_the_52_week_column():
    with pytest.raises(KeyError, match="52-Week High"):
        near_52w_high(_export().drop(columns=["52-Week High"]), 5.0)


@pytest.fixture
def elite(monkeypatch):
    """A configured Elite provider whose export is ``_export()``; records the band asked for."""
    seen: dict = {}

    def fake_universe(self, filters=None, cols=None, ttl_minutes=None, refresh=False):
        seen["filters"], seen["cols"] = filters, cols
        return _export()

    monkeypatch.setattr(
        finviz_elite.FinvizEliteConfig, "from_env", classmethod(lambda cls: finviz_elite.FinvizEliteConfig("tok"))
    )
    monkeypatch.setattr(finviz_elite.FinvizEliteProvider, "get_universe", fake_universe)
    return seen


def test_scan_near_high_normalizes_columns_and_units(elite):
    df = premarket.scan_near_high(5.0, min_price=2.0, min_avg_volume=500_000)
    assert elite["filters"] == "ta_highlow52w_b0to5h,ind_stocksonly,sh_price_o1"
    assert "high_52w" in elite["cols"]
    assert list(df.columns) == premarket.NEAR_HIGH_OUTPUT
    first = df.iloc[0]
    assert first["ticker"] == "ATH"
    assert first["off_high_pct"] == 0.0
    assert first["change_pct"] == 1.2
    assert first["avg_volume"] == 900_000  # export reports thousands
    assert first["market_cap_m"] == 1000.5  # stays in millions


def test_scan_near_high_asks_finviz_for_both_distances(elite):
    premarket.scan_near_high(5.0)
    assert {"high_52w", "low_52w"} <= set(elite["cols"])


def test_scan_near_high_derives_the_52_week_high_and_low_prices(elite):
    df = premarket.scan_near_high(5.0).set_index("ticker")
    # ATH: $50 at the high, 50% above the low -> high $50.00, low $50 / 1.5.
    assert df.loc["ATH", "high_52w"] == 50.0
    assert df.loc["ATH", "low_52w"] == 33.33
    # NEAR: $40 is 1.25% under the high and 25% over the low.
    assert df.loc["NEAR", "high_52w"] == 40.51
    assert df.loc["NEAR", "low_52w"] == 32.0
    assert df.loc["NEAR", "off_low_pct"] == 25.0


def test_a_blank_low_distance_gives_no_low_price_not_zero(elite):
    df = premarket.scan_near_high(5.0).set_index("ticker")
    assert pd.isna(df.loc["THIN", "low_52w"])
    assert pd.isna(df.loc["THIN", "off_low_pct"])
    assert df.loc["THIN", "high_52w"] == 25.51  # the high is still known: $25 is 2% under it


def test_level_from_distance_inverts_finvizs_percentage():
    price = pd.Series([196.18, 10.0, 10.0])
    distance = pd.Series([-0.49, 100.0, None])
    out = premarket.level_from_distance(price, distance)
    assert out.iloc[0] == 197.15  # 196.18 / 0.9951
    assert out.iloc[1] == 5.0
    assert pd.isna(out.iloc[2])


def test_cli_json_carries_the_high_and_low_prices(elite):
    first = json.loads(_run(["--near-high", "5", "--json"]).stdout)["results"][0]
    assert (first["ticker"], first["high_52w"], first["low_52w"]) == ("ATH", 50.0, 33.33)


def test_scan_near_high_without_elite_is_an_error_not_an_empty_list(monkeypatch):
    monkeypatch.setattr(finviz_elite.FinvizEliteConfig, "from_env", classmethod(lambda cls: None))
    with pytest.raises(premarket.NearHighUnavailable, match="FINVIZ_AUTH_TOKEN"):
        premarket.scan_near_high(5.0)


def _run(args):
    return CliRunner().invoke(cli_mod.cli, ["scan", *args])


def test_cli_json_contract(elite):
    result = _run(["--near-high", "5", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["within_pct"] == 5.0
    assert payload["max_price"] is None  # the gap scan's price cap is not applied by default
    assert payload["count"] == len(payload["results"]) == 3
    assert payload["results"][0]["ticker"] == "ATH"
    assert payload["source"] == "finviz elite"


def test_cli_min_volume_overrides_the_floor(elite):
    payload = json.loads(_run(["--near-high", "5", "--json", "--min-volume", "1000000"]).stdout)
    assert [r["ticker"] for r in payload["results"]] == ["NEAR"]


@pytest.mark.parametrize("pct", ["0", "10.5", "-3"])
def test_cli_rejects_pct_outside_range(pct):
    assert _run(["--near-high", pct]).exit_code == 2


@pytest.mark.parametrize("flag,value", [("--min-gap", "3"), ("--min-rvol", "2")])
def test_cli_gap_scan_filters_are_usage_errors_with_near_high(flag, value):
    result = _run(["--near-high", "5", flag, value])
    assert result.exit_code == 2
    assert flag in result.output


def test_cli_json_without_near_high_is_a_usage_error():
    result = _run(["--json"])
    assert result.exit_code == 2
    assert "--near-high" in result.output


def test_cli_without_elite_exits_with_a_message(monkeypatch):
    monkeypatch.setattr(finviz_elite.FinvizEliteConfig, "from_env", classmethod(lambda cls: None))
    result = _run(["--near-high", "5"])
    assert result.exit_code == 1
    assert "FINVIZ_AUTH_TOKEN" in result.output
