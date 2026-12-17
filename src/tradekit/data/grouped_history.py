"""Whole-market daily bars from Massive: one grouped-daily request per session, cached on disk.

The RS filter needs ~60 sessions of every US stock. Per-ticker requests would be thousands of
calls; the grouped endpoint returns the whole market for one date in one call, so a full history is
~60 requests (well under the shared 10/s limiter) and a warm cache costs one request a day.

A completed session never changes, so its file is cached forever under
``cache_dir()/massive/grouped/YYYY-MM-DD.csv.gz``. Holidays return no rows and are skipped
(and cached as empty so they are not asked for again). Today's session is never cached.

``snapshot_session`` builds a provisional row for today from the whole-market snapshot, so the
filter can run premarket or intraday with the live price as "today".
"""

from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path

import pandas as pd

from tradekit.config import now_et
from tradekit.data.massive_rest import MassiveREST

logger = logging.getLogger(__name__)

COLUMNS = ["ticker", "date", "open", "high", "low", "close", "volume"]


def _cache_root() -> Path:
    from tradekit.paths import cache_dir

    return cache_dir() / "massive" / "grouped"


def _from_results(day: dt.date, rows: pd.DataFrame) -> pd.DataFrame:
    if rows.empty:
        return pd.DataFrame(columns=COLUMNS)
    df = rows.rename(columns={"T": "ticker", "o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
    df["date"] = day
    return df[COLUMNS]


def grouped_day(client: MassiveREST, day: dt.date, *, cache: Path | None = None) -> pd.DataFrame:
    """One session of whole-market daily bars; cached if the session is complete."""
    root = cache or _cache_root()
    path = root / f"{day.isoformat()}.csv.gz"
    if path.exists():
        df = pd.read_csv(path)
        df["date"] = day
        return df[COLUMNS] if not df.empty else pd.DataFrame(columns=COLUMNS)
    df = _from_results(day, client.grouped_daily(day))
    if day < now_et().date():
        root.mkdir(parents=True, exist_ok=True)
        df.to_csv(path, index=False)
    return df


def fetch_grouped_history(
    sessions: int, *, end: dt.date | None = None, client: MassiveREST | None = None, cache: Path | None = None
) -> pd.DataFrame:
    """The last ``sessions`` trading sessions on or before ``end`` (default: yesterday, New York)."""
    client = client or MassiveREST(app="tradekit-rsfilter")
    day = end or (now_et().date() - dt.timedelta(days=1))
    frames: list[pd.DataFrame] = []
    tries = 0
    while len(frames) < sessions:
        tries += 1
        if tries > sessions * 2 + 10:
            raise RuntimeError(f"found only {len(frames)} sessions walking back from {end}")
        if day.weekday() < 5:
            df = grouped_day(client, day, cache=cache)
            if not df.empty:
                frames.append(df)
        day -= dt.timedelta(days=1)
    return pd.concat(frames[::-1], ignore_index=True)


def snapshot_session(client: MassiveREST | None = None) -> pd.DataFrame:
    """A provisional bar for today per ticker from the whole-market snapshot (live price as close).

    Premarket the snapshot's ``day`` bar is still empty, so the last trade (or last minute bar) is
    the close, high and low fall back to it, and volume is the minute bar's accumulated volume.
    """
    client = client or MassiveREST(app="tradekit-rsfilter")
    rows = []
    for t in client.market_snapshot():
        day, mn, last = t.get("day") or {}, t.get("min") or {}, t.get("lastTrade") or {}
        price = last.get("p") or mn.get("c") or day.get("c")
        if not price:
            continue
        rows.append(
            {
                "ticker": t.get("ticker"),
                "date": now_et().date(),
                "open": day.get("o") or price,
                "high": max(day.get("h") or 0, price),
                "low": min(day.get("l") or price, price),
                "close": price,
                "volume": day.get("v") or mn.get("av") or 0,
            }
        )
    return pd.DataFrame(rows, columns=COLUMNS)


def stock_universe(client: MassiveREST | None = None, *, types: tuple[str, ...] = ("CS", "ADRC")) -> set[str]:
    """Active common stocks and ADRs (no ETFs, warrants, units, SPACs' rights), cached for the day."""
    root = _cache_root().parent
    path = root / f"universe-{'-'.join(types)}-{now_et().date().isoformat()}.txt"
    if path.exists():
        return set(path.read_text().split())
    client = client or MassiveREST(app="tradekit-rsfilter")
    tickers = sorted({t for kind in types for t in client.reference_tickers(kind)})
    root.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(tickers))
    return set(tickers)
