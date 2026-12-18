"""Put/call ratios from one option-chain snapshot: volume and open interest, whole chain and front expiry.

Pure computation (SPEC, #49): the caller hands in the raw ``results`` of Massive's
``GET /v3/snapshot/options/{underlyingAsset}``; nothing here fetches or stores.

What the two numbers mean, so a stored row isn't misread later:

- **Volume** is ``day.volume``, the current session's contracts traded. Taken after the close it is
  the day's total. Massive reports ``volume: 0`` for a contract that hasn't traded this session.
- **Open interest** is ``open_interest``, which Massive documents as held "at the end of the last
  trading day". Read after Thursday's close, it is Wednesday's closing OI; OCC publishes the new
  figure overnight. Massive keeps no OI history, which is why ``tradekit putcall record`` stores it.

The session is the New York date of the latest ``day.last_updated`` across contracts, not the
clock, so a run on a weekend or holiday names the session the numbers came from.
"""

from __future__ import annotations

import datetime as dt
from typing import Any
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")


class PutCallError(ValueError):
    """The snapshot can't give a ratio: no contracts, or no calls to divide by."""


def _ratio(puts: float, calls: float) -> float | None:
    return round(puts / calls, 4) if calls else None


def _side_totals(rows: list[dict[str, Any]]) -> dict[str, float | int | None]:
    put_vol = call_vol = put_oi = call_oi = 0
    for r in rows:
        kind = (r.get("details") or {}).get("contract_type")
        vol = int((r.get("day") or {}).get("volume") or 0)
        oi = int(r.get("open_interest") or 0)
        if kind == "put":
            put_vol += vol
            put_oi += oi
        elif kind == "call":
            call_vol += vol
            call_oi += oi
        # "other" (rare adjusted contracts) belongs to neither side.
    return {
        "put_volume": put_vol,
        "call_volume": call_vol,
        "volume_ratio": _ratio(put_vol, call_vol),
        "put_oi": put_oi,
        "call_oi": call_oi,
        "oi_ratio": _ratio(put_oi, call_oi),
    }


def session_of(results: list[dict[str, Any]]) -> tuple[dt.date | None, dt.datetime | None]:
    """The New York session date and time of the latest ``day.last_updated``; ``(None, None)`` if none traded."""
    latest = max((int((r.get("day") or {}).get("last_updated") or 0) for r in results), default=0)
    if not latest:
        return None, None
    when = dt.datetime.fromtimestamp(latest / 1e9, NY)
    return when.date(), when


def compute_putcall(results: list[dict[str, Any]], *, underlying: str, session: dt.date | None = None) -> dict:
    """Put/call totals and ratios for one chain snapshot.

    ``session`` defaults to the date :func:`session_of` finds. The front expiry is the earliest
    expiration on or after the session (for SPX that is the 0DTE SPXW on most days).

    Returns a flat dict, one stored row: ``session_date``, ``underlying``, the six whole-chain
    fields (``put_volume``, ``call_volume``, ``volume_ratio``, ``put_oi``, ``call_oi``,
    ``oi_ratio``), the same six prefixed ``front_``, plus ``front_expiry``, ``contracts`` and
    ``options_asof``. A ratio is None when its call side is zero.
    """
    if not results:
        raise PutCallError(f"{underlying}: the option chain snapshot has no contracts")
    found_session, asof = session_of(results)
    session = session or found_session
    if session is None:
        raise PutCallError(f"{underlying}: no contract in the snapshot has traded, so the session is unknown")

    expiries = sorted(
        {
            exp
            for r in results
            if (exp := (r.get("details") or {}).get("expiration_date")) and exp >= session.isoformat()
        }
    )
    front = expiries[0] if expiries else None
    whole = _side_totals(results)
    if not whole["call_volume"] and not whole["call_oi"]:
        raise PutCallError(f"{underlying}: the snapshot has no call volume or open interest")
    front_rows = [r for r in results if (r.get("details") or {}).get("expiration_date") == front]
    front_totals = {f"front_{k}": v for k, v in _side_totals(front_rows).items()}

    return {
        "session_date": session.isoformat(),
        "underlying": underlying.upper(),
        **whole,
        "front_expiry": front,
        **front_totals,
        "contracts": len(results),
        "options_asof": asof.isoformat() if asof else None,
    }


def moving_average(values: list[float | None], window: int) -> list[float | None]:
    """Trailing simple moving average; None until ``window`` non-missing values are in the window."""
    out: list[float | None] = []
    for i in range(len(values)):
        chunk = values[max(0, i - window + 1) : i + 1]
        present = [v for v in chunk if v is not None]
        out.append(round(sum(present) / window, 4) if len(chunk) == window and len(present) == window else None)
    return out
