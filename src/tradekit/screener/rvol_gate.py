"""The in-play gate: time-of-day RVOL from Massive minute bars, applied to scan candidates.

Volume first, then the gap, then the catalyst (operator rule, 2026-11-30). ``scan --min-rvol``
uses this to drop gappers trading on normal volume and to rank survivors by RVOL, then gap.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

import pandas as pd

from tradekit.analysis.rvol import DEFAULT_LOOKBACK, RvolError, RvolResult, time_of_day_rvol
from tradekit.analysis.sessions import trading_dates

logger = logging.getLogger(__name__)

#: Calendar days of minute bars fetched: 20 sessions is ~28 days, plus room for holiday weeks.
HISTORY_DAYS = 45


def fetch_rvol(
    client: Any,
    ticker: str,
    as_of: dt.datetime,
    lookback: int = DEFAULT_LOOKBACK,
    *,
    include_overnight: bool = False,
) -> RvolResult:
    """One minute-bar request per ticker (``MassiveREST.aggs`` follows pagination).

    Massive's minute-bar date range runs by trading date, so the range ends on the trading date
    ``as_of`` belongs to: after 21:00 ET that is tomorrow, whose overnight bars have started.
    """
    end = trading_dates(pd.DatetimeIndex([pd.Timestamp(as_of)]))[0].date()
    bars = client.aggs(ticker, 1, "minute", as_of.date() - dt.timedelta(days=HISTORY_DAYS), end)
    return time_of_day_rvol(bars, as_of, ticker=ticker, lookback=lookback, include_overnight=include_overnight)


def apply_rvol_gate(
    df: pd.DataFrame,
    client: Any,
    as_of: dt.datetime,
    min_rvol: float,
    lookback: int = DEFAULT_LOOKBACK,
    *,
    include_overnight: bool = False,
) -> pd.DataFrame:
    """Add an ``rvol`` column, drop names under ``min_rvol``, sort by RVOL then |gap|.

    A name whose RVOL can't be computed fails the gate: unknown volume is not in-play volume.
    """
    if df.empty:
        return df
    from tradekit.data.massive_rest import MassiveError

    values: list[float | None] = []
    for ticker in df["ticker"]:
        try:
            values.append(fetch_rvol(client, ticker, as_of, lookback, include_overnight=include_overnight).rvol)
        except (RvolError, MassiveError) as exc:
            logger.warning("RVOL unavailable, gated out: %s", exc)
            values.append(None)
    out = df.assign(rvol=values)
    kept = out[pd.to_numeric(out["rvol"], errors="coerce") >= min_rvol]
    dropped = len(out) - len(kept)
    if dropped:
        logger.info("RVOL gate %.1f dropped %d of %d candidates", min_rvol, dropped, len(out))
    # Watchlist frames have no gap column: rank by RVOL alone there.
    gap = pd.to_numeric(kept["gap_pct"], errors="coerce").abs() if "gap_pct" in kept.columns else 0.0
    return (
        kept.assign(_gap=gap).sort_values(["rvol", "_gap"], ascending=False).drop(columns="_gap").reset_index(drop=True)
    )
