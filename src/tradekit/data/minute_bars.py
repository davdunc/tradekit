"""One-minute bars for one session: the Massive flat file first, Massive REST as the fallback.

Shared by the trade blotter and the session volume profile. The flat file for a date is
published the next morning, so a same-day call lands on REST. Errors log the exception
type only: a message can carry credentials or the keyed request URL (CWE-209).
"""

from __future__ import annotations

import datetime as dt
import gzip
import io
import logging
from typing import NamedTuple

from tradekit.config import ET, get_settings

logger = logging.getLogger(__name__)


class MinuteBar(NamedTuple):
    t: dt.datetime  # bar start, America/New_York
    o: float
    h: float
    l: float  # noqa: E741
    c: float
    v: float


def fetch_minute_bars(symbols: set[str], date: str, *, settings=None) -> dict[str, list[MinuteBar]]:
    """Return ``{symbol: [MinuteBar, ...]}`` sorted by time; a symbol with no data maps to ``[]``.

    One symbol goes to REST first: a single request beats downloading and scanning the
    whole-market flat file. Several symbols go to the flat file first, one download for all.
    """
    if len(symbols) == 1:
        out = _fetch_rest(symbols, date)
        if any(out.values()):
            return out
    settings = settings or get_settings()
    d = settings.data
    y, m, _ = date.split("-")
    key = f"us_stocks_sip/minute_aggs_v1/{y}/{m}/{date}.csv.gz"
    try:
        import boto3

        s3 = boto3.client(
            "s3",
            endpoint_url=d.backtest_endpoint,
            aws_access_key_id=d.backtest_access_key,  # aliases resolved once in config (#58)
            aws_secret_access_key=d.backtest_secret_key,
        )
        logger.info("Fetching s3://%s/%s", d.backtest_bucket, key)
        body = s3.get_object(Bucket=d.backtest_bucket, Key=key)["Body"].read()
    except Exception as exc:
        # Type only (CWE-209). The current date's file 403s until it is published the next
        # day, so this is the expected path for a same-day run, not only an error case.
        logger.info("Minute flat file unavailable for %s (%s)", date, type(exc).__name__)
        return {s: [] for s in symbols} if len(symbols) == 1 else _fetch_rest(symbols, date)

    out: dict[str, list[MinuteBar]] = {s: [] for s in symbols}
    with gzip.open(io.BytesIO(body), "rt") as fh:
        for line in fh:
            tk, _, _ = line.partition(",")
            if tk not in out:
                continue
            # ticker,volume,open,close,high,low,window_start(ns),transactions
            f = line.rstrip("\n").split(",")
            t = dt.datetime.fromtimestamp(int(f[6]) / 1e9, tz=dt.UTC).astimezone(ET)
            out[tk].append(MinuteBar(t, float(f[2]), float(f[4]), float(f[5]), float(f[3]), float(f[1])))
    for bars in out.values():
        bars.sort()
    return out


def _fetch_rest(symbols: set[str], date: str) -> dict[str, list[MinuteBar]]:
    """Same-day fallback through ``MassiveREST`` (shared rate limit, 403 audit, key redaction)."""
    from tradekit.data.massive_rest import MassiveError, MassiveREST

    out: dict[str, list[MinuteBar]] = {s: [] for s in symbols}
    try:
        client = MassiveREST()
    except MassiveError:
        logger.error("No Massive API key available for the minute-bar REST fallback")
        return out
    day = dt.date.fromisoformat(date)
    for symbol in symbols:
        try:
            df = client.aggs(symbol, 1, "minute", day, day)
            out[symbol] = [
                MinuteBar(r.Index.to_pydatetime(), r.open, r.high, r.low, r.close, r.volume) for r in df.itertuples()
            ]
        except MassiveError as exc:
            logger.error("REST minute bars failed for %s on %s: %s", symbol, date, exc.status)
    return out


def fetch_session_bars(ticker: str, session: dt.date) -> list:
    """One ticker's 1-minute bars with volume, as ``analysis.volume_profile.Bar`` (pure input)."""
    from tradekit.analysis.volume_profile import Bar

    rows = fetch_minute_bars({ticker}, session.isoformat())[ticker]
    return [Bar(t=r.t, high=r.h, low=r.l, close=r.c, volume=r.v) for r in rows]
