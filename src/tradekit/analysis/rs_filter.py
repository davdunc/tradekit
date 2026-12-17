"""Relative strength vs a benchmark, as a pass / fail market filter over a whole universe.

The same math as ``pine/rs_filter_vs_spy.pine``, on daily bars, so the TradingView screen and the
Massive-backed run agree:

- **spread today**: the stock's % change from the prior close minus the benchmark's, in % points;
- **spread N-session**: the same over ``lookback`` sessions;
- **RRS** (Real Relative Strength): the stock's ``rrs_len``-session move minus the move the
  benchmark implied for it (benchmark move / benchmark ATR × stock ATR), in stock ATRs. It keeps a
  high-beta name from passing only because the index moved.

A **leader** (+1) beats the benchmark on all three by the thresholds; a **laggard** (−1) is the
mirror image. Pure computation: bars in, a DataFrame out (no I/O, see ``tests/test_analysis_purity``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import pandas as pd

_COMMON = re.compile(r"^[A-Z]{1,5}$")  # drops warrants, units, preferreds, test symbols


@dataclass(frozen=True)
class RSFilterParams:
    benchmark: str = "SPY"
    lookback: int = 5
    rrs_len: int = 12
    rvol_len: int = 20
    min_spread: float = 0.5  # % points, both spreads
    min_rrs: float = 0.5  # stock ATRs
    min_rvol: float = 0.0  # 0 = off; the in-play gate is 2.0
    min_price: float = 5.0
    min_dollar_volume: float = 20e6  # average daily $ volume over rvol_len; 0 = off
    market_gate: bool = False  # True: leaders only when the benchmark is up over lookback, laggards when down

    @property
    def sessions_needed(self) -> int:
        """Sessions of history the calculation needs (ATR warm-up included)."""
        return max(self.lookback, self.rrs_len, self.rvol_len) + 3 * self.rrs_len + 2


class RSFilterError(ValueError):
    pass


def _atr(high: pd.DataFrame, low: pd.DataFrame, close: pd.DataFrame, length: int) -> pd.DataFrame:
    """Wilder ATR (Pine's ``ta.atr``: RMA of true range), per column."""
    prev = close.shift(1)
    tr = pd.concat([high - low, (high - prev).abs(), (low - prev).abs()]).groupby(level=0).max()
    tr = tr.reindex(close.index)
    return tr.ewm(alpha=1 / length, adjust=False, min_periods=length).mean()


def compute_rs_filter(bars: pd.DataFrame, params: RSFilterParams | None = None) -> pd.DataFrame:
    """Score every ticker in ``bars`` against the benchmark.

    ``bars`` is long-format daily OHLCV: columns ``ticker, date, high, low, close, volume`` (``open``
    optional), one row per ticker per session, the last session being the one scored. The benchmark
    must be among the tickers.

    Returns one row per ticker that passes the price / liquidity / RVOL gates, sorted by ``score``
    (best leaders first), with ``signal`` +1 / −1 / 0.
    """
    p = params or RSFilterParams()
    need = {"ticker", "date", "high", "low", "close", "volume"}
    if missing := need - set(bars.columns):
        raise RSFilterError(f"bars missing columns: {sorted(missing)}")

    wide = bars.pivot_table(index="date", columns="ticker", values=["high", "low", "close", "volume"], aggfunc="last")
    wide = wide.sort_index()
    close, high, low, volume = wide["close"], wide["high"], wide["low"], wide["volume"]
    if p.benchmark not in close.columns:
        raise RSFilterError(f"benchmark {p.benchmark} not in bars")
    if len(close) < max(p.lookback, p.rrs_len) + 2:
        raise RSFilterError(f"need at least {max(p.lookback, p.rrs_len) + 2} sessions, got {len(close)}")

    last, prev = close.iloc[-1], close.iloc[-2]
    back = close.iloc[-1 - p.lookback]
    day_pct = (last / prev - 1) * 100
    n_pct = (last / back - 1) * 100
    b = p.benchmark

    atr = _atr(high, low, close, p.rrs_len).iloc[-1]
    move = last - close.iloc[-1 - p.rrs_len]
    b_atr = atr[b]
    expected = move[b] / b_atr * atr if b_atr and b_atr > 0 else pd.Series(float("nan"), index=atr.index)
    rrs = (move - expected) / atr.where(atr > 0)

    vol_win = volume.iloc[-p.rvol_len :]
    rvol = volume.iloc[-1] / vol_win.mean().where(vol_win.mean() > 0)
    dollar_vol = (close.iloc[-p.rvol_len :] * vol_win).mean()

    out = pd.DataFrame(
        {
            "close": last,
            "pct_today": day_pct,
            "pct_n": n_pct,
            "spread_today": day_pct - day_pct[b],
            "spread_n": n_pct - n_pct[b],
            "rrs": rrs,
            "rvol": rvol,
            "avg_dollar_volume": dollar_vol,
        }
    )
    out.index.name = "ticker"
    bench = out.loc[b].copy()
    out = out.drop(index=b)

    keep = out.index.to_series().str.match(_COMMON) & out["close"].notna() & prev.reindex(out.index).notna()
    if p.min_price:
        keep &= out["close"] >= p.min_price
    if p.min_dollar_volume:
        keep &= out["avg_dollar_volume"] >= p.min_dollar_volume
    if p.min_rvol:
        keep &= out["rvol"] >= p.min_rvol
    out = out[keep].copy()

    bench_up = bench["pct_n"] > 0
    long_ok = (not p.market_gate) or bench_up
    short_ok = (not p.market_gate) or not bench_up
    leader = (
        long_ok & (out["spread_today"] >= p.min_spread) & (out["spread_n"] >= p.min_spread) & (out["rrs"] >= p.min_rrs)
    )
    laggard = (
        short_ok
        & (out["spread_today"] <= -p.min_spread)
        & (out["spread_n"] <= -p.min_spread)
        & (out["rrs"] <= -p.min_rrs)
    )
    out["signal"] = 0
    out.loc[leader, "signal"] = 1
    out.loc[laggard, "signal"] = -1
    out["score"] = (out["spread_today"].fillna(0) + out["spread_n"].fillna(0)) / 2 + out["rrs"].fillna(0)
    out.attrs.update(
        benchmark=b,
        session=str(close.index[-1]),
        benchmark_pct_today=float(bench["pct_today"]),
        benchmark_pct_n=float(bench["pct_n"]),
        params=p.__dict__,
    )
    return out.sort_values("score", ascending=False)
