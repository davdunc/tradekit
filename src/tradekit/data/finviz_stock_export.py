"""Finviz Elite per-ticker export (``/export/stock``): request validation and response checks.

The endpoint (documented on #69, 2026-12-20) takes:

- ``t``: the ticker. Required, case-insensitive. Only the **first** of several is exported.
- ``ty``: the view. Omitted means price history; ``oc`` options chain, ``lf`` latest filings,
  ``si`` short interest, ``statements`` financial statements.
- ``p``: the price-history timeframe (daily when omitted).
- ``r``: the price-history date range (all history when omitted, the same as ``max``).

Its failure mode is silent rather than loud. An unrecognized ``ty`` returns price history; an
unrecognized ``p`` returns daily bars; on the options-chain, filings and short-interest views an
invalid ``p`` or ``r`` returns price history instead of the view asked for. None of these is an
error, so a typo comes back as plausible data of the wrong kind. Only a malformed statements
sub-section parameter (``e``, ``s``, ``growth``) gets an HTTP 400.

So tradekit refuses, before any request, every value the endpoint would quietly replace:

- a ticker list (only its first symbol would be exported) or a malformed symbol;
- a view, timeframe or range outside the documented sets;
- ``p`` or ``r`` with any view but price history, where a bad one falls back silently.

The statements sub-section parameters are not sent at all. After the request,
``parse_stock_export`` refuses a non-history view that came back as price history anyway.

This module is pure: no network, no token. ``FinvizEliteProvider.get_stock_export`` makes the call.
"""

from __future__ import annotations

import io
import re

import pandas as pd

#: tradekit view name -> the endpoint's ``ty`` value (``None``: omit ``ty``, price history).
STOCK_EXPORT_VIEWS: dict[str, str | None] = {
    "history": None,
    "options": "oc",
    "filings": "lf",
    "short-interest": "si",
    "statements": "statements",
}

#: ``p`` values, as Finviz spells them: daily, weekly, monthly, 1-30 minute, 1/2/4 hour.
STOCK_EXPORT_TIMEFRAMES: tuple[str, ...] = (
    "d",
    "w",
    "m",
    "i1",
    "i2",
    "i3",
    "i5",
    "i10",
    "i15",
    "i30",
    "h",
    "h2",
    "h4",
)

#: ``r`` values: 1 and 5 days, 1/3/6 months, year to date, 1/2/5 years, all history.
STOCK_EXPORT_RANGES: tuple[str, ...] = ("d1", "d5", "m1", "m3", "m6", "ytd", "y1", "y2", "y5", "max")

# One US symbol: a letter, then letters, digits, "." or "-" (BRK-B, BF.B). No separators.
_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
_LIST_SEPARATORS = re.compile(r"[,;\s]")

_PRICE_HISTORY_HEADERS = frozenset({"date", "open", "high", "low", "close", "volume"})


class StockExportFallback(ValueError):
    """Finviz answered a non-history view with price history: the view was not exported."""


def normalize_ticker(ticker: str) -> str:
    """The single, upper-cased symbol to send as ``t``; ``ValueError`` for a list or a bad symbol."""
    raw = (ticker or "").strip()
    if not raw:
        raise ValueError("a ticker is required")
    if _LIST_SEPARATORS.search(raw):
        raise ValueError(f"one ticker per export, got {raw!r}: Finviz would export only the first and drop the rest")
    symbol = raw.upper()
    if not _TICKER_RE.match(symbol):
        raise ValueError(f"{raw!r} is not a ticker symbol")
    return symbol


def stock_export_params(
    ticker: str,
    view: str = "history",
    timeframe: str | None = None,
    date_range: str | None = None,
) -> dict[str, str]:
    """Query parameters for ``/export/stock``, in order, without the auth token.

    Raises ``ValueError`` for anything the endpoint would silently replace with other data.
    """
    params = {"t": normalize_ticker(ticker)}
    if view not in STOCK_EXPORT_VIEWS:
        raise ValueError(
            f"unknown view {view!r}; choose one of {', '.join(STOCK_EXPORT_VIEWS)}. "
            "Finviz answers an unknown view with price history, not an error."
        )
    ty = STOCK_EXPORT_VIEWS[view]
    if ty is not None:
        params["ty"] = ty
        given = [name for name, value in (("timeframe", timeframe), ("range", date_range)) if value is not None]
        if given:
            verb = "apply" if len(given) > 1 else "applies"
            raise ValueError(
                f"{' and '.join(given)} only {verb} to the price-history view, not {view!r}. "
                "On the other views an invalid p or r returns price history instead of the view."
            )
        return params
    if timeframe is not None:
        if timeframe not in STOCK_EXPORT_TIMEFRAMES:
            raise ValueError(
                f"unknown timeframe {timeframe!r}; choose one of {', '.join(STOCK_EXPORT_TIMEFRAMES)}. "
                "Finviz answers an unknown timeframe with daily bars."
            )
        params["p"] = timeframe
    if date_range is not None:
        if date_range not in STOCK_EXPORT_RANGES:
            raise ValueError(f"unknown range {date_range!r}; choose one of {', '.join(STOCK_EXPORT_RANGES)}.")
        params["r"] = date_range
    return params


def looks_like_price_history(columns) -> bool:
    """True when the export's headers are Date/Open/High/Low/Close/Volume (case-insensitive)."""
    return _PRICE_HISTORY_HEADERS <= {str(c).strip().lower() for c in columns}


def parse_stock_export(text: str, view: str = "history") -> pd.DataFrame:
    """Parse the export's CSV. Headers are kept exactly as Finviz sends them.

    Raises ``ValueError`` for an empty body, and ``StockExportFallback`` when a non-history view
    came back as price history (the silent fallback the request checks are meant to prevent).
    """
    if not text or not text.strip():
        raise ValueError(f"Finviz returned an empty {view} export")
    df = pd.read_csv(io.StringIO(text))
    if view != "history" and looks_like_price_history(df.columns):
        raise StockExportFallback(
            f"Finviz returned price history for the {view} view, so the {view} export did not happen"
        )
    return df
