"""Session volume profile — point of control and value area for a prior session.

The levels a morning plan anchors to: where yesterday's volume concentrated (the POC) and
the band that held most of it (value area high and low). An open outside value that gets
back in and holds tends to rotate to the other side of value (the "80% rule"); an open that
stays outside value is a trend read. Both need the three numbers this module computes.

Method (time-price, minute resolution): each regular-session 1-minute bar's volume is
spread evenly across its high-low range in fixed price bins. The POC is the heaviest bin.
The value area starts at the POC and grows two bins at a time toward whichever side holds
more volume until it covers ``value_share`` (70% by convention) of the session.

A tick-level profile on a charting platform can place the POC a few cents away from this
one; minute bars are what every data source here can serve.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import date, datetime, time

from tradekit.config import ET

RTH_OPEN = time(9, 30)
RTH_CLOSE = time(16, 0)
DEFAULT_VALUE_SHARE = 0.70


class VolumeProfileError(Exception):
    """No usable bars for the requested symbol and session."""


@dataclass(frozen=True)
class Bar:
    t: datetime
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class VolumeProfile:
    ticker: str
    session: date
    poc: float
    vah: float
    val: float
    value_share: float
    tick: float
    high: float
    low: float
    close: float
    volume: float
    bars: int


def default_tick(price: float) -> float:
    """About 0.1% of price, rounded to the cent, never below one cent."""
    return max(0.01, round(price * 0.001, 2))


def compute_profile(
    ticker: str,
    session: date,
    bars: list[Bar],
    *,
    tick: float | None = None,
    value_share: float = DEFAULT_VALUE_SHARE,
) -> VolumeProfile:
    """Build the profile from regular-session bars. Pure; no I/O."""
    rth = [b for b in bars if RTH_OPEN <= b.t.astimezone(ET).time() < RTH_CLOSE and b.volume > 0]
    if not rth:
        raise VolumeProfileError(f"no regular-session bars with volume for {ticker} on {session}")
    if not 0 < value_share <= 1:
        raise ValueError("value_share must be in (0, 1]")
    last = max(rth, key=lambda b: b.t)
    tick = tick or default_tick(last.close)

    bins: dict[int, float] = {}
    for b in rth:
        # The epsilon keeps a price that sits exactly on a bin edge (10.10 / 0.05) in that bin;
        # without it float division lands at 201.999… and floors one bin low.
        lo, hi = math.floor(b.low / tick + 1e-9), math.floor(b.high / tick + 1e-9)
        share = b.volume / (hi - lo + 1)
        for k in range(lo, hi + 1):
            bins[k] = bins.get(k, 0.0) + share

    total = sum(bins.values())
    poc = max(bins, key=lambda k: (bins[k], -k))  # ties: the lower bin, deterministic
    lo_bin, hi_bin = min(bins), max(bins)
    covered, up, dn = bins[poc], poc + 1, poc - 1
    top, bottom = poc, poc
    while covered < value_share * total and (up <= hi_bin or dn >= lo_bin):
        above = bins.get(up, 0.0) + bins.get(up + 1, 0.0)
        below = bins.get(dn, 0.0) + bins.get(dn - 1, 0.0)
        if (above >= below and up <= hi_bin) or dn < lo_bin:
            covered += above
            top = min(up + 1, hi_bin)
            up += 2
        else:
            covered += below
            bottom = max(dn - 1, lo_bin)
            dn -= 2

    return VolumeProfile(
        ticker=ticker,
        session=session,
        poc=round(poc * tick, 4),
        vah=round((top + 1) * tick, 4),
        val=round(bottom * tick, 4),
        value_share=round(covered / total, 4),
        tick=tick,
        high=max(b.high for b in rth),
        low=min(b.low for b in rth),
        close=last.close,
        volume=total,
        bars=len(rth),
    )


def fetch_session_bars(ticker: str, session: date) -> list[Bar]:
    """The session's 1-minute bars with volume, from the shared minute-bar fetcher."""
    from tradekit.data.minute_bars import fetch_minute_bars

    rows = fetch_minute_bars({ticker}, session.isoformat())[ticker]
    return [Bar(t=r.t, high=r.h, low=r.l, close=r.c, volume=r.v) for r in rows]


def to_dict(p: VolumeProfile) -> dict:
    out = asdict(p)
    out["session"] = p.session.isoformat()
    return out


def format_markdown(p: VolumeProfile) -> str:
    return (
        f"### 📊 Volume profile — {p.ticker} {p.session:%Y-%m-%d} (RTH, 1-min, bin {p.tick:g})\n\n"
        f"| Level | Price |\n|---|---:|\n"
        f"| Value area high | {p.vah:.2f} |\n| **Point of control** | **{p.poc:.2f}** |\n"
        f"| Value area low | {p.val:.2f} |\n\n"
        f"Value area holds {p.value_share:.0%} of {p.volume:,.0f} shares · session H {p.high:.2f} "
        f"L {p.low:.2f} C {p.close:.2f} · {p.bars} bars.\n"
        f"Open outside value and back inside for two 30-minute periods → rotation to the other side "
        f"of value (80% rule)."
    )
