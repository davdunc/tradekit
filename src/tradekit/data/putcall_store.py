"""SQLite history of daily put/call rows (``tradekit putcall``): one row per session and underlying.

Massive's snapshot has no open-interest history, so this table is the only record of it. Rows are
written once: a second ``record`` for the same session and underlying keeps the first row unless
``replace=True`` (``--force``). That makes the timer safe to re-run and keeps a Saturday re-run from
mixing Friday's volume with open interest OCC published overnight.

The file is ``paths.putcall_db()`` (``$TRADEKIT_PUTCALL_DB``, else ``<data_dir>/putcall.sqlite``).
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path

COLUMNS = (
    "session_date",
    "underlying",
    "put_volume",
    "call_volume",
    "volume_ratio",
    "put_oi",
    "call_oi",
    "oi_ratio",
    "front_expiry",
    "front_put_volume",
    "front_call_volume",
    "front_volume_ratio",
    "front_put_oi",
    "front_call_oi",
    "front_oi_ratio",
    "contracts",
    "pages",
    "options_asof",
    "source",
    "recorded_at",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS putcall_daily (
    session_date        TEXT    NOT NULL,  -- YYYY-MM-DD, New York session the volume belongs to
    underlying          TEXT    NOT NULL,  -- SPX, SPY, ...
    put_volume          INTEGER NOT NULL,
    call_volume         INTEGER NOT NULL,
    volume_ratio        REAL,              -- put_volume / call_volume
    put_oi              INTEGER NOT NULL,  -- open interest at the prior session's close
    call_oi             INTEGER NOT NULL,
    oi_ratio            REAL,
    front_expiry        TEXT,              -- earliest expiration on or after session_date
    front_put_volume    INTEGER,
    front_call_volume   INTEGER,
    front_volume_ratio  REAL,
    front_put_oi        INTEGER,
    front_call_oi       INTEGER,
    front_oi_ratio      REAL,
    contracts           INTEGER NOT NULL,
    pages               INTEGER,
    options_asof        TEXT,              -- latest day.last_updated, New York time
    source              TEXT    NOT NULL,
    recorded_at         TEXT    NOT NULL,  -- UTC, when this row was written
    PRIMARY KEY (session_date, underlying)
)
"""


def connect(path: Path | None = None) -> sqlite3.Connection:
    if path is None:
        from tradekit.paths import putcall_db

        path = putcall_db()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(SCHEMA)
    return conn


def save(row: dict, *, path: Path | None = None, replace: bool = False) -> bool:
    """Store one row. True if written; False if that session/underlying was already there and kept."""
    full = {c: row.get(c) for c in COLUMNS}
    full["recorded_at"] = full["recorded_at"] or dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
    placeholders = ", ".join(f":{c}" for c in COLUMNS)
    with connect(path) as conn:
        cur = conn.execute(f"{verb} INTO putcall_daily ({', '.join(COLUMNS)}) VALUES ({placeholders})", full)
        written = cur.rowcount == 1
    conn.close()
    return written


def history(underlying: str, *, days: int = 20, path: Path | None = None) -> list[dict]:
    """The last ``days`` stored rows for ``underlying``, oldest first."""
    with connect(path) as conn:
        rows = conn.execute(
            "SELECT * FROM putcall_daily WHERE underlying = ? ORDER BY session_date DESC LIMIT ?",
            (underlying.upper(), days),
        ).fetchall()
    conn.close()
    return [dict(r) for r in reversed(rows)]
