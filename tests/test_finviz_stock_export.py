"""Finviz Elite per-ticker export, ``/export/stock`` (#69 follow-up).

The endpoint answers a bad request with other data instead of an error: an unknown view
returns price history, an unknown timeframe returns daily bars, and only the first of several
tickers is exported. These tests pin that tradekit refuses such requests before any call, and
that a non-history view answered with price history is caught after it.

No network and no real token: ``finviz_get`` is replaced. The CSV bodies are shaped for the
checks under test; only price history's Date/Open/High/Low/Close/Volume headers matter to the
code, and every other view's headers are passed through as Finviz sends them.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pandas as pd
import pytest
import requests
from click.testing import CliRunner

from tradekit import cli as cli_mod
from tradekit.data import finviz_elite
from tradekit.data.finviz_stock_export import (
    STOCK_EXPORT_RANGES,
    STOCK_EXPORT_TIMEFRAMES,
    STOCK_EXPORT_VIEWS,
    StockExportFallback,
    looks_like_price_history,
    normalize_ticker,
    parse_stock_export,
    stock_export_params,
)

TOKEN = "test-token-not-real"

HISTORY_CSV = "Date,Open,High,Low,Close,Volume\n12/17/2026,480.1,486.0,478.2,484.9,21000000\n"
HISTORY_CSV += "12/18/2026,485.0,490.3,483.7,489.5,23500000\n"
OPTIONS_CSV = "Expiry,Strike,Type,Bid,Ask,Volume,Open Interest\n2027-01-15,500,Call,6.10,6.30,1200,8800\n"


# ----- request validation: nothing the endpoint would silently swap gets sent -----


def test_history_by_default_sends_only_the_ticker():
    assert stock_export_params("msft") == {"t": "MSFT"}


def test_history_with_timeframe_and_range():
    assert stock_export_params("MSFT", timeframe="d", date_range="ytd") == {"t": "MSFT", "p": "d", "r": "ytd"}


@pytest.mark.parametrize("view,ty", [(v, ty) for v, ty in STOCK_EXPORT_VIEWS.items() if ty])
def test_each_view_sends_its_ty_code(view, ty):
    assert stock_export_params("AAL", view=view) == {"t": "AAL", "ty": ty}


def test_view_codes_match_the_issue_notes():
    assert STOCK_EXPORT_VIEWS == {
        "history": None,
        "options": "oc",
        "filings": "lf",
        "short-interest": "si",
        "statements": "statements",
    }


@pytest.mark.parametrize("timeframe", STOCK_EXPORT_TIMEFRAMES)
def test_every_documented_timeframe_is_accepted(timeframe):
    assert stock_export_params("MSFT", timeframe=timeframe)["p"] == timeframe


@pytest.mark.parametrize("date_range", STOCK_EXPORT_RANGES)
def test_every_documented_range_is_accepted(date_range):
    assert stock_export_params("MSFT", date_range=date_range)["r"] == date_range


def test_timeframes_and_ranges_are_the_documented_sets():
    assert set(STOCK_EXPORT_TIMEFRAMES) == {"d", "w", "m", "i1", "i2", "i3", "i5", "i10", "i15", "i30", "h", "h2", "h4"}
    assert set(STOCK_EXPORT_RANGES) == {"d1", "d5", "m1", "m3", "m6", "ytd", "y1", "y2", "y5", "max"}


@pytest.mark.parametrize("view", ["oc", "quote", "chart", "History", ""])
def test_an_unknown_view_is_refused_because_finviz_would_return_price_history(view):
    with pytest.raises(ValueError, match="unknown view"):
        stock_export_params("MSFT", view=view)


@pytest.mark.parametrize("timeframe", ["i4", "daily", "D", "h3", "i60"])
def test_an_unknown_timeframe_is_refused_because_finviz_would_return_daily_bars(timeframe):
    with pytest.raises(ValueError, match="unknown timeframe"):
        stock_export_params("MSFT", timeframe=timeframe)


@pytest.mark.parametrize("date_range", ["y10", "1y", "YTD", "all", "w1"])
def test_an_unknown_range_is_refused(date_range):
    with pytest.raises(ValueError, match="unknown range"):
        stock_export_params("MSFT", date_range=date_range)


@pytest.mark.parametrize("view", ["options", "filings", "short-interest", "statements"])
@pytest.mark.parametrize("kwargs", [{"timeframe": "d"}, {"date_range": "ytd"}, {"timeframe": "w", "date_range": "y1"}])
def test_timeframe_and_range_are_refused_outside_price_history(view, kwargs):
    # On these views an invalid p or r silently returns price history; don't send either.
    with pytest.raises(ValueError, match="to the price-history view"):
        stock_export_params("MSFT", view=view, **kwargs)


@pytest.mark.parametrize("ticker", ["MSFT,AAPL", "MSFT AAPL", "msft;aapl", "MSFT\tAAPL"])
def test_a_ticker_list_is_refused_because_only_the_first_would_be_exported(ticker):
    with pytest.raises(ValueError, match="one ticker per export"):
        normalize_ticker(ticker)


@pytest.mark.parametrize("ticker,expected", [("aal", "AAL"), (" nvda ", "NVDA"), ("brk-b", "BRK-B"), ("BF.B", "BF.B")])
def test_ticker_is_trimmed_and_upper_cased(ticker, expected):
    assert normalize_ticker(ticker) == expected


@pytest.mark.parametrize("ticker", ["", "  ", "1ABC", "MS&FT", "AB=C", "TOOLONGSYMBOL"])
def test_a_malformed_ticker_is_refused(ticker):
    with pytest.raises(ValueError):
        normalize_ticker(ticker)


# ----- response checks -----


def test_price_history_is_parsed_with_finviz_headers():
    df = parse_stock_export(HISTORY_CSV, "history")
    assert list(df.columns) == ["Date", "Open", "High", "Low", "Close", "Volume"]
    assert len(df) == 2
    assert df["Close"].iloc[-1] == 489.5


def test_other_views_keep_their_headers():
    df = parse_stock_export(OPTIONS_CSV, "options")
    assert list(df.columns) == ["Expiry", "Strike", "Type", "Bid", "Ask", "Volume", "Open Interest"]


@pytest.mark.parametrize("view", ["options", "filings", "short-interest", "statements"])
def test_price_history_for_another_view_is_the_silent_fallback_and_raises(view):
    with pytest.raises(StockExportFallback, match=f"price history for the {view} view"):
        parse_stock_export(HISTORY_CSV, view)


@pytest.mark.parametrize("body", ["", "   \n"])
def test_an_empty_body_raises_rather_than_returning_an_empty_frame(body):
    with pytest.raises(ValueError, match="empty"):
        parse_stock_export(body, "history")


def test_price_history_detection_ignores_case_and_spaces():
    assert looks_like_price_history([" date", "OPEN", "High", "low", "Close ", "volume"])
    assert not looks_like_price_history(["Date", "Open", "High", "Low", "Close"])


# ----- provider: one request, token kept out of logs -----


@pytest.fixture
def fake_get(monkeypatch):
    """Replace ``finviz_get`` in the provider module; records each URL and serves ``state['body']``."""
    state: dict = {"urls": [], "body": HISTORY_CSV, "error": None}

    def fake(url, *, expect_csv=False, timeout=15, **kwargs):
        state["urls"].append(url)
        assert expect_csv
        if state["error"] is not None:
            raise state["error"]
        return SimpleNamespace(text=state["body"])

    monkeypatch.setattr(finviz_elite, "finviz_get", fake)
    return state


def _provider():
    return finviz_elite.FinvizEliteProvider(finviz_elite.FinvizEliteConfig(TOKEN))


def _query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query)


def test_provider_builds_the_export_url(fake_get):
    df = _provider().get_stock_export("msft", timeframe="d", date_range="ytd")
    assert len(df) == 2
    (url,) = fake_get["urls"]
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == "https://elite.finviz.com/export/stock"
    assert _query(url) == {"t": ["MSFT"], "p": ["d"], "r": ["ytd"], "auth": [TOKEN]}


def test_provider_sends_ty_for_a_view(fake_get):
    fake_get["body"] = OPTIONS_CSV
    _provider().get_stock_export("AAL", view="options")
    assert _query(fake_get["urls"][0]) == {"t": ["AAL"], "ty": ["oc"], "auth": [TOKEN]}


def test_provider_refuses_bad_input_without_a_request(fake_get):
    with pytest.raises(ValueError):
        _provider().get_stock_export("MSFT", view="options", date_range="ytd")
    with pytest.raises(ValueError):
        _provider().get_stock_export("MSFT,AAPL")
    assert fake_get["urls"] == []


def test_provider_raises_on_the_silent_fallback(fake_get):
    with pytest.raises(StockExportFallback):
        _provider().get_stock_export("MSFT", view="short-interest")


def test_provider_logs_the_url_with_the_token_redacted(fake_get, caplog):
    with caplog.at_level("INFO", logger="tradekit.data.finviz_elite"):
        _provider().get_stock_export("MSFT")
    assert "auth=***" in caplog.text
    assert TOKEN not in caplog.text


# ----- CLI: tradekit finviz-export -----


@pytest.fixture
def elite_env(monkeypatch, fake_get):
    monkeypatch.setattr(
        finviz_elite.FinvizEliteConfig, "from_env", classmethod(lambda cls: finviz_elite.FinvizEliteConfig(TOKEN))
    )
    return fake_get


def _run(args):
    return CliRunner().invoke(cli_mod.cli, ["finviz-export", *args])


def test_cli_writes_csv_to_stdout(elite_env):
    result = _run(["msft", "-p", "d", "-r", "ytd"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == "Date,Open,High,Low,Close,Volume"
    assert len(result.stdout.splitlines()) == 3
    assert _query(elite_env["urls"][0])["r"] == ["ytd"]
    assert TOKEN not in result.output


def test_cli_json_records(elite_env):
    elite_env["body"] = OPTIONS_CSV
    result = _run(["AAL", "--view", "options", "--json"])
    assert result.exit_code == 0, result.output
    records = json.loads(result.stdout)
    assert records == [
        {
            "Expiry": "2027-01-15",
            "Strike": 500,
            "Type": "Call",
            "Bid": 6.1,
            "Ask": 6.3,
            "Volume": 1200,
            "Open Interest": 8800,
        }
    ]


def test_cli_out_writes_a_file(elite_env, tmp_path):
    out = tmp_path / "msft.csv"
    result = _run(["MSFT", "--out", str(out)])
    assert result.exit_code == 0, result.output
    assert pd.read_csv(out)["Close"].tolist() == [484.9, 489.5]


@pytest.mark.parametrize(
    "args",
    [
        ["MSFT", "--view", "options", "-r", "ytd"],
        ["MSFT", "--view", "filings", "-p", "w"],
        ["MSFT,AAPL"],
        ["MSFT", "--json", "--out", "x.csv"],
    ],
)
def test_cli_refusals_are_usage_errors_and_make_no_request(elite_env, args):
    result = _run(args)
    assert result.exit_code == 2, result.output
    assert elite_env["urls"] == []


@pytest.mark.parametrize("args", [["MSFT", "--view", "oc"], ["MSFT", "-p", "i4"], ["MSFT", "-r", "y10"]])
def test_cli_choices_reject_undocumented_codes(elite_env, args):
    assert _run(args).exit_code == 2
    assert elite_env["urls"] == []


def test_cli_reports_the_fallback_instead_of_printing_price_history(elite_env):
    result = _run(["MSFT", "--view", "short-interest"])
    assert result.exit_code == 1
    assert "price history" in result.output
    assert "Date,Open" not in result.stdout


def test_cli_reports_an_http_400(elite_env):
    resp = requests.Response()
    resp.status_code = 400
    elite_env["error"] = requests.HTTPError("400 Client Error", response=resp)
    result = _run(["MSFT", "--view", "statements"])
    assert result.exit_code == 1
    assert "HTTP 400" in result.output


def test_cli_without_elite_exits_with_a_message(monkeypatch, fake_get):
    monkeypatch.setattr(finviz_elite.FinvizEliteConfig, "from_env", classmethod(lambda cls: None))
    result = _run(["MSFT"])
    assert result.exit_code == 1
    assert "FINVIZ_AUTH_TOKEN" in result.output
    assert fake_get["urls"] == []
