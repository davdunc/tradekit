"""CLI entry point for tradekit."""

import logging
import os
import sys
from pathlib import Path

import click
from rich.console import Console

from tradekit.analysis.gex import DEFAULT_RATE as GEX_DEFAULT_RATE
from tradekit.config import (
    ET,
    LEGACY_PAI_DIR,
    env_var,
    get_settings,
    legacy_pai_dir,
    now_et,
    previous_session,
    shared_env_path,
)
from tradekit.data.finviz_http import FinvizThrottled, FinvizUnavailable
from tradekit.errors import EnrichmentError
from tradekit.paths import data_dir as tradekit_data_dir
from tradekit.paths import debate_dir, group_snapshot, review_file
from tradekit.paths import reviews_dir as reviews_dir_default

console = Console(force_terminal=True)
logger = logging.getLogger("tradekit")

source_option = click.option(
    "--source",
    type=click.Choice(["yahoo", "massive", "finviz", "backtest"], case_sensitive=False),
    default=None,
    help="Data source: yahoo (default), massive, finviz, or backtest.",
)


def get_provider(source: str | None = None):
    """Return the appropriate data provider based on source name."""
    settings = get_settings()
    source = source or settings.data_source
    if source == "massive":
        from tradekit.data.massive import MassiveProvider

        return MassiveProvider()
    elif source == "finviz":
        from tradekit.data.finviz_elite import FinvizEliteProvider

        return FinvizEliteProvider()
    elif source == "backtest":
        from tradekit.data.backtest import BacktestProvider

        return BacktestProvider()
    else:
        from tradekit.data.yahoo import YahooProvider

        return YahooProvider()


def _market_session() -> str:
    """Return a description of the current market session in ET."""
    t = now_et()
    hour, minute = t.hour, t.minute
    mins = hour * 60 + minute

    if mins < 4 * 60:
        return "Overnight (market closed)"
    elif mins < 9 * 60 + 30:
        return "Pre-market"
    elif mins < 16 * 60:
        return "Market open"
    elif mins < 20 * 60:
        return "After-hours"
    else:
        return "Overnight (market closed)"


class _FinvizAwareGroup(click.Group):
    """Report a Finviz throttle, an unreadable screener or a dead data provider as UNAVAILABLE (exit 3).

    Never as an empty result: a scanner that returns nothing because the tool is broken must
    not look like a quiet tape (#16, #17).
    """

    def invoke(self, ctx: click.Context):
        try:
            return super().invoke(ctx)
        except FinvizThrottled as e:
            console.print(
                f"[red]Finviz throttled: {e}.[/red]\n"
                "[red]Results are UNAVAILABLE, not empty. The rate budget is shared by every node; "
                "retry after the window resets.[/red]"
            )
            ctx.exit(3)
        except FinvizUnavailable as e:
            console.print(
                f"[red]Finviz unavailable: {e}.[/red]\n"
                "[red]Results are UNAVAILABLE, not empty. The public-site scraper is only the fallback; "
                "set FINVIZ_AUTH_TOKEN to use the Elite export instead.[/red]"
            )
            ctx.exit(3)
        except EnrichmentError as e:
            console.print(
                f"[red]Market data unavailable: {e}.[/red]\n"
                "[red]Results are UNAVAILABLE, not empty. Check the symbols listed and the data "
                "provider (key, network, outage); changing scan thresholds will not help.[/red]"
            )
            ctx.exit(3)


@click.group(cls=_FinvizAwareGroup)
@click.option("-v", "--verbose", is_flag=True, help="Enable verbose logging.")
def cli(verbose: bool):
    """tradekit — Pre-market screening and technical analysis toolkit."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )
    et = now_et()
    # Banner on stderr so `--json` stdout stays a single parseable document.
    Console(stderr=True, force_terminal=True).print(
        f"[dim]{et.strftime('%a %b %d, %I:%M %p')} ET — {_market_session()}[/dim]"
    )


@cli.command()
@click.option("--preset", default="premarket_gap", help="Screener preset name.")
@click.option("--min-gap", type=float, default=None, help="Override minimum gap %.")
@click.option("--min-volume", type=int, default=None, help="Override minimum avg daily volume.")
@click.option("--max-price", type=float, default=None, help="Override maximum price.")
@click.option(
    "--min-rvol",
    type=float,
    default=None,
    help="In-play gate: drop names under this time-of-day RVOL (Massive minute bars), rank by RVOL then gap.",
)
@source_option
def scan(
    preset: str,
    min_gap: float | None,
    min_volume: int | None,
    max_price: float | None,
    min_rvol: float | None,
    source: str | None,
):
    """Run the pre-market stock scanner.

    With --min-rvol, volume comes first: a gap on normal volume is not in play.
    """
    from tradekit.reports.terminal import print_scan_results
    from tradekit.screener.premarket import scan_premarket

    settings = get_settings()
    provider = get_provider(source)

    # Apply CLI overrides to screener settings
    if min_gap is not None:
        settings.screener.min_gap_pct = min_gap
    if min_volume is not None:
        settings.screener.min_avg_volume = min_volume
    if max_price is not None:
        settings.screener.max_price = max_price

    console.print("[bold]Running pre-market scan...[/bold]")
    df = scan_premarket(settings=settings, preset=preset, provider=provider)
    if min_rvol is not None:
        from tradekit.data.massive_rest import MassiveError, MassiveREST
        from tradekit.screener.rvol_gate import apply_rvol_gate

        try:
            client = MassiveREST()
        except MassiveError as exc:
            raise click.ClickException(f"--min-rvol needs Massive minute bars: {exc}") from exc
        df = apply_rvol_gate(df, client, now_et(), min_rvol)
    print_scan_results(df)

    if not df.empty:
        tickers = df["ticker"].tolist()
        console.print(f"\n[dim]Tickers: {', '.join(tickers)}[/dim]")


@cli.command()
@click.argument("tickers", nargs=-1, required=True)
@click.option("--at", "at_time", default=None, help="Cutoff time HH:MM ET (default: now).")
@click.option(
    "--date", "on_date", type=click.DateTime(["%Y-%m-%d"]), default=None, help="Session date (default: today ET)."
)
@click.option("--lookback", type=int, default=20, show_default=True, help="Prior full sessions in the baseline.")
@click.option("--min", "min_rvol", type=float, default=2.0, show_default=True, help="In-play threshold.")
@click.option("--gate", is_flag=True, help="Exit 1 if any ticker is under --min or unavailable.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
def rvol(tickers, at_time, on_date, lookback, min_rvol, gate, as_json):
    """Time-of-day RVOL: volume from 04:00 ET to now vs the same window over prior sessions.

    Half-days (the July 3, post-Thanksgiving and Christmas Eve early closes) are left out of the
    baseline. In-play is volume first, then the gap, then the catalyst.
    """
    import datetime as dt
    import json

    from tradekit.analysis.rvol import RvolError
    from tradekit.data.massive_rest import MassiveError, MassiveREST
    from tradekit.screener.rvol_gate import fetch_rvol

    now = now_et()
    day = on_date.date() if on_date else now.date()
    if at_time:
        try:
            hh, mm = (int(x) for x in at_time.split(":"))
            cutoff = dt.time(hh, mm)
        except ValueError as exc:
            raise click.BadParameter(f"{at_time!r} is not HH:MM", param_hint="--at") from exc
    else:
        cutoff = now.time().replace(second=0, microsecond=0)
    as_of = dt.datetime.combine(day, cutoff, tzinfo=ET)

    try:
        client = MassiveREST()
    except MassiveError as exc:
        raise click.ClickException(f"Massive unavailable: {exc}") from exc

    rows, failed = [], False
    for t in (x.upper() for x in tickers):
        try:
            r = fetch_rvol(client, t, as_of, lookback)
            ok = r.rvol >= min_rvol
            rows.append({**r.to_dict(), "pass": ok})
        except (RvolError, MassiveError) as exc:
            ok = False
            rows.append({"ticker": t, "error": str(exc), "pass": False})
        failed |= not ok

    if as_json:
        click.echo(json.dumps({"as_of": as_of.isoformat(), "min_rvol": min_rvol, "results": rows}, indent=2))
    else:
        click.echo(f"RVOL to {as_of:%Y-%m-%d %H:%M} ET vs {lookback} prior full sessions · gate {min_rvol:.1f}")
        for r in rows:
            if "error" in r:
                click.echo(f"  {r['ticker']:<6} UNAVAILABLE ({r['error']})")
                continue
            mark = "PASS" if r["pass"] else "FAIL"
            note = f" · skipped half-days {', '.join(r['half_days_skipped'])}" if r["half_days_skipped"] else ""
            click.echo(
                f"  {r['ticker']:<6} {r['rvol']:5.2f}  {mark}  vol {r['volume']:,.0f} / base {r['baseline']:,.0f}"
                f" ({r['sessions']} sessions){note}"
            )
    if gate and failed:
        sys.exit(1)


@cli.command()
@click.argument("ticker")
@click.option("--period", default="3mo", help="History period (e.g. 1mo, 3mo, 6mo, 1y).")
@source_option
def analyze(ticker: str, period: str, source: str | None):
    """Run deep technical analysis on a ticker."""
    from tradekit.analysis.indicators import compute_all_indicators
    from tradekit.analysis.levels import find_support_resistance, get_nearest_levels
    from tradekit.analysis.scoring import compute_composite_score
    from tradekit.analysis.volume import add_volume_indicators
    from tradekit.reports.terminal import print_analysis

    settings = get_settings()
    presets = settings.load_indicator_presets()
    provider = get_provider(source)

    ticker = ticker.upper()
    console.print(f"[bold]Analyzing {ticker}...[/bold]")

    # Fetch data
    quote = provider.get_quote(ticker)
    df = provider.get_history(ticker, period=period)
    if df.empty:
        console.print(f"[red]No data available for {ticker}[/red]")
        return

    # Compute indicators
    df = compute_all_indicators(df, presets=presets)
    df = add_volume_indicators(df)

    # Score
    latest = df.iloc[-1]
    score = compute_composite_score(latest, presets.get("scoring_weights"))

    # Levels
    sr_levels = find_support_resistance(df)
    current_price = quote.get("price", latest.get("close", 0))
    nearest = get_nearest_levels(current_price, sr_levels)

    print_analysis(ticker, score, nearest, quote)

    # Print RVOL and ATR prominently
    console.print("[bold]Volatility & Volume:[/bold]")
    rvol = latest.get("relative_volume")
    if rvol is not None:
        rvol_style = "bold green" if rvol >= 2.0 else "green" if rvol >= 1.5 else "yellow" if rvol >= 1.0 else "red"
        console.print(f"  RVOL: [{rvol_style}]{rvol:.2f}x[/{rvol_style}]", end="")
        if rvol >= 3.0:
            console.print("  [bold magenta]EXTREME[/bold magenta]")
        elif rvol >= 2.0:
            console.print("  [bold green]HIGH[/bold green]")
        elif rvol >= 1.5:
            console.print("  [green]ABOVE AVG[/green]")
        elif rvol >= 1.0:
            console.print("  [yellow]NORMAL[/yellow]")
        else:
            console.print("  [red]BELOW AVG[/red]")

    atr = latest.get("atr")
    atr_pct = latest.get("atr_pct")
    if atr is not None:
        console.print(f"  ATR(14): ${atr:.2f}  ({atr_pct:.1f}% of price)")

    vwap = latest.get("vwap")
    if vwap is not None:
        current = quote.get("price", latest.get("close", 0))
        vwap_dist = ((current - vwap) / vwap * 100) if vwap else 0
        vwap_style = "green" if vwap_dist > 0 else "red"
        console.print(f"  VWAP: ${vwap:.2f}  [{vwap_style}]({vwap_dist:+.1f}%)[/{vwap_style}]")

    console.print()

    # Print indicator snapshot
    console.print("[bold]Indicator Snapshot:[/bold]")
    rsi = latest.get("rsi")
    if rsi is not None:
        rsi_style = "red" if rsi > 70 else "green" if rsi < 30 else "white"
        console.print(f"  RSI(14): [{rsi_style}]{rsi:.1f}[/{rsi_style}]")

    macd_h = latest.get("macd_histogram")
    if macd_h is not None:
        macd_style = "green" if macd_h > 0 else "red"
        console.print(f"  MACD Hist: [{macd_style}]{macd_h:.3f}[/{macd_style}]")

    stoch_k = latest.get("stoch_k")
    stoch_d = latest.get("stoch_d")
    if stoch_k is not None:
        console.print(f"  Stochastic: %K={stoch_k:.1f}  %D={stoch_d:.1f}")

    console.print()


@cli.command()
@click.argument("tickers", nargs=-1)
@click.option("--watchlist", "watchlist_name", default=None, help="Scan a named watchlist instead of listing tickers.")
@click.option("--period", default="5d", help="Intraday window (e.g. 1d, 5d). Needs >=34 bars for the 34-SMA.")
@click.option("--interval", default="15m", help="Bar interval — the setup's timeframe (default 15m).")
@click.option("--all", "show_all", is_flag=True, help="Show every ticker, not just sandwich hits.")
@source_option
def sandwich(
    tickers: tuple[str, ...],
    watchlist_name: str | None,
    period: str,
    interval: str,
    show_all: bool,
    source: str | None,
):
    """Detect the 15-Minute VWAP Sandwich across one or more tickers.

    A "sandwich" is when the 9-EMA and 34-SMA close on opposite sides of the New
    York session VWAP on the 15m chart — the state that precedes a Fashionably
    Late VWAP cross. Direction is inferred from which average leads. Best with
    --source=massive (true intraday bars with volume).
    """
    from rich.table import Table

    from tradekit.analysis.setups import detect_vwap_sandwich

    settings = get_settings()

    symbols = [t.upper() for t in tickers]
    if watchlist_name:
        wl = settings.load_watchlists().get(watchlist_name)
        if not wl:
            console.print(f"[red]Watchlist '{watchlist_name}' is empty or not found.[/red]")
            return
        symbols = [s.upper() for s in wl]
    if not symbols:
        console.print("[red]Provide one or more tickers, or --watchlist NAME.[/red]")
        return

    provider = get_provider(source)
    if (source or settings.data_source) not in ("massive", "backtest"):
        console.print(
            "[yellow]Note:[/yellow] intraday session VWAP is most reliable with "
            "[bold]--source=massive[/bold]; other sources may lack 15m volume bars."
        )

    console.print(f"[bold]Scanning {len(symbols)} ticker(s) for the {interval} VWAP sandwich...[/bold]")

    def num(x, spec: str = "{:.2f}") -> str:
        return spec.format(x) if x is not None else "—"

    rows = []  # (symbol, result_dict | None, error_str | None)
    for sym in symbols:
        try:
            df = provider.get_history(sym, period=period, interval=interval)
        except Exception as e:
            logger.warning("history fetch failed for %s: %s", sym, e)
            rows.append((sym, None, "error"))
            continue
        if df is None or df.empty:
            rows.append((sym, None, "no data"))
            continue
        rows.append((sym, detect_vwap_sandwich(df), None))

    hits = [(s, r) for s, r, _ in rows if r and r["sandwich"]]

    table = Table(title=f"15m VWAP Sandwich — {now_et().strftime('%a %b %d %I:%M %p')} ET")
    table.add_column("Ticker", style="bold")
    table.add_column("Sandwich")
    table.add_column("Bias")
    table.add_column("Close", justify="right")
    table.add_column("9-EMA", justify="right")
    table.add_column("VWAP", justify="right")
    table.add_column("34-SMA", justify="right")
    table.add_column("Spread%", justify="right")

    for sym, res, err in rows:
        if err:
            if show_all:
                table.add_row(sym, f"[dim]{err}[/dim]", "", "", "", "", "", "")
            continue
        if not res["sandwich"] and not show_all:
            continue
        if res["sandwich"]:
            bias = res["direction"]
            mark = "[green]✔ bull[/green]" if bias == "bullish" else "[red]✔ bear[/red]"
            bias_txt = f"[green]{bias}[/green]" if bias == "bullish" else f"[red]{bias}[/red]"
        else:
            mark, bias_txt = "[dim]—[/dim]", "[dim]—[/dim]"
        table.add_row(
            sym,
            mark,
            bias_txt,
            num(res["close"]),
            num(res["ema"]),
            num(res["vwap"]),
            num(res["sma"]),
            num(res["spread_pct"], "{:+.2f}"),
        )

    console.print(table)
    if hits:
        console.print("[bold]" + f"{len(hits)} hit(s):[/bold] " + ", ".join(f"{s} ({r['direction']})" for s, r in hits))
    else:
        console.print("[dim]No sandwich setups found.[/dim]")


@cli.command()
@click.argument("ticker")
@click.option("--period", default="3mo", help="History period for level detection.")
@source_option
def levels(ticker: str, period: str, source: str | None):
    """Show support and resistance levels for a ticker."""
    from tradekit.analysis.levels import find_support_resistance, get_nearest_levels
    from tradekit.analysis.volume import find_high_volume_nodes

    provider = get_provider(source)
    ticker = ticker.upper()

    console.print(f"[bold]Support/Resistance for {ticker}...[/bold]")
    quote = provider.get_quote(ticker)
    df = provider.get_history(ticker, period=period)

    if df.empty:
        console.print(f"[red]No data for {ticker}[/red]")
        return

    sr = find_support_resistance(df)
    current_price = quote.get("price", df["close"].iloc[-1])
    nearest = get_nearest_levels(current_price, sr)

    console.print(f"\n  Current: [bold]${current_price:.2f}[/bold]\n")

    for r in nearest.get("resistance", []):
        dist = (r["level"] - current_price) / current_price * 100
        console.print(f"  [red]R ${r['level']:.2f}[/red]  (+{dist:.1f}%)  strength: {r['strength']}")

    console.print(f"  [bold cyan]→ ${current_price:.2f}[/bold cyan]")

    for s in nearest.get("support", []):
        dist = (current_price - s["level"]) / current_price * 100
        console.print(f"  [green]S ${s['level']:.2f}[/green]  (-{dist:.1f}%)  strength: {s['strength']}")

    # High volume nodes
    hvn = find_high_volume_nodes(df["close"], df["volume"])
    if hvn:
        console.print("\n  [yellow]High Volume Nodes:[/yellow] " + "  ".join(f"${p:.2f}" for p in hvn))

    console.print()


@cli.command()
@click.option("--name", default="default", help="Watchlist name from config.")
@source_option
def watchlist(name: str, source: str | None):
    """Review watchlist tickers with pre-market data."""
    from tradekit.reports.terminal import print_scan_results
    from tradekit.screener.premarket import scan_watchlist

    settings = get_settings()
    provider = get_provider(source)
    console.print(f"[bold]Scanning watchlist '{name}'...[/bold]")

    df = scan_watchlist(settings=settings, watchlist_name=name, provider=provider)
    print_scan_results(df, title=f"Watchlist: {name}")


@cli.command()
@source_option
@click.option("--json", "as_json", is_flag=True, help="Emit the assessment as JSON (the LifeOS contract).")
@click.option(
    "--as-of", "as_of", default=None, help="Session date YYYY-MM-DD (default: today, ET). Replays use bars before it."
)
@click.option("--config", "config_path", default=None, help="Regime config (default ~/.config/tradekit/regime.yaml).")
@click.option(
    "--event", "events", multiple=True, help="Event flag TYPE:LABEL (repeatable), e.g. fomc:'FOMC minutes 13:00 CT'."
)
@click.option("--no-save", is_flag=True, help="Do not store the assessment.")
@click.option("--legacy", is_flag=True, help="Old single-label SPY/QQQ/VIX table.")
def regime(
    source: str | None,
    as_json: bool,
    as_of: str | None,
    config_path: str | None,
    events: tuple[str, ...],
    no_save: bool,
    legacy: bool,
):
    """Market regime per dimension: direction, structure, volatility, participation, liquidity, events.

    Pre-session, daily timeframe, Massive data (three requests). Describes conditions and gates playbook
    eligibility; never a trade signal. See docs/intents/market-regime.md.
    """
    if not legacy:
        _regime_dimensional(as_json, as_of, config_path, events, no_save)
        return
    _regime_legacy(source)


def _regime_dimensional(as_json: bool, as_of: str | None, config_path: str | None, events, no_save: bool) -> None:
    import datetime as dt
    import json

    from tradekit.regime import RegimeConfigError, assess, load_config
    from tradekit.regime import store as regime_store
    from tradekit.regime.sources import fetch_inputs

    try:
        cfg = load_config(config_path)
    except RegimeConfigError as e:
        Console(stderr=True).print(f"[red]{e}[/red]")
        raise SystemExit(2) from e
    day = dt.date.fromisoformat(as_of) if as_of else now_et().date()
    flags = []
    for ev in events:
        typ, _, label = ev.partition(":")
        flags.append({"type": typ.strip(), "label": label.strip() or typ.strip()})
    from tradekit.data.massive_rest import MassiveError

    try:
        inputs = fetch_inputs(day, cfg)
    except MassiveError as e:
        Console(stderr=True).print(f"[red]Regime inputs unavailable: {e}[/red]")
        raise SystemExit(3) from e
    a = assess(
        day,
        cfg,
        inputs.get("direction"),
        inputs.get("confirm"),
        inputs.get("grouped"),
        inputs.get("grouped_date"),
        events=flags,
        history=regime_store.history(day),
        provenance={
            "source": inputs["source"],
            "requests": inputs["requests"],
            "grouped_session": str(inputs.get("grouped_date")),
            "errors": inputs["errors"],
            "config_path": cfg["_path"],
        },
    )
    if not no_save:
        a["stored_at"] = str(regime_store.save(a))
    if as_json:
        click.echo(json.dumps(a, indent=2, default=str))
        return
    from rich.table import Table

    g = a["glance"]
    console.print(f"\n[bold]{g['headline']}[/bold]")
    console.print("  " + " · ".join(g["chips"]))
    console.print("  [green]✅ Trade:[/green] " + (" · ".join(g["trade"]) or "none"))
    console.print("  [yellow]⚠ Careful:[/yellow] " + (" · ".join(g["careful"]) or "none"))
    console.print("  [red]❌ Off:[/red] " + (" · ".join(g["off"]) or "none"))
    if g["provisional"]:
        console.print(
            "  [dim]Provisional: thresholds are experimental "
            "(approved for use, not yet validated against outcomes).[/dim]"
        )
    console.print()

    st = a["state"]
    t = Table(title=f"Evidence — {a['as_of']} (config {a['configuration_version']}, {a['configuration_status']})")
    t.add_column("Dimension", style="bold cyan")
    t.add_column("Read")
    t.add_column("Evidence")
    for dim in ("direction", "structure", "volatility", "participation"):
        evid = {k: v for k, v in a["evidence"][dim].items() if v is not None}
        t.add_row(dim, st[dim].upper(), ", ".join(f"{k}={v}" for k, v in evid.items()))
    t.add_row("liquidity", st["liquidity"].upper(), "no quote data in v1")
    t.add_row("events", ", ".join(e["label"] for e in st["event_flags"]) or "none supplied", "")
    t.add_row("data_quality", st["data_quality"].upper(), "; ".join(a["data_quality_reasons"]))
    console.print(t)
    tr = a["transition"]
    console.print(f"Transition: {tr['status']} · candidate {tr['candidate']} · confirmed {tr['confirmed']}")
    if a["conflicts"]:
        console.print(f"[yellow]Conflicts: {'; '.join(a['conflicts'])}[/yellow]")
    console.print("Model book: " + (", ".join(f"{m['id']} {m['name']}" for m in a["model_book"]) or "none"))
    for pb in a["playbooks"]:
        console.print(f"  {pb['playbook']}: {pb['decision']} ({'; '.join(pb['reasons'])})")
    if a["configuration_status"] != "validated":
        console.print("[yellow]Thresholds are EXPERIMENTAL (not calibrated); treat the read as provisional.[/yellow]")
    console.print(f"[dim]{a['note']} · Massive requests: {a['provenance']['requests']}[/dim]")


def _regime_legacy(source: str | None) -> None:
    """Old single-label summary: SPY/QQQ/VIX + sector breadth."""
    from rich.table import Table

    from tradekit.analysis.indicators import compute_all_indicators
    from tradekit.analysis.levels import find_support_resistance, get_nearest_levels

    provider = get_provider(source)

    # --- Index + VIX overview ---
    index_table = Table(title="Market Regime", show_lines=True, pad_edge=True)
    index_table.add_column("Symbol", style="bold cyan", width=6)
    index_table.add_column("Price", justify="right", width=10)
    index_table.add_column("Chg%", justify="right", width=8)
    index_table.add_column("vs SMA20", justify="right", width=9)
    index_table.add_column("vs SMA50", justify="right", width=9)
    index_table.add_column("vs SMA200", justify="right", width=9)
    index_table.add_column("RSI", justify="right", width=6)
    index_table.add_column("Label", width=12)

    for sym in ("SPY", "QQQ", "^VIX"):
        display = sym.replace("^", "")
        try:
            quote = provider.get_quote(sym)
            price = quote.get("price", 0)
            prev = quote.get("prev_close", 0)
            chg_pct = ((price - prev) / prev * 100) if prev else 0
            chg_style = "green" if chg_pct >= 0 else "red"

            df = provider.get_history(sym, period="1y")
            if df.empty:
                index_table.add_row(
                    display,
                    f"${price:.2f}",
                    f"[{chg_style}]{chg_pct:+.2f}%[/{chg_style}]",
                    "-",
                    "-",
                    "-",
                    "-",
                    "-",
                )
                continue

            df = compute_all_indicators(df)
            latest = df.iloc[-1]
            rsi = latest.get("rsi", 0)

            sma20 = latest.get("ema_20") or latest.get("sma_20", 0)
            sma50 = latest.get("sma_50", 0)
            sma200 = latest.get("sma_200", 0)

            def _vs(sma):
                if not sma:
                    return "-"
                d = (price - sma) / sma * 100
                s = "green" if d >= 0 else "red"
                return f"[{s}]{d:+.1f}%[/{s}]"

            # Label
            if display == "VIX":
                if price < 15:
                    label = "[green]Low[/green]"
                elif price < 20:
                    label = "[green]Normal[/green]"
                elif price < 25:
                    label = "[yellow]Elevated[/yellow]"
                elif price < 30:
                    label = "[red]High[/red]"
                else:
                    label = "[bold red]Extreme[/bold red]"
            else:
                if price > sma50 and price > sma200:
                    label = "[green]Uptrend[/green]"
                elif price > sma200:
                    label = "[yellow]Pullback[/yellow]"
                else:
                    label = "[red]Downtrend[/red]"

            rsi_style = "red" if rsi > 70 else "green" if rsi < 30 else "white"
            index_table.add_row(
                display,
                f"${price:.2f}",
                f"[{chg_style}]{chg_pct:+.2f}%[/{chg_style}]",
                _vs(sma20),
                _vs(sma50),
                _vs(sma200),
                f"[{rsi_style}]{rsi:.0f}[/{rsi_style}]",
                label,
            )
        except Exception as e:
            index_table.add_row(display, "-", "-", "-", "-", "-", "-", "[red]err[/red]")
            logger.warning("Failed to fetch %s: %s", sym, e)

    console.print(index_table)

    # --- SPY key levels ---
    try:
        spy_df = provider.get_history("SPY", period="3mo")
        if not spy_df.empty:
            sr = find_support_resistance(spy_df)
            spy_price = provider.get_quote("SPY").get("price", spy_df["close"].iloc[-1])
            nearest = get_nearest_levels(spy_price, sr, n=2)
            r_str = "  ".join(f"${r['level']:.2f}" for r in nearest.get("resistance", []))
            s_str = "  ".join(f"${s['level']:.2f}" for s in nearest.get("support", []))
            console.print(
                f"\n[bold]SPY Key Levels:[/bold]  [red]R: {r_str}[/red]  "
                f">  ${spy_price:.2f}  >  [green]S: {s_str}[/green]"
            )
    except Exception as e:
        logger.warning("Failed to compute SPY levels: %s", e)

    # --- Sector breadth ---
    sector_etfs = {
        "XLK": "Tech",
        "XLF": "Financials",
        "XLE": "Energy",
        "XLV": "Health",
        "XLI": "Industrials",
        "XLC": "Comms",
        "XLY": "Cons Disc",
        "XLP": "Cons Staples",
        "XLU": "Utilities",
        "XLRE": "Real Estate",
        "XLB": "Materials",
    }

    console.print("\n[bold]Sector Breadth:[/bold]")
    breadth_table = Table(show_lines=False, pad_edge=True)
    breadth_table.add_column("ETF", style="bold", width=5)
    breadth_table.add_column("Sector", width=12)
    breadth_table.add_column("Chg%", justify="right", width=8)

    green_count = 0
    sector_data = []
    for etf, name in sector_etfs.items():
        try:
            q = provider.get_quote(etf)
            price = q.get("price", 0)
            prev = q.get("prev_close", 0)
            chg = ((price - prev) / prev * 100) if prev else 0
            sector_data.append((etf, name, chg))
            if chg >= 0:
                green_count += 1
        except Exception:
            sector_data.append((etf, name, 0))

    sector_data.sort(key=lambda x: x[2], reverse=True)
    for etf, name, chg in sector_data:
        style = "green" if chg >= 0 else "red"
        breadth_table.add_row(etf, name, f"[{style}]{chg:+.2f}%[/{style}]")

    console.print(breadth_table)

    total = len(sector_etfs)
    pct_green = green_count / total * 100 if total else 0
    breadth_style = "green" if pct_green >= 60 else "yellow" if pct_green >= 40 else "red"
    console.print(f"\n  [{breadth_style}]Breadth: {green_count}/{total} green ({pct_green:.0f}%)[/{breadth_style}]")
    if sector_data:
        console.print(
            f"  [green]Strongest:[/green] {sector_data[0][0]} ({sector_data[0][1]}) {sector_data[0][2]:+.2f}%"
        )
        console.print(f"  [red]Weakest:[/red]   {sector_data[-1][0]} ({sector_data[-1][1]}) {sector_data[-1][2]:+.2f}%")
    console.print()


@cli.command()
@click.option(
    "--grade",
    required=True,
    type=click.Choice(["A+", "A", "B", "C", "D"], case_sensitive=False),
    help="Setup grade; sets the share of the daily stop at risk.",
)
@click.option("--daily-stop", type=float, required=True, help="Daily stop (max daily loss), in dollars.")
@click.option("--entry", type=float, required=True, help="Entry price.")
@click.option(
    "--stop", "stop_price", type=float, required=True, help="Structural stop price; its side sets the direction."
)
@click.option(
    "--strategy",
    type=click.Choice(["standard", "spencer", "rubberband", "fashionably-late"]),
    default="standard",
    show_default=True,
    help="Exit plan.",
)
@click.option("--vwap", type=float, default=None, help="VWAP (needed by the rubberband exit plan).")
@click.option("--max-risk", type=float, default=None, help="Cap risk per trade (e.g. a per-symbol 1R limit).")
@click.option("--atr", type=float, default=None, help="ATR at entry; enables the minimum-stop-distance check.")
@click.option("--min-stop-atr", type=float, default=1.5, show_default=True, help="Minimum stop distance in ATRs.")
@click.option("--checklist", type=click.IntRange(0, 6), default=0, help="Pre-trade checklist steps completed (0-6).")
@click.option("--json", "as_json", is_flag=True, help="Emit the plan as JSON.")
def size(grade, daily_stop, entry, stop_price, strategy, vwap, max_risk, atr, min_stop_atr, checklist, as_json):
    """Grade-based position size, targets and exit plan (ASET risk-tool rules).

    Risk = daily stop x grade allocation (A+ 80%, A 30%, B 15%, C 5%, D 0%),
    shares = risk / |entry - stop|. No math, no trade.
    """
    import json

    from tradekit.analysis.risk import PRE_TRADE_CHECKLIST, STRATEGIES, RiskError, clearance, plan_trade

    try:
        plan = plan_trade(
            grade,
            daily_stop,
            entry,
            stop_price,
            strategy=strategy,
            refs={"vwap": vwap} if vwap is not None else None,
            max_risk=max_risk,
            atr=atr,
            min_stop_atr=min_stop_atr if atr is not None else None,
        )
    except RiskError as e:
        raise click.UsageError(str(e)) from e

    status, message = clearance(plan, checklist)
    if as_json:
        click.echo(json.dumps({**plan.to_dict(), "clearance": {"status": status, "message": message}}, indent=2))
        return

    st = STRATEGIES[strategy]
    d = (plan.direction or "-").upper()
    console.print(f"\n[bold cyan]POSITION SIZE — grade {plan.grade} · {d} · {st.name}[/bold cyan]")
    console.print(f"  Allocation      {plan.allocation:.0%} of daily stop {daily_stop:,.2f}")
    console.print(f"  Risk budget     {plan.risk_budget:,.2f}" + ("  [yellow](capped)[/yellow]" if plan.capped else ""))
    console.print(f"  Distance        {plan.distance:,.2f} / share")
    console.print(f"  [bold]Shares          {plan.shares:,}[/bold]   (actual risk {plan.actual_risk:,.2f})")
    if plan.direction:
        console.print(f"  Target 1R       {plan.target_1r:,.2f}   (+{plan.shares * plan.distance:,.0f})")
        console.print(f"  Target 2R       {plan.target_2r:,.2f}   (+{plan.shares * 2 * plan.distance:,.0f})")
    if plan.tranches:
        console.print(f"\n  [bold]Exit plan[/bold] — {st.rule}")
        console.print(f"  {'Tranche':<20}{'Share':>7}{'R':>7}{'Price':>11}{'Shares':>8}{'P&L':>10}")
        for t in plan.tranches:
            console.print(
                f"  T{t.index} {t.label:<17}{t.pct:>6.0f}%{t.r:>7.2f}{t.price:>11,.2f}{t.shares:>8,}{t.pnl:>+10,.0f}"
            )
        console.print("\n  [bold]Scenarios[/bold] (rest stopped at the original stop)")
        for s in plan.scenarios:
            style = "green" if s.pnl > 0.5 else ("red" if s.pnl < -0.5 else "dim")
            console.print(f"  {s.name:<24}[{style}]{s.pnl:>+10,.0f}  {s.r:>+6.2f}R[/{style}]")
    console.print("\n  [bold]Checks[/bold]")
    for k, ok in plan.checks.items():
        console.print(f"  {'[green]✓' if ok else '[red]✗'}[/] {k.replace('_', ' ')}")
    for w in plan.warnings:
        console.print(f"  [yellow]! {w}[/yellow]")
    console.print(f"\n  [bold]Checklist {checklist}/{len(PRE_TRADE_CHECKLIST)}[/bold]")
    for i, step in enumerate(PRE_TRADE_CHECKLIST, 1):
        console.print(f"  {'[green]✓' if i <= checklist else '[dim]·'}[/] {i:02d} {step}")
    color = {"READY": "green", "NO TRADE": "red"}.get(status, "yellow")
    console.print(f"\n  [bold {color}]{status}[/bold {color}] — {message}\n")


@cli.command()
@click.argument("ticker")
@click.option(
    "--stop", "stop_price", type=float, required=True, help="Invalidation (stop) price; its side sets long or short."
)
@click.option("--risk", type=float, required=True, help="Planned risk for the carry (the trade's 1R), in dollars.")
@click.option("--shares", type=click.IntRange(min=0), default=None, help="Position to carry. Omit to get a carry size.")
@click.option(
    "--sessions",
    type=click.FloatRange(min=0, min_open=True),
    default=1.0,
    show_default=True,
    help="Trading sessions held past the close (a weekend counts as one).",
)
@click.option(
    "--gap-sigmas",
    type=click.FloatRange(min=0),
    default=2.0,
    show_default=True,
    help="How far, in standard deviations, the next open may land against you.",
)
@click.option("--price", type=float, default=None, help="Price; skips IB Gateway when given with --iv.")
@click.option("--iv", type=float, default=None, help="Implied volatility, annualized (0.30 = 30%).")
@click.option("--hv", type=float, default=None, help="Historical volatility, annualized; enables the event check.")
@click.option("--json", "as_json", is_flag=True, help="Emit the check as JSON.")
def overnight(ticker, stop_price, risk, shares, sessions, gap_sigmas, price, iv, hv, as_json):
    """Overnight-risk check before carrying a position past the close.

    A stop bounds an intraday loss, but the next session can open straight past it.
    The options market prices that move: 1σ = price × IV × √(sessions ÷ 252). The
    carry is sized so that an open GAP-SIGMAS σ against you stays inside --risk:
    shares = risk ÷ max(stop distance, GAP-SIGMAS × σ).

    Price, IV and HV come from IB Gateway (IBKR_HOST, IBKR_PORT; tradekit-cli[ibkr])
    unless --price and --iv are both given. For a short, the same snapshot supplies the
    next ex-dividend date and the borrow status; without it they are reported as not checked.
    """
    import json

    from tradekit.analysis.overnight import BorrowInfo, DividendInfo, OvernightError, check_carry

    ticker = ticker.upper()
    source = "given"
    dividend = borrow = None
    if price is None or iv is None:
        from tradekit.data.ibkr import IBKRSnapshotError, fetch_vol_snapshot

        try:
            snap = fetch_vol_snapshot(ticker)
        except IBKRSnapshotError as e:
            raise click.ClickException(str(e)) from e
        price = price if price is not None else snap.price
        iv = iv if iv is not None else snap.iv
        hv = hv if hv is not None else snap.hv
        source = f"IB Gateway ({snap.freshness})"
        if snap.dividends_known:
            dividend = DividendInfo(snap.ex_dividend_date, snap.dividend_amount)
        if snap.shortable is not None:
            borrow = BorrowInfo(snap.shortable, snap.shortable_shares)

    try:
        result = check_carry(
            ticker,
            price,
            stop_price,
            risk,
            iv,
            hv=hv,
            shares=shares,
            sessions=sessions,
            gap_sigmas=gap_sigmas,
            as_of=now_et().date(),
            dividend=dividend,
            borrow=borrow,
        )
    except OvernightError as e:
        raise click.UsageError(str(e)) from e

    if as_json:
        click.echo(json.dumps({**result.to_dict(), "source": source}, indent=2))
        return

    # Plain click.echo, as in `earnings`: rich would colour the digits and could wrap numbers apart.
    r = result
    hv_part = f" | HV {r.hv:.1%} (IV/HV {r.iv_hv_ratio:.2f})" if r.hv else " | HV n/a"
    session_word = "session" if r.sessions == 1 else "sessions"
    click.echo(f"{r.symbol} overnight check — {r.direction.upper()}, {r.sessions:g} {session_word} — data: {source}")
    click.echo(f"  Price {r.price:,.2f} | stop {r.stop:,.2f} ({r.stop_distance:,.2f} away) | IV {r.iv:.1%}{hv_part}")
    click.echo(
        f"  Expected move 1σ {r.one_sigma:,.2f} ({r.one_sigma / r.price:.2%}) · {r.gap_sigmas:g}σ gap {r.gap_move:,.2f}"
    )
    click.echo(
        f"  Loss per share on a gap: {r.loss_per_share:,.2f}"
        f" → carry size {r.carry_shares:,} shares for {r.risk:,.2f} risk"
    )
    if r.shares is not None:
        click.echo(f"  Position {r.shares:,} shares → a {r.gap_sigmas:g}σ gap costs {r.gap_loss:,.2f}")
    if r.direction == "short":
        hold = f"hold through {r.hold_end.isoformat()}" if r.hold_end else "hold window n/a"
        if not r.dividend_checked:
            div = "ex-dividend not checked"
        elif r.ex_dividend_date is None:
            div = "no dividend scheduled"
        else:
            where = "INSIDE the hold" if r.dividend_in_hold else "outside the hold"
            amount = f"{r.dividend_per_share:.4g}/share" if r.dividend_per_share is not None else "amount n/a"
            div = f"next ex-dividend {r.ex_dividend_date.isoformat()} ({amount}), {where}"
        avail = f", {r.shares_available:,} shares available" if r.shares_available is not None else ""
        borrow_text = f"borrow {r.borrow_status}{avail}" if r.borrow_status else "borrow not checked"
        click.echo(f"  Short side ({hold}): {div}; {borrow_text}")
    for w in r.warnings:
        click.echo(f"  ! {w}")
    verdicts = {
        "CARRY": "the position fits its risk even if it gaps",
        "REDUCE": f"cut to {r.carry_shares:,} shares before the close",
        "NO CARRY": "not one share fits the risk on a gap: close it",
        "SIZE": f"carry at most {r.carry_shares:,} shares",
    }
    click.echo(f"  {r.verdict} — {verdicts[r.verdict]}")


@cli.command()
@click.argument("tickers", nargs=-1, required=True)
@click.option(
    "--direction",
    type=click.Choice(["long", "short"], case_sensitive=False),
    default="long",
    help="Intended trade direction the signals are tested against.",
)
@click.option(
    "--sector",
    default=None,
    help="Override the sector key: one of the COMP_MAP sectors (memory, semis, china, crypto).",
)
@source_option
def comps(tickers, direction: str, sector: str | None, source: str | None):
    """Sector & overnight comps — Asia prices US chips six hours early.

    Builds the five-signal premarket table per ticker (overnight comps,
    sector ETF, inverse-ETF tell, index skew) and applies the rule:
    3+ signals against the intended direction => counter-trend, reclaim
    trigger required. Born from the 2026-08-24 MU review.
    """
    from rich.table import Table

    from tradekit.analysis.comps import COMP_MAP, build_comps_report, comps_symbols
    from tradekit.data.batch import fetch_each

    # Checked against the comp map itself, so a sector added there is accepted here too.
    if sector is not None and sector.lower() not in COMP_MAP:
        raise click.BadParameter(
            f"{sector!r} is not a sector; choose from {', '.join(sorted(COMP_MAP))}", param_hint="--sector"
        )
    provider = get_provider(source)
    direction = direction.lower()
    # Fetched here and passed in: analysis does no I/O (#49). Shared across tickers, so
    # QQQ and SPY are fetched once per command, not once per ticker.
    quotes: dict[str, dict] = {}
    premarket: dict[str, dict] = {}

    for ticker in tickers:
        needed = comps_symbols(ticker, sector)
        report = None
        if needed is not None:
            quote_symbols, premarket_symbols = needed
            fetch_each(provider.get_quote, quote_symbols, into=quotes)
            fetch_each(provider.get_premarket, premarket_symbols, into=premarket)
            report = build_comps_report(ticker, quotes, premarket, sector=sector)
        if report is None:
            console.print(
                f"[yellow]{ticker.upper()}: no sector mapping — add it to "
                f"TICKER_SECTOR in analysis/comps.py or pass --sector[/yellow]"
            )
            continue

        table = Table(
            title=f"{report.ticker} — {report.sector_label} sector & overnight comps",
            show_lines=True,
            pad_edge=True,
        )
        table.add_column("Signal", style="bold cyan")
        table.add_column("Move", justify="right", width=9)
        table.add_column("Read", width=9)
        table.add_column("Detail")

        for sig in report.signals:
            detail = f"{sig.detail} · {sig.note}" if sig.note else sig.detail
            if sig.move_pct is None:
                move, read = "-", "[dim]n/a[/dim]"
            elif sig.stale:
                move, read = f"[dim]{sig.move_pct:+.2f}%[/dim]", "[yellow]stale[/yellow]"
            else:
                style = "red" if sig.bearish else "green" if sig.bearish is False else "white"
                move = f"[{style}]{sig.move_pct:+.2f}%[/{style}]"
                read = (
                    "[red]bearish[/red]"
                    if sig.bearish
                    else "[green]bullish[/green]"
                    if sig.bearish is False
                    else "neutral"
                )
            table.add_row(sig.name, move, read, detail)

        console.print(table)
        verdict = report.verdict(direction)
        style = (
            "red"
            if verdict.startswith("COUNTER")
            else "yellow"
            if verdict.startswith(("CAUTION", "NO READ")) or "COUNTER-TREND" in verdict
            else "green"
        )
        console.print(f"  [{style}]{verdict}[/{style}]")
        console.print(
            "  [dim]Manual check: is the ticker in this morning's Barron's/DJ "
            "premarket movers column — and on which side?[/dim]\n"
        )


@cli.command("second-day")
@click.option("--min-change", type=float, default=5.0, help="Minimum yesterday move %.")
@click.option("--min-vol-ratio", type=float, default=1.5, help="Minimum volume ratio vs avg.")
@source_option
def second_day(min_change: float, min_vol_ratio: float, source: str | None):
    """Find 2nd-day play candidates from yesterday's big movers."""
    import pandas as pd
    from rich.table import Table

    from tradekit.screener.premarket import scan_previous_movers

    provider = get_provider(source)

    console.print("[bold]Scanning for 2nd-day play candidates...[/bold]")
    df = scan_previous_movers(
        provider=provider,
        min_change_pct=min_change,
        min_volume_ratio=min_vol_ratio,
    )

    if df.empty:
        console.print("[yellow]No 2nd-day candidates found. Try lowering --min-change or --min-vol-ratio.[/yellow]")
        return

    table = Table(title="2nd Day Play Candidates", show_lines=False, pad_edge=True)
    table.add_column("#", style="dim", width=3)
    table.add_column("Ticker", style="bold cyan", width=8)
    table.add_column("Name", width=18, no_wrap=True)
    table.add_column("Price", justify="right", width=8)
    table.add_column("Prev Chg%", justify="right", width=10)
    table.add_column("Vol Ratio", justify="right", width=10)
    table.add_column("Pre-Mkt", justify="right", width=8)
    table.add_column("Pre Gap%", justify="right", width=9)

    for i, row in df.iterrows():
        chg = row["prev_change_pct"]
        chg_style = "green" if chg > 0 else "red"
        pre_gap = row.get("pre_gap_pct")
        no_gap = pd.isna(pre_gap)  # None or NaN: no premarket, shown as n/a (#51)
        pre_style = "white" if no_gap else "green" if pre_gap > 0 else "red" if pre_gap < 0 else "white"

        vol_ratio = row.get("volume_ratio", 0)
        vol_style = "bold green" if vol_ratio >= 3 else "green" if vol_ratio >= 2 else "yellow"

        pre_price = row.get("pre_price")
        pre_str = "-" if pd.isna(pre_price) or not pre_price else f"${pre_price:.2f}"

        table.add_row(
            str(int(i) + 1),
            row["ticker"],
            str(row.get("name", ""))[:18],
            f"${row['price']:.2f}",
            f"[{chg_style}]{chg:+.1f}%[/{chg_style}]",
            f"[{vol_style}]{vol_ratio:.1f}x[/{vol_style}]",
            pre_str,
            "[dim]n/a[/dim]" if no_gap else f"[{pre_style}]{pre_gap:+.1f}%[/{pre_style}]",
        )

    console.print(table)
    tickers = df["ticker"].tolist()
    console.print(f"\n[dim]Tickers: {', '.join(tickers)}[/dim]")
    console.print()


@cli.command()
@click.option("--limit", default=25, help="Max headlines to show.")
@click.option(
    "--sentiment",
    type=click.Choice(["all", "bullish", "bearish", "neutral"], case_sensitive=False),
    default="all",
    help="Filter by sentiment.",
)
@click.option("--ticker", default=None, help="Filter by ticker symbol.")
@click.option("--save", "save_flag", is_flag=True, help="Save news to Trade_Review day directory.")
def news(limit: int, sentiment: str, ticker: str | None, save_flag: bool):
    """Show market news with sentiment from Finviz Elite."""
    from rich.table import Table

    from tradekit.data.finviz import FinvizProvider, save_news

    settings = get_settings()
    provider = FinvizProvider()
    items = provider.get_market_news(api_key=settings.data.finviz_api_key)

    if not items:
        console.print("[yellow]No news items returned. Check FINVIZ_API_KEY.[/yellow]")
        return

    if save_flag:
        saved_path = save_news(items)
        console.print(f"[green]News saved: {saved_path}[/green]")

    # Filter by sentiment
    sentiment_map = {"bullish": "BULL", "bearish": "BEAR", "neutral": "NEUT"}
    if sentiment != "all":
        target = sentiment_map[sentiment.lower()]
        items = [i for i in items if i["sentiment"] == target]

    # Filter by ticker
    if ticker:
        ticker_upper = ticker.upper()
        items = [i for i in items if ticker_upper in i["tickers"]]

    items = items[:limit]

    if not items:
        console.print("[yellow]No news items match filters.[/yellow]")
        return

    table = Table(title="Market Pulse News", show_lines=False, pad_edge=True)
    table.add_column("Time", style="dim", width=14)
    table.add_column("Sent", width=4)
    table.add_column("Tickers", style="cyan", width=14)
    table.add_column("Headline", width=60, no_wrap=True)
    table.add_column("Source", style="dim", width=12)

    for item in items:
        sent = item["sentiment"]
        if sent == "BULL":
            sent_style = "[bold green]BULL[/bold green]"
        elif sent == "BEAR":
            sent_style = "[bold red]BEAR[/bold red]"
        else:
            sent_style = "[dim]NEUT[/dim]"

        tickers_str = ", ".join(item["tickers"][:4])
        headline = item["headline"][:60]

        table.add_row(
            item["timestamp"],
            sent_style,
            tickers_str,
            headline,
            item["source"][:12],
        )

    console.print(table)
    console.print(f"[dim]{len(items)} items shown[/dim]")


@cli.command()
@click.option("--preset", default="premarket_gap", help="Screener preset.")
@click.option("--top-n", default=5, help="Number of top picks to analyze in detail.")
@source_option
def morning(preset: str, top_n: int, source: str | None):
    """Full morning pre-market workflow: scan + analyze top picks."""
    from tradekit.analysis.indicators import compute_all_indicators
    from tradekit.analysis.levels import find_support_resistance, get_nearest_levels
    from tradekit.analysis.scoring import compute_composite_score
    from tradekit.analysis.volume import add_volume_indicators
    from tradekit.reports.terminal import print_analysis, print_scan_results
    from tradekit.screener.premarket import scan_premarket

    settings = get_settings()
    presets = settings.load_indicator_presets()
    provider = get_provider(source)

    # Step 1: Scan
    console.print("[bold]Step 1: Pre-Market Scan[/bold]")
    scan_df = scan_premarket(settings=settings, preset=preset, provider=provider)
    print_scan_results(scan_df)

    if scan_df.empty:
        console.print("[yellow]No candidates found. Check back closer to market open.[/yellow]")
        return

    # Step 2: Analyze top picks
    tickers = scan_df["ticker"].tolist()[:top_n]
    console.print(f"\n[bold]Step 2: Analyzing Top {len(tickers)} Picks[/bold]")

    for ticker in tickers:
        try:
            quote = provider.get_quote(ticker)
            df = provider.get_history(ticker, period="3mo")
            if df.empty:
                console.print(f"[yellow]  Skipping {ticker} — no data[/yellow]")
                continue

            df = compute_all_indicators(df, presets=presets)
            df = add_volume_indicators(df)
            latest = df.iloc[-1]
            score = compute_composite_score(latest, presets.get("scoring_weights"))

            sr = find_support_resistance(df)
            price = quote.get("price", latest.get("close", 0))
            nearest = get_nearest_levels(price, sr)

            print_analysis(ticker, score, nearest, quote)
        except Exception as e:
            console.print(f"[red]  Error analyzing {ticker}: {e}[/red]")

    console.print("[bold green]Morning workflow complete.[/bold green]")


@cli.command()
@click.option("--preset", default="premarket_gap", help="Screener preset.")
@click.option("--output-dir", default=None, help="Report output directory.")
@source_option
def report(preset: str, output_dir: str | None, source: str | None):
    """Generate and save a daily report."""
    from pathlib import Path

    from tradekit.reports.markdown import generate_daily_report, save_report
    from tradekit.screener.premarket import scan_premarket
    from tradekit.screener.ranking import rank_candidates

    settings = get_settings()
    provider = get_provider(source)

    console.print("[bold]Generating daily report...[/bold]")

    scan_df = scan_premarket(settings=settings, preset=preset, provider=provider)

    ranked_df = None
    if not scan_df.empty:
        tickers = scan_df["ticker"].tolist()[:10]
        console.print(f"  Ranking top {len(tickers)} candidates...")
        presets = settings.load_indicator_presets()
        ranked_df = rank_candidates(
            tickers,
            weights=presets.get("scoring_weights"),
            indicator_presets=presets,
            provider=provider,
        )

    content = generate_daily_report(scan_df, ranked_df)
    out_dir = Path(output_dir) if output_dir else None
    path = save_report(content, output_dir=out_dir)

    console.print(f"[green]Report saved: {path}[/green]")
    console.print(content)


def _collect_regime_data(provider) -> dict:
    """Collect market regime data as a structured dict for reuse."""
    from tradekit.analysis.indicators import compute_all_indicators
    from tradekit.analysis.levels import find_support_resistance, get_nearest_levels

    indices = []
    for sym in ("SPY", "QQQ", "^VIX"):
        display = sym.replace("^", "")
        try:
            quote = provider.get_quote(sym)
            price = quote.get("price", 0)
            prev = quote.get("prev_close", 0)
            chg_pct = ((price - prev) / prev * 100) if prev else 0

            df = provider.get_history(sym, period="1y")
            rsi = 0.0
            sma50 = sma200 = 0.0
            label = "N/A"
            if not df.empty:
                df = compute_all_indicators(df)
                latest = df.iloc[-1]
                rsi = latest.get("rsi", 0)
                sma50 = latest.get("sma_50", 0)
                sma200 = latest.get("sma_200", 0)

                if display == "VIX":
                    if price < 15:
                        label = "Low"
                    elif price < 20:
                        label = "Normal"
                    elif price < 25:
                        label = "Elevated"
                    elif price < 30:
                        label = "High"
                    else:
                        label = "Extreme"
                else:
                    if price > sma50 and price > sma200:
                        label = "Uptrend"
                    elif price > sma200:
                        label = "Pullback"
                    else:
                        label = "Downtrend"

            indices.append(
                {
                    "symbol": display,
                    "price": price,
                    "change_pct": round(chg_pct, 2),
                    "rsi": round(rsi, 1),
                    "label": label,
                }
            )
        except Exception as e:
            logger.warning("Failed to fetch %s: %s", sym, e)
            indices.append(
                {
                    "symbol": display,
                    "price": 0,
                    "change_pct": 0,
                    "rsi": 0,
                    "label": "Error",
                }
            )

    # SPY key levels
    spy_levels = {"resistance": [], "support": []}
    try:
        spy_df = provider.get_history("SPY", period="3mo")
        if not spy_df.empty:
            sr = find_support_resistance(spy_df)
            spy_price = provider.get_quote("SPY").get("price", spy_df["close"].iloc[-1])
            spy_levels = get_nearest_levels(spy_price, sr, n=3)
    except Exception as e:
        logger.warning("Failed to compute SPY levels: %s", e)

    # Sector breadth
    sector_etfs = {
        "XLK": "Tech",
        "XLF": "Financials",
        "XLE": "Energy",
        "XLV": "Health",
        "XLI": "Industrials",
        "XLC": "Comms",
        "XLY": "Cons Disc",
        "XLP": "Cons Staples",
        "XLU": "Utilities",
        "XLRE": "Real Estate",
        "XLB": "Materials",
    }
    green_count = 0
    sector_data = []
    for etf, name in sector_etfs.items():
        try:
            q = provider.get_quote(etf)
            price = q.get("price", 0)
            prev = q.get("prev_close", 0)
            chg = ((price - prev) / prev * 100) if prev else 0
            sector_data.append((etf, name, chg))
            if chg >= 0:
                green_count += 1
        except Exception:
            sector_data.append((etf, name, 0.0))

    sector_data.sort(key=lambda x: x[2], reverse=True)
    total = len(sector_etfs)
    pct_green = green_count / total * 100 if total else 0

    # Energy futures
    energy_futures_map = {
        "BZ=F": "Brent Crude",
        "CL=F": "WTI Crude",
        "NG=F": "Natural Gas",
    }
    energy_futures = []
    for sym, name in energy_futures_map.items():
        try:
            q = provider.get_quote(sym)
            price = q.get("price", 0)
            prev = q.get("prev_close", 0)
            chg_pct = ((price - prev) / prev * 100) if prev else 0

            df = provider.get_history(sym, period="3mo")
            rsi = 0.0
            label = "N/A"
            if not df.empty:
                df = compute_all_indicators(df)
                latest = df.iloc[-1]
                rsi = latest.get("rsi", 0)
                sma50 = latest.get("sma_50", 0)
                sma200 = latest.get("sma_200", 0)
                if price > sma50 and price > sma200:
                    label = "Uptrend"
                elif price > sma200:
                    label = "Pullback"
                else:
                    label = "Downtrend"

            energy_futures.append(
                {
                    "symbol": name,
                    "price": price,
                    "change_pct": round(chg_pct, 2),
                    "rsi": round(rsi, 1),
                    "label": label,
                }
            )
        except Exception as e:
            logger.warning("Failed to fetch %s: %s", sym, e)
            energy_futures.append(
                {
                    "symbol": name,
                    "price": 0,
                    "change_pct": 0,
                    "rsi": 0,
                    "label": "Error",
                }
            )

    return {
        "indices": indices,
        "spy_levels": spy_levels,
        "energy_futures": energy_futures,
        "sector_breadth": {
            "green": green_count,
            "total": total,
            "pct_green": round(pct_green, 0),
            "strongest": sector_data[0] if sector_data else None,
            "weakest": sector_data[-1] if sector_data else None,
            "sectors": sector_data,
        },
    }


def _build_news_rows(
    news_items: list[dict],
    provider,
    top_n: int = 4,
    yt_context: dict | None = None,
) -> list[dict]:
    """Convert Finviz news items into game plan table rows, ranked by avg volume.

    Only the top_n tickers by average daily volume are included.
    StockedUp context (yt_context) enriches notes when a ticker is mentioned in the video.
    """
    from tradekit.analysis.levels import find_support_resistance, get_nearest_levels

    yt_ticker_notes = (yt_context or {}).get("ticker_notes", {})

    # Group headlines by ticker (skip futures symbols like @PL, @DY)
    ticker_news: dict[str, list[str]] = {}
    ticker_sentiment: dict[str, str] = {}
    for item in news_items:
        for t in item.get("tickers", []):
            if t.startswith("@") or len(t) > 5:
                continue
            ticker_news.setdefault(t, []).append(item.get("headline", ""))
            sent = item.get("sentiment", "NEUT")
            if sent != "NEUT" or t not in ticker_sentiment:
                ticker_sentiment[t] = sent

    # Fetch avg volume for each ticker, filter out OTC/untradable, then rank
    min_price = 5.0
    min_avg_vol = 500_000
    ticker_vol: list[tuple[str, int]] = []
    for ticker in ticker_news:
        try:
            quote = provider.get_quote(ticker)
            price = quote.get("price", 0) or 0
            avg_vol = quote.get("avg_volume", 0) or 0
            if price < min_price or avg_vol < min_avg_vol:
                continue
            ticker_vol.append((ticker, avg_vol))
        except Exception:
            pass

    ticker_vol.sort(key=lambda x: x[1], reverse=True)
    top_tickers = [t for t, _ in ticker_vol[:top_n]]

    # Build rows for the top tickers, enriched with levels
    rows = []
    for ticker in top_tickers:
        headlines = ticker_news[ticker]
        support_str = ""
        resistance_str = ""
        try:
            df = provider.get_history(ticker, period="3mo")
            if not df.empty:
                sr = find_support_resistance(df)
                quote = provider.get_quote(ticker)
                price = quote.get("price", df["close"].iloc[-1])
                nearest = get_nearest_levels(price, sr, n=3)
                support_str = ", ".join(f"{s['level']:.2f}" for s in nearest.get("support", []))
                resistance_str = ", ".join(f"{r['level']:.2f}" for r in nearest.get("resistance", []))
        except Exception as e:
            logger.warning("Failed levels for %s: %s", ticker, e)

        # Combine Finviz headline with StockedUp insight if available
        note = headlines[0][:80] if headlines else ""
        yt_note = yt_ticker_notes.get(ticker, "")
        if yt_note:
            note = f"{note} | StockedUp: {yt_note}"

        rows.append(
            {
                "ticker": ticker,
                "support": support_str,
                "resistance": resistance_str,
                "inflexion": "",
                "notes": note,
                "bias": ticker_sentiment.get(ticker, "NEUT"),
                "setup": "",
                "trading_plan": "",
            }
        )

    return rows


def _build_second_day_rows(
    second_day_df,
    provider,
    yt_context: dict | None = None,
) -> list[dict]:
    """Convert second-day DataFrame into game plan table rows with levels."""
    import pandas as pd

    from tradekit.analysis.levels import find_support_resistance, get_nearest_levels

    yt_ticker_notes = (yt_context or {}).get("ticker_notes", {})

    if second_day_df is None or second_day_df.empty:
        return []

    rows = []
    for _, row in second_day_df.iterrows():
        ticker = row["ticker"]
        support_str = ""
        resistance_str = ""
        try:
            df = provider.get_history(ticker, period="3mo")
            if not df.empty:
                sr = find_support_resistance(df)
                price = row.get("price", df["close"].iloc[-1])
                nearest = get_nearest_levels(price, sr, n=3)
                support_str = ", ".join(f"{s['level']:.2f}" for s in nearest.get("support", []))
                resistance_str = ", ".join(f"{r['level']:.2f}" for r in nearest.get("resistance", []))
        except Exception as e:
            logger.warning("Failed levels for %s: %s", ticker, e)

        chg = row.get("prev_change_pct", 0)
        pre_gap = row.get("pre_gap_pct")
        notes_parts = []
        if chg:
            notes_parts.append(f"prev {chg:+.1f}%")
        vol_ratio = row.get("volume_ratio", 0)
        if vol_ratio:
            notes_parts.append(f"vol {vol_ratio:.1f}x")
        if pd.isna(pre_gap):
            notes_parts.append("pre-mkt n/a")
        elif pre_gap:
            notes_parts.append(f"pre-mkt {pre_gap:+.1f}%")

        yt_note = yt_ticker_notes.get(ticker, "")
        if yt_note:
            notes_parts.append(f"StockedUp: {yt_note}")

        # No premarket (None, or NaN in a numeric column) means no confirmation: NEUT, as a 0 gap was (#51).
        has_gap = not pd.isna(pre_gap)
        bias = (
            "BULL" if has_gap and chg > 0 and pre_gap > 0 else "BEAR" if has_gap and chg < 0 and pre_gap < 0 else "NEUT"
        )

        rows.append(
            {
                "ticker": ticker,
                "support": support_str,
                "resistance": resistance_str,
                "inflexion": "",
                "notes": ", ".join(notes_parts),
                "bias": bias,
                "setup": "",
                "trading_plan": "",
            }
        )

    return rows


_STOCKED_UP_CHANNEL = "https://www.youtube.com/channel/UC-m6zNItyoDk5lSykDlhE4Q"
_FABRIC_MODEL = "us.amazon.nova-lite-v1:0"
_FABRIC_VENDOR = "Bedrock"


def _fetch_stocked_up_context() -> dict:
    """Fetch latest StockedUp video via yt-dlp + fabric extract_wisdom.

    Returns dict with:
        summary: str — market summary from the video
        ticker_notes: dict[str, str] — ticker -> relevant insight from the video
    Returns empty dict on failure.
    """
    import re
    import shutil
    import subprocess

    yt_dlp = shutil.which("yt-dlp")
    fabric = shutil.which("fabric")
    if not yt_dlp or not fabric:
        logger.warning("yt-dlp or fabric not found in PATH — skipping StockedUp")
        return {}

    # Get latest video URL
    try:
        result = subprocess.run(
            [
                yt_dlp,
                "--flat-playlist",
                "--print",
                "%(url)s\t%(title)s",
                "--playlist-items",
                "1",
                f"{_STOCKED_UP_CHANNEL}/videos",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0 or not result.stdout.strip():
            logger.warning("yt-dlp failed to get latest video: %s", result.stderr[:200])
            return {}

        line = result.stdout.strip().split("\n")[0]
        parts = line.split("\t", 1)
        video_url = parts[0]
        video_title = parts[1] if len(parts) > 1 else "StockedUp Latest"
    except Exception as e:
        logger.warning("Failed to get StockedUp video: %s", e)
        return {}

    # Run fabric extract_wisdom on the video
    try:
        logger.debug(
            "Running: %s -y %s -p extract_wisdom -m %s -V %s",
            fabric,
            video_url,
            _FABRIC_MODEL,
            _FABRIC_VENDOR,
        )
        result = subprocess.run(
            [
                fabric,
                "-y",
                video_url,
                "-p",
                "extract_wisdom",
                "-m",
                _FABRIC_MODEL,
                "-V",
                _FABRIC_VENDOR,
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        logger.debug(
            "fabric rc=%d stdout_len=%d stderr_len=%d",
            result.returncode,
            len(result.stdout),
            len(result.stderr),
        )
        if not result.stdout.strip():
            logger.warning("fabric returned no output: %s", result.stderr[:300])
            return {}

        output = result.stdout.strip()
    except Exception as e:
        logger.warning("fabric extract_wisdom failed: %s", e)
        return {}

    # Parse fabric output into sections
    sections: dict[str, str] = {}
    current_section = ""
    current_content: list[str] = []

    for fline in output.split("\n"):
        if re.match(r"^#{1,4}\s+\S", fline):
            if current_section and current_content:
                sections[current_section] = "\n".join(current_content).strip()
            current_section = fline.lstrip("#").strip().rstrip(":")
            current_content = []
        else:
            current_content.append(fline)

    if current_section and current_content:
        sections[current_section] = "\n".join(current_content).strip()

    # Extract summary for Big Picture
    summary = sections.get("SUMMARY", "")
    if video_title:
        summary = f"[StockedUp: {video_title}] {summary}"

    # Extract ticker mentions from REFERENCES, IDEAS, FACTS, RECOMMENDATIONS
    # Match 1-5 char uppercase words that look like tickers
    ticker_pattern = re.compile(r"\b([A-Z]{1,5})\b")
    # Common words to exclude
    _NOT_TICKERS = {
        "THE",
        "AND",
        "FOR",
        "ARE",
        "BUT",
        "NOT",
        "YOU",
        "ALL",
        "CAN",
        "HAS",
        "HER",
        "WAS",
        "ONE",
        "OUR",
        "OUT",
        "DAY",
        "GET",
        "HIS",
        "HOW",
        "ITS",
        "MAY",
        "NEW",
        "NOW",
        "OLD",
        "SEE",
        "WAY",
        "WHO",
        "DID",
        "LET",
        "SAY",
        "SHE",
        "TOO",
        "USE",
        "WITH",
        "THAT",
        "THIS",
        "FROM",
        "THEY",
        "BEEN",
        "HAVE",
        "MANY",
        "SOME",
        "THEM",
        "THAN",
        "EACH",
        "MAKE",
        "LIKE",
        "LONG",
        "LOOK",
        "MUCH",
        "THEN",
        "WHAT",
        "WHEN",
        "WILL",
        "MORE",
        "ALSO",
        "BACK",
        "BEEN",
        "CALL",
        "COME",
        "ONLY",
        "OVER",
        "SUCH",
        "TAKE",
        "YEAR",
        "YOUR",
        "HIGH",
        "LOW",
        "BUY",
        "SELL",
        "PUT",
        "ETF",
        "IPO",
        "CEO",
        "GDP",
        "FED",
        "SEC",
        "LNG",
        "ATH",
        "ATR",
        "RSI",
        "EPS",
        "P&L",
        "SUMMARY",
        "IDEAS",
        "FACTS",
        "QUOTES",
        "HABITS",
        "REFERENCES",
        "RECOMMENDATIONS",
        "INSIGHTS",
    }

    ticker_notes: dict[str, str] = {}
    for section_name in ("REFERENCES", "IDEAS", "FACTS", "RECOMMENDATIONS"):
        content = sections.get(section_name, "")
        for bullet_line in content.split("\n"):
            bullet_line = bullet_line.strip()
            if not bullet_line:
                continue
            found_tickers = [t for t in ticker_pattern.findall(bullet_line) if t not in _NOT_TICKERS and len(t) >= 2]
            for t in found_tickers:
                # Keep the first mention as the note
                if t not in ticker_notes:
                    # Clean the bullet prefix
                    note = re.sub(r"^[-•*\d.)\s]+", "", bullet_line).strip()
                    ticker_notes[t] = note[:80]

    return {"summary": summary, "ticker_notes": ticker_notes}


@cli.command()
@click.option("--no-open", is_flag=True, help="Don't auto-open HTML in browser.")
@click.option("--no-youtube", is_flag=True, help="Skip StockedUp YouTube integration.")
@source_option
def gameplan(no_open: bool, no_youtube: bool, source: str | None):
    """Generate an SMB-style HTML game plan dashboard."""
    import webbrowser

    from tradekit.data.finviz import FinvizProvider, load_news, save_news
    from tradekit.reports.html import generate_gameplan_html, save_gameplan_html
    from tradekit.screener.premarket import scan_premarket, scan_previous_movers

    settings = get_settings()
    provider = get_provider(source)
    today = now_et().date()
    yesterday = previous_session(today)

    # --- Step 1: Regime ---
    console.print("[bold]Step 1/7: Market Regime[/bold]")
    regime_data = _collect_regime_data(provider)
    console.print("  [green]Done[/green]")

    # --- Step 2: News ---
    console.print("[bold]Step 2/7: News[/bold]")
    finviz_prov = FinvizProvider()
    today_news = finviz_prov.get_market_news(api_key=settings.data.finviz_api_key)
    if today_news:
        save_news(today_news)
        console.print(f"  [green]Fetched & saved {len(today_news)} news items[/green]")
    else:
        console.print("  [yellow]No news (check FINVIZ_API_KEY)[/yellow]")

    yesterday_news = load_news(yesterday)
    if yesterday_news:
        console.print(f"  [dim]Loaded {len(yesterday_news)} items from {yesterday}[/dim]")

    all_news = today_news + yesterday_news

    # --- Step 3: StockedUp YouTube ---
    yt_context: dict = {}
    if not no_youtube:
        console.print("[bold]Step 3/7: StockedUp YouTube[/bold]")
        yt_context = _fetch_stocked_up_context()
        if yt_context:
            n_tickers = len(yt_context.get("ticker_notes", {}))
            console.print(f"  [green]Summary loaded, {n_tickers} ticker mentions extracted[/green]")
        else:
            console.print("  [yellow]No StockedUp content available[/yellow]")
    else:
        console.print("[bold]Step 3/7: StockedUp YouTube[/bold] [dim]skipped[/dim]")

    # --- Step 4: Second-day scan ---
    console.print("[bold]Step 4/7: Second-Day Plays[/bold]")
    second_day_df = scan_previous_movers(provider=provider)
    n_2d = len(second_day_df) if not second_day_df.empty else 0
    console.print(f"  [green]{n_2d} candidates[/green]")

    # --- Step 5: Pre-market scan ---
    console.print("[bold]Step 5/7: Pre-Market Scan[/bold]")
    scan_df = scan_premarket(settings=settings, provider=provider)
    n_scan = len(scan_df) if not scan_df.empty else 0
    console.print(f"  [green]{n_scan} candidates[/green]")

    # --- Step 6: Build enriched rows with levels ---
    console.print("[bold]Step 6/7: Computing Levels[/bold]")

    # Fresh news rows: top 4 tickers by avg volume from news
    fresh_news_rows = _build_news_rows(all_news, provider, yt_context=yt_context)

    second_day_rows = _build_second_day_rows(second_day_df, provider, yt_context=yt_context)
    console.print(f"  [green]{len(fresh_news_rows)} news rows, {len(second_day_rows)} 2nd-day rows[/green]")

    # --- Step 7: Generate HTML ---
    console.print("[bold]Step 7/7: Generating HTML[/bold]")
    date_display = now_et().strftime("%a, %b %d, %Y")
    html = generate_gameplan_html(
        regime_data=regime_data,
        fresh_news=fresh_news_rows,
        second_day_plays=second_day_rows,
        big_picture_narrative=yt_context.get("summary", ""),
        date_str=date_display,
    )

    path = save_gameplan_html(html, today)
    console.print(f"\n[bold green]Game plan saved: {path}[/bold green]")

    if not no_open:
        webbrowser.open(path.as_uri())
        console.print("[dim]Opened in browser[/dim]")


# Ordered (key, prompt, sensitive) tuples for the init wizard.
# Names come from the settings model (env_var), never retyped (#58).
_INIT_KEYS: list[tuple[str, str, bool]] = [
    (env_var("finviz_api_key"), "Finviz Elite API key (optional — enables news + export)", True),
    (env_var("alphavantage_api_key"), "Alpha Vantage API key (optional — fundamentals)", True),
    (env_var("massive_api_key"), "Massive API key (optional — gex, regime, tick data)", True),
    (env_var("backtest_access_key"), "Massive S3 flat-file access key (optional)", True),
    (env_var("backtest_secret_key"), "Massive S3 flat-file secret key (optional)", True),
    ("SLACK_WEBHOOK_URL", "Slack incoming webhook URL (optional)", False),
]


def _read_env_file(path: Path) -> dict[str, str]:
    """Parse a .env file into a dict. Preserves only KEY=VALUE lines."""
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, val = stripped.partition("=")
        values[key.strip()] = val.strip()
    return values


def _upsert_env_file(path: Path, updates: dict[str, str]) -> None:
    """Insert or update KEY=VALUE lines in a .env file without destroying comments.

    Creates parent dirs if needed. Appends a `# tradekit` section when adding
    new keys to a file that doesn't already contain them.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    keys_to_update = set(updates.keys())
    new_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in keys_to_update:
                new_lines.append(f"{key}={updates[key]}")
                keys_to_update.discard(key)
                continue
        new_lines.append(line)

    if keys_to_update:
        if new_lines and new_lines[-1] != "":
            new_lines.append("")
        new_lines.append("# --- tradekit ---")
        for key in updates:
            if key in keys_to_update:
                new_lines.append(f"{key}={updates[key]}")

    path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


@cli.command()
@click.option(
    "--env-file",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Target .env file (defaults to LifeOS's shared ~/.claude/.env).",
)
@click.option(
    "--non-interactive",
    is_flag=True,
    help="Print detected target and current values, but don't prompt.",
)
def init(env_file: Path | None, non_interactive: bool):
    """Interactive setup wizard — populate the shared .env with API keys.

    Writes to the shared .env that LifeOS and Claude Code use:
      1. ~/.claude/.env (if that directory exists)
      2. ./.env         (fallback, standalone mode)
    A deprecated PAI_DIR, while still set, takes precedence (its .env is read last).

    Missing keys are prompted interactively. Existing keys are preserved
    unless you choose to overwrite them.
    """
    target = env_file or shared_env_path()
    target = target.expanduser()

    console.print("[bold]tradekit init[/bold]")
    console.print(f"  Target .env: [cyan]{target}[/cyan]")

    pai_dir = legacy_pai_dir()
    if pai_dir:
        console.print(
            f"  [yellow]{LEGACY_PAI_DIR} is set ({pai_dir}): deprecated, PAI is now LifeOS. "
            f"Move keys to ~/.claude/.env and unset it.[/yellow]"
        )
    elif (Path.home() / ".claude").exists():
        console.print("  Detected Claude Code / LifeOS directory: [green]~/.claude[/green]")
    else:
        console.print("  [yellow]No LifeOS or Claude Code install detected — standalone mode[/yellow]")

    current = _read_env_file(target)
    console.print("\n[bold]Current values[/bold] (masked):")
    for key, _prompt, _sensitive in _INIT_KEYS:
        val = current.get(key, "")
        display = "[dim]unset[/dim]" if not val else f"[green]set[/green] ({len(val)} chars)"
        console.print(f"  {key}: {display}")
    accounts_configured = _print_account_mapping_status()

    if non_interactive:
        console.print("\n[dim]--non-interactive: skipping prompts.[/dim]")
        return

    console.print("\n[bold]Enter values[/bold] (press Enter to keep current):")
    updates: dict[str, str] = {}
    for key, prompt, sensitive in _INIT_KEYS:
        has_current = bool(current.get(key))
        default_hint = " [keep current]" if has_current else ""
        value = click.prompt(
            f"  {prompt}{default_hint}",
            default="",
            show_default=False,
            hide_input=sensitive,
        )
        if value:
            updates[key] = value

    if updates:
        _upsert_env_file(target, updates)
        console.print(f"\n[bold green]✓ Wrote {len(updates)} key(s) to {target}[/bold green]")
        console.print("[dim]Restart any running tradekit processes to pick up the new values.[/dim]")
    else:
        console.print("\n[yellow]No .env changes made.[/yellow]")

    if not accounts_configured:
        _prompt_account_mapping()


def _print_account_mapping_status() -> bool:
    """Show where the LIVE/SIM account mapping comes from; True if one is configured (#18)."""
    from tradekit.paths import accounts_config
    from tradekit.reporting.ingest import ACCOUNT_KINDS_ENV, default_account_kinds

    path = accounts_config()
    console.print("\n[bold]Account mapping[/bold] (broker account → LIVE/SIM):")
    if os.environ.get(ACCOUNT_KINDS_ENV):
        console.print(f"  ${ACCOUNT_KINDS_ENV}: [green]set[/green] ({len(default_account_kinds())} accounts)")
        return True
    if path.exists():
        console.print(f"  {path}: [green]present[/green] ({len(default_account_kinds())} accounts)")
        return True
    console.print(f"  [yellow]not configured[/yellow]: reports will label every account UNMAPPED. Writes {path}.")
    return False


def _prompt_account_mapping() -> None:
    """Offer to write accounts.toml on a fresh install, where reports would otherwise be all UNMAPPED."""
    from tradekit.reporting.ingest import _parse_account_kinds, write_accounts_config

    raw = click.prompt(
        "  Broker accounts as ID=LIVE or ID=SIM, comma-separated (Enter to skip)",
        default="",
        show_default=False,
    )
    kinds = _parse_account_kinds(raw)
    if not kinds:
        if raw.strip():
            console.print("[yellow]No valid ID=LIVE or ID=SIM pairs; accounts.toml not written.[/yellow]")
        return
    try:
        path = write_accounts_config(kinds)
    except FileExistsError as e:
        console.print(f"[yellow]{e} already exists; not overwritten.[/yellow]")
        return
    mode = " (mode 600)" if os.name == "posix" else ""  # Windows has no POSIX mode bits
    console.print(f"[bold green]✓ Wrote {len(kinds)} account(s) to {path}{mode}[/bold green]")


@cli.command()
@click.option(
    "--group",
    "group_type",
    type=click.Choice(["sector", "industry", "country", "all"]),
    default="all",
    help="Which group(s) to pull.",
)
@click.option("--top", default=12, help="Top/bottom N for industry leaders/laggards.")
@click.option("--push-notion", is_flag=True, help="Mirror summary to Notion TeamJaDaDa hub.")
@click.option(
    "--save",
    is_flag=True,
    default=True,
    help="Save full data to groups_<DATE>.json in tradekit's data dir.",
)
@click.option(
    "--diff",
    "diff_against",
    default=None,
    metavar="DATE_OR_AUTO",
    help="Compare today vs prior snapshot. Pass 'auto' for most-recent prior file, or YYYY-MM-DD.",
)
@click.option("--diff-metric", default="perf_w", help="Metric to diff: perf_w, perf_m, perf_q, perf_ytd.")
def groups(group_type: str, top: int, push_notion: bool, save: bool, diff_against: str | None, diff_metric: str):
    """Pull Finviz Elite group performance — sector/industry/country rotation snapshot.

    Sector view shows 11 GICS-style sectors. Industry view has ~144 sub-industries.
    Country view shows international rotation. All include weekly/monthly/quarterly/YTD
    performance with relative volume — perfect weekly-review input.
    """
    import json
    from datetime import datetime

    from tradekit.data.finviz_elite import FinvizEliteProvider

    fp = FinvizEliteProvider()
    targets = ["sector", "industry", "country"] if group_type == "all" else [group_type]
    out: dict[str, list[dict]] = {}

    for g in targets:
        console.print(f"[bold]Fetching {g} groups...[/bold]")
        df = fp.get_group(g)
        out[g] = df.to_dict("records")

        if g == "sector":
            console.print("\n[bold cyan]SECTORS — ranked by weekly performance[/bold cyan]")
            ranked = df.sort_values("perf_w", ascending=False)
            for r in ranked.itertuples():
                style = "green" if r.perf_w > 0 else "red"
                console.print(
                    f"  [{style}]{r.perf_w:>+7.2f}%[/{style}] "
                    f"W   {r.perf_m:>+6.2f}% M   {r.perf_q:>+6.2f}% Q   {r.perf_ytd:>+7.2f}% YTD   "
                    f"RVol {r.rvol:.2f}   {r.name} ({r.stocks} stocks)"
                )

        elif g == "industry":
            console.print(f"\n[bold green]TOP {top} INDUSTRIES — by weekly performance[/bold green]")
            top_df = df.sort_values("perf_w", ascending=False).head(top)
            for r in top_df.itertuples():
                console.print(
                    f"  [green]{r.perf_w:>+7.2f}%[/green] W   "
                    f"{r.perf_m:>+6.2f}% M   {r.perf_ytd:>+7.2f}% YTD   "
                    f"RVol {r.rvol:.2f}   {r.name} (#{r.stocks})"
                )
            console.print(f"\n[bold red]BOTTOM {top} INDUSTRIES — by weekly performance[/bold red]")
            bot_df = df.sort_values("perf_w", ascending=True).head(top)
            for r in bot_df.itertuples():
                console.print(
                    f"  [red]{r.perf_w:>+7.2f}%[/red] W   "
                    f"{r.perf_m:>+6.2f}% M   {r.perf_ytd:>+7.2f}% YTD   "
                    f"RVol {r.rvol:.2f}   {r.name} (#{r.stocks})"
                )

        elif g == "country":
            console.print("\n[bold cyan]COUNTRIES — top 10 by weekly[/bold cyan]")
            for r in df.sort_values("perf_w", ascending=False).head(10).itertuples():
                style = "green" if r.perf_w > 0 else "red"
                console.print(
                    f"  [{style}]{r.perf_w:>+7.2f}%[/{style}] W   "
                    f"{r.perf_m:>+6.2f}% M   {r.perf_ytd:>+7.2f}% YTD   "
                    f"{r.name} ({r.stocks} stocks)"
                )

    # Save snapshot
    today_iso = datetime.now().strftime("%Y-%m-%d")
    if save:
        out_path = group_snapshot(today_iso)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(out, indent=2, default=str), encoding="utf-8")
        console.print(f"\n[dim]Saved: {out_path}[/dim]")

    # Diff against a prior snapshot
    if diff_against:
        data_home = tradekit_data_dir()
        if diff_against == "auto":
            files = sorted(data_home.glob("groups_*.json"))
            files = [f for f in files if today_iso not in f.name]
            if not files:
                console.print("[yellow]No prior snapshots found for --diff auto[/yellow]")
            else:
                prior_path = files[-1]
                console.print(f"\n[bold magenta]DIFF vs {prior_path.name}[/bold magenta]")
                prior = json.loads(prior_path.read_text(encoding="utf-8"))
                _print_diff(out, prior, diff_metric, top)
        else:
            prior_path = data_home / f"groups_{diff_against}.json"
            if not prior_path.exists():
                console.print(f"[yellow]No snapshot at {prior_path}[/yellow]")
            else:
                console.print(f"\n[bold magenta]DIFF vs {prior_path.name}[/bold magenta]")
                prior = json.loads(prior_path.read_text(encoding="utf-8"))
                _print_diff(out, prior, diff_metric, top)

    # Notion push
    if push_notion:
        try:
            _push_groups_to_notion(out)
            console.print("[green]Pushed to Notion ✓[/green]")
        except Exception as e:
            console.print(f"[yellow]Notion push failed: {e}[/yellow]")


def _push_groups_to_notion(data: dict[str, list[dict]]) -> None:
    """Build a markdown summary and push to the TeamJaDaDa Document Hub."""
    import subprocess
    from datetime import datetime

    date = datetime.now().strftime("%Y-%m-%d")
    lines = [f"# Group Rotation Snapshot — {date}\n"]

    if "sector" in data:
        lines.append("## Sectors (ranked weekly)\n")
        lines.append("| Sector | Week | Month | Quarter | YTD | RVol | # |")
        lines.append("|--------|------|-------|---------|-----|------|---|")
        for r in sorted(data["sector"], key=lambda x: -x["perf_w"]):
            lines.append(
                f"| {r['name']} | {r['perf_w']:+.2f}% | {r['perf_m']:+.2f}% | {r['perf_q']:+.2f}% | "
                f"{r['perf_ytd']:+.2f}% | {r['rvol']:.2f} | {r['stocks']} |"
            )
        lines.append("")

    if "industry" in data:
        lines.append("## Top 12 Industries (weekly)\n")
        lines.append("| Industry | Week | Month | YTD | RVol | # |")
        lines.append("|----------|------|-------|-----|------|---|")
        for r in sorted(data["industry"], key=lambda x: -x["perf_w"])[:12]:
            lines.append(
                f"| {r['name']} | {r['perf_w']:+.2f}% | {r['perf_m']:+.2f}% | "
                f"{r['perf_ytd']:+.2f}% | {r['rvol']:.2f} | {r['stocks']} |"
            )
        lines.append("\n## Bottom 12 Industries (weekly)\n")
        lines.append("| Industry | Week | Month | YTD | RVol | # |")
        lines.append("|----------|------|-------|-----|------|---|")
        for r in sorted(data["industry"], key=lambda x: x["perf_w"])[:12]:
            lines.append(
                f"| {r['name']} | {r['perf_w']:+.2f}% | {r['perf_m']:+.2f}% | "
                f"{r['perf_ytd']:+.2f}% | {r['rvol']:.2f} | {r['stocks']} |"
            )

    content = "\n".join(lines)

    # Use the Notion MCP via Claude CLI (parent has the auth)
    cmd = [
        "claude",
        "--print",
        "--model",
        "haiku",
        "--allowed-tools",
        "mcp__claude_ai_Notion__notion-create-pages",
        "--system-prompt",
        (
            "You have access to the Notion MCP. Create ONE page in the TeamJaDaDa Document Hub "
            "(data_source_id: 2d0973b9-8fae-80f1-860c-000b23ffd54e) with the markdown content "
            "from the user. Properties: 'Doc name' = the H1 from the markdown, 'Document Type' = 'Watchlist', "
            "'date:Date:start' = today's ISO date. Reply with just the page URL on success."
        ),
    ]
    subprocess.run(cmd, input=content, text=True, timeout=60)


@cli.command("weekly-review")
@click.option("--tickers", default="", help="Comma-separated watchlist tickers (e.g. 'AAPL,MSFT,NVDA').")
@click.option("--tickers-file", type=click.Path(exists=True), help="Path to a newline-delimited ticker file.")
@click.option(
    "--from-falcon", is_flag=True, default=False, help="Pull tickers from the Falcon screener DB (see $FALCON_DB)."
)
@click.option(
    "--falcon-strategy",
    default=None,
    help="Filter Falcon DB by strategy name (e.g. 'momentum_long'). Default: all strategies.",
)
@click.option(
    "--falcon-mode",
    type=click.Choice(["top", "recent"]),
    default="top",
    help="Falcon source: 'top' = most-frequent symbols over window, 'recent' = last N runs.",
)
@click.option("--falcon-days", default=7, help="Lookback days for --falcon-mode top.")
@click.option("--falcon-limit", default=20, help="Max symbols to pull from Falcon.")
@click.option(
    "--falcon-db",
    type=click.Path(),
    default=None,
    help="Override path to falcon.db (default: $XDG_DATA_HOME/falcon/falcon.db).",
)
@click.option(
    "--with-debates", "n_debates", default=0, help="Run bull/bear debates on top-N tickers by |RS spread|. 0 = skip."
)
@click.option(
    "--debate-level",
    type=click.Choice(["fast", "standard", "smart"]),
    default="fast",
    help="Inference level for debates if --with-debates > 0.",
)
@click.option(
    "--out-dir",
    type=click.Path(),
    default=None,
    help="Output dir (default: ~/.claude/MEMORY/WORK/<DATE>_weekly-review/).",
)
@click.option(
    "--push-notion",
    is_flag=True,
    help="After generating, also push the markdown to Notion. Skip if you want to edit first.",
)
def weekly_review(
    tickers: str,
    tickers_file: str | None,
    from_falcon: bool,
    falcon_strategy: str | None,
    falcon_mode: str,
    falcon_days: int,
    falcon_limit: int,
    falcon_db: str | None,
    n_debates: int,
    debate_level: str,
    out_dir: str | None,
    push_notion: bool,
):
    """Generate the full weekly trading review as editable markdown.

    Composes: sector/industry rotation (with W-over-W diff), watchlist RS spreads,
    optional bull/bear debates on top RS leaders. Writes a single REVIEW.md to
    ~/.claude/MEMORY/WORK/<DATE>_weekly-review/ — edit it freely, then re-run
    with --push-notion (or use 'tradekit publish-review' separately).
    """
    import asyncio
    import json
    from datetime import datetime
    from pathlib import Path

    from tradekit.data.finviz_elite import FinvizEliteProvider, compute_rs_spread, diff_groups

    # Resolve tickers — priority: --from-falcon > --tickers-file > --tickers > default
    ticker_list: list[str] = []
    if from_falcon:
        from tradekit.data.falcon import FalconDBNotFound, FalconReader

        try:
            # No db_path -> FalconReader resolves it (contract C1; see tradekit.paths)
            reader = FalconReader(db_path=Path(falcon_db)) if falcon_db else FalconReader()
            if falcon_mode == "top":
                top = reader.get_top_symbols(
                    strategy_name=falcon_strategy,
                    days_back=falcon_days,
                    limit=falcon_limit,
                )
                ticker_list = [sym for sym, _count in top]
                console.print(
                    f"[bold]Falcon: pulled {len(ticker_list)} top symbols "
                    f"(strategy={falcon_strategy or 'all'}, last {falcon_days}d)[/bold]"
                )
                if top:
                    counts_str = ", ".join(f"{s}({n})" for s, n in top[:10])
                    console.print(f"  [dim]top frequency: {counts_str}[/dim]")
            else:
                ticker_list = reader.get_recent_run_symbols(
                    strategy_name=falcon_strategy,
                    n_runs=3,
                    max_symbols=falcon_limit,
                )
                console.print(
                    f"[bold]Falcon: pulled {len(ticker_list)} symbols "
                    f"from last 3 runs (strategy={falcon_strategy or 'all'})[/bold]"
                )
        except FalconDBNotFound as e:
            console.print(f"[red]{e}[/red]")
            return
        if not ticker_list:
            console.print("[yellow]Falcon DB had no matching symbols. Falling back to defaults.[/yellow]")
    if not ticker_list and tickers_file:
        ticker_list = [
            t.strip().upper() for t in Path(tickers_file).read_text(encoding="utf-8").splitlines() if t.strip()
        ]
    if not ticker_list and tickers:
        ticker_list = [t.strip().upper() for t in tickers.split(",") if t.strip()]
    if not ticker_list:
        ticker_list = ["AAPL", "MSFT", "NVDA", "AMD", "GOOGL", "META", "AMZN", "TSLA", "AVGO", "PLTR"]
        console.print("[yellow]No tickers provided; using default mega-cap watchlist.[/yellow]")

    today_iso = datetime.now().strftime("%Y-%m-%d")
    out_path = (
        Path(out_dir)
        if out_dir
        else (Path.home() / ".claude" / "MEMORY" / "WORK" / f"{today_iso.replace('-', '')}_weekly-review")
    )
    out_path.mkdir(parents=True, exist_ok=True)

    console.print(f"[bold]Generating weekly review → {out_path}[/bold]")

    # 1) Groups (sector + industry + country) + diff
    fp = FinvizEliteProvider()
    console.print("  [1/4] Fetching group rotation data...")
    groups_data = {
        "sector": fp.get_group("sector").to_dict("records"),
        "industry": fp.get_group("industry").to_dict("records"),
        "country": fp.get_group("country").to_dict("records"),
    }
    snap_path = group_snapshot(today_iso)
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    snap_path.write_text(json.dumps(groups_data, indent=2, default=str), encoding="utf-8")

    data_home = tradekit_data_dir()
    prior_files = sorted([f for f in data_home.glob("groups_*.json") if today_iso not in f.name])
    sector_diff: list[dict] = []
    industry_diff: list[dict] = []
    diff_label = ""
    if prior_files:
        prior_data = json.loads(prior_files[-1].read_text(encoding="utf-8"))
        diff_label = prior_files[-1].stem.replace("groups_", "")
        sector_diff = diff_groups(groups_data, prior_data, "sector", "perf_w", 99)
        industry_diff = diff_groups(groups_data, prior_data, "industry", "perf_w", 99)

    # 2) RS spread for watchlist
    console.print(f"  [2/4] Computing RS spreads for {len(ticker_list)} tickers...")
    quotes_df = fp.get_quotes(
        ticker_list,
        cols=[
            "ticker",
            "company",
            "industry",
            "perf_w",
            "perf_m",
            "price",
            "ah_close",
            "ah_change",
            "rsi",
            "atr",
        ],
    )
    rs_df = compute_rs_spread(quotes_df, groups_data["industry"])

    # 3) Optional debates on top RS movers
    debates: list[dict] = []
    if n_debates > 0 and not rs_df.empty:
        from tradekit.agents.debate import bull_bear_debate

        console.print(f"  [3/4] Running bull/bear debates on top {n_debates} RS movers ({debate_level})...")
        top_rs = rs_df.head(n_debates)["ticker"].tolist()

        def build_ctx(tk: str) -> dict | None:
            try:
                q = fp.get_quote(tk)
                if not q:
                    return None
                hist = fp.get_history(tk, period="1mo")
                recent = hist.tail(5).reset_index().to_dict("records") if not hist.empty else []
                rs_row = rs_df[rs_df["ticker"] == tk].iloc[0]
                return {
                    "current_price": q.get("price"),
                    "ah_price": q.get("ah_price"),
                    "ah_change_pct": q.get("ah_change"),
                    "industry": q.get("industry"),
                    "ticker_perf_week": float(rs_row["ticker_w"]),
                    "industry_perf_week": float(rs_row["industry_w"]),
                    "rs_spread_pp": float(rs_row["rs_spread"]),
                    "atr": q.get("atr"),
                    "rsi": q.get("rsi"),
                    "recent_5_bars": recent,
                    "setup_note": (
                        "Weekly review RS-leader debate — high |spread| means idiosyncratic move not industry beta."
                    ),
                }
            except Exception as e:
                console.print(f"    [yellow]ctx err for {tk}: {e}[/yellow]")
                return None

        async def run_all():
            tasks = []
            for tk in top_rs:
                ctx = build_ctx(tk)
                if ctx:
                    tasks.append((tk, ctx, bull_bear_debate(tk, ctx, level=debate_level, persist=True)))
            results = []
            for tk, ctx, coro in tasks:
                try:
                    res = await coro
                    results.append((tk, res))
                except Exception as e:
                    console.print(f"    [yellow]debate err {tk}: {e}[/yellow]")
            return results

        debate_results = asyncio.run(run_all())
        for tk, res in debate_results:
            j = res.judge
            debates.append(
                {
                    "ticker": tk,
                    "verdict": j.verdict if j else "ERR",
                    "confidence": j.confidence if j else 0.0,
                    "stronger": j.stronger_side if j else "n/a",
                    "rationale": j.rationale if j else (res.error or ""),
                    "key_levels": j.key_levels if j else {},
                    "bull_thesis": (res.bull.parsed or {}).get("thesis", "") if res.bull.parsed else "",
                    "bear_thesis": (res.bear.parsed or {}).get("thesis", "") if res.bear.parsed else "",
                }
            )

    # 4) Render markdown
    console.print("  [4/4] Rendering REVIEW.md...")
    md = _render_review_md(today_iso, groups_data, sector_diff, industry_diff, diff_label, rs_df, debates)
    review_path = out_path / "REVIEW.md"
    review_path.write_text(md, encoding="utf-8")
    console.print(f"\n[bold green]✓ Review written to:[/bold green] {review_path}")
    console.print(f"[dim]Edit freely, then run: tradekit publish-review {review_path}[/dim]")

    if push_notion:
        _publish_review_to_notion(md, today_iso)
        console.print("[green]✓ Pushed to Notion[/green]")


@cli.command("publish-review")
@click.argument("review_path", type=click.Path(exists=True))
def publish_review(review_path: str):
    """Push an existing REVIEW.md (possibly edited) to Notion."""
    from datetime import datetime
    from pathlib import Path

    md = Path(review_path).read_text(encoding="utf-8")
    today_iso = datetime.now().strftime("%Y-%m-%d")
    _publish_review_to_notion(md, today_iso)
    console.print(f"[green]✓ Published {review_path} to Notion[/green]")


def _render_review_md(
    date_iso: str,
    groups_data: dict,
    sector_diff: list[dict],
    industry_diff: list[dict],
    diff_label: str,
    rs_df,
    debates: list[dict],
) -> str:
    """Pure markdown renderer — keep all formatting in one place so it's easy to tune."""
    out: list[str] = []
    out.append(f"# Weekly Trading Review — {date_iso}\n")
    out.append(
        "> Generated by `tradekit weekly-review`. Edit freely. Push with "
        "`tradekit publish-review REVIEW.md` when ready.\n"
    )
    out.append("---\n")

    # Headline read (you fill this in)
    out.append("## Headline Read\n")
    out.append("_TODO: 2-3 sentences capturing the week's tape. Edit before publishing._\n")
    out.append("---\n")

    # Sectors
    out.append("## Sector Rotation\n")
    out.append("| Sector | Week | Month | Quarter | YTD | RVol | # |")
    out.append("|--------|-----:|------:|--------:|----:|-----:|--:|")
    for r in sorted(groups_data["sector"], key=lambda x: -x["perf_w"]):
        out.append(
            f"| {r['name']} | {r['perf_w']:+.2f}% | {r['perf_m']:+.2f}% | "
            f"{r['perf_q']:+.2f}% | {r['perf_ytd']:+.2f}% | {r['rvol']:.2f} | {r['stocks']} |"
        )
    out.append("")

    if sector_diff:
        out.append(f"### Sector W-over-W Δ (vs {diff_label})\n")
        out.append("| Sector | Now | Was | Δpp |")
        out.append("|--------|----:|----:|----:|")
        for d in sector_diff:
            arrow = "▲" if d["delta"] > 0 else "▼"
            out.append(f"| {d['name']} | {d['today']:+.2f}% | {d['prior']:+.2f}% | {arrow} {d['delta']:+.2f} |")
        out.append("")

    out.append("---\n")

    # Industries
    out.append("## Industry Leaders & Laggards\n")
    industries = sorted(groups_data["industry"], key=lambda x: -x["perf_w"])
    out.append("### Top 12 (weekly)\n")
    out.append("| Industry | Week | Month | YTD | RVol | # |")
    out.append("|----------|-----:|------:|----:|-----:|--:|")
    for r in industries[:12]:
        out.append(
            f"| {r['name']} | {r['perf_w']:+.2f}% | {r['perf_m']:+.2f}% | "
            f"{r['perf_ytd']:+.2f}% | {r['rvol']:.2f} | {r['stocks']} |"
        )
    out.append("\n### Bottom 12 (weekly)\n")
    out.append("| Industry | Week | Month | YTD | RVol | # |")
    out.append("|----------|-----:|------:|----:|-----:|--:|")
    for r in industries[-12:]:
        out.append(
            f"| {r['name']} | {r['perf_w']:+.2f}% | {r['perf_m']:+.2f}% | "
            f"{r['perf_ytd']:+.2f}% | {r['rvol']:.2f} | {r['stocks']} |"
        )
    out.append("")

    if industry_diff:
        out.append(f"### Industry W-over-W movers (vs {diff_label})\n")
        out.append("**Top improvers:**\n")
        out.append("| Industry | Now | Was | Δpp |")
        out.append("|----------|----:|----:|----:|")
        for d in industry_diff[:8]:
            out.append(f"| {d['name']} | {d['today']:+.2f}% | {d['prior']:+.2f}% | ▲ {d['delta']:+.2f} |")
        out.append("\n**Top deteriorating:**\n")
        out.append("| Industry | Now | Was | Δpp |")
        out.append("|----------|----:|----:|----:|")
        for d in industry_diff[-8:][::-1]:
            out.append(f"| {d['name']} | {d['today']:+.2f}% | {d['prior']:+.2f}% | ▼ {d['delta']:+.2f} |")
        out.append("")

    out.append("---\n")

    # Watchlist RS
    if not rs_df.empty:
        out.append("## Watchlist — Relative Strength Spread\n")
        out.append(
            "Spread = ticker weekly perf − industry weekly perf. "
            "**>+10pp = idiosyncratic strength**, **<-10pp = idiosyncratic weakness**.\n"
        )
        out.append("| Ticker | Industry | Tkr W | Ind W | Spread |")
        out.append("|--------|----------|------:|------:|-------:|")
        for r in rs_df.itertuples():
            out.append(
                f"| {r.ticker} | {r.industry} | {r.ticker_w:+.2f}% | {r.industry_w:+.2f}% | **{r.rs_spread:+.2f}pp** |"
            )
        out.append("")
        out.append("---\n")

    # Debates
    if debates:
        out.append("## Bull/Bear Debates — Top RS Leaders\n")
        for d in debates:
            badge = {"long": "🟢", "short": "🔴", "skip": "⚪", "ERR": "❌"}.get(d["verdict"], "⚪")
            out.append(
                f"### {badge} {d['ticker']} — {d['verdict'].upper()} "
                f"(conf {d['confidence']:.2f}, stronger {d['stronger']})\n"
            )
            out.append(f"**Bull:** {d['bull_thesis']}\n")
            out.append(f"**Bear:** {d['bear_thesis']}\n")
            out.append(f"**Judge:** {d['rationale']}\n")
            kl = d.get("key_levels") or {}
            if any(kl.values()):
                out.append(f"**Levels:** entry {kl.get('entry')} / stop {kl.get('stop')} / target {kl.get('target')}\n")
            out.append("")
        out.append("---\n")

    # Action plan placeholder
    out.append("## Action Plan for Monday\n")
    out.append("_TODO: distill the above into 3-5 actionable bullets. Edit freely._\n\n")
    out.append("- \n- \n- \n")
    out.append("\n---\n")
    out.append("## Risk-Off Triggers\n")
    out.append("_TODO: SPY breakdown level, VIX threshold, NFP miss, etc._\n")

    return "\n".join(out)


def _publish_review_to_notion(md: str, date_iso: str) -> None:
    """Push markdown to TeamJaDaDa Document Hub via the Notion MCP."""
    import subprocess

    cmd = [
        "claude",
        "--print",
        "--model",
        "haiku",
        "--allowed-tools",
        "mcp__claude_ai_Notion__notion-create-pages",
        "--system-prompt",
        (
            "You have access to the Notion MCP. Create ONE page in the TeamJaDaDa Document Hub "
            "(data_source_id: 2d0973b9-8fae-80f1-860c-000b23ffd54e). Use the H1 from the markdown "
            "as 'Doc name', set 'Document Type' = 'Watchlist', set 'date:Date:start' to today's "
            "ISO date. Reply with the page URL."
        ),
    ]
    subprocess.run(cmd, input=md, text=True, timeout=90)


def _print_diff(today: dict, prior: dict, metric: str, top_n: int) -> None:
    """Print W-over-W deltas for sectors and industries."""
    from tradekit.data.finviz_elite import diff_groups

    label = {"perf_w": "Week", "perf_m": "Month", "perf_q": "Quarter", "perf_ytd": "YTD"}.get(metric, metric)

    if "sector" in today and "sector" in prior:
        console.print(f"\n[bold green]SECTOR {label}-perf improvement (today vs prior)[/bold green]")
        deltas = diff_groups(today, prior, "sector", metric, top_n)
        for d in deltas:
            arrow = "▲" if d["delta"] > 0 else "▼"
            style = "green" if d["delta"] > 0 else "red"
            console.print(
                f"  [{style}]{arrow} {d['delta']:>+6.2f}pp[/{style}]   "
                f"{d['name']:<25} now {d['today']:>+6.2f}%  was {d['prior']:>+6.2f}%"
            )
    if "industry" in today and "industry" in prior:
        deltas = diff_groups(today, prior, "industry", metric, top_n)
        console.print(f"\n[bold green]TOP {top_n} INDUSTRY {label}-perf IMPROVERS[/bold green]")
        for d in deltas[:top_n]:
            console.print(
                f"  [green]▲ {d['delta']:>+6.2f}pp[/green]   "
                f"{d['name']:<42} now {d['today']:>+6.2f}%  was {d['prior']:>+6.2f}%"
            )
        console.print(f"\n[bold red]TOP {top_n} INDUSTRY {label}-perf DETERIORATING[/bold red]")
        for d in deltas[-top_n:][::-1]:
            console.print(
                f"  [red]▼ {d['delta']:>+6.2f}pp[/red]   "
                f"{d['name']:<42} now {d['today']:>+6.2f}%  was {d['prior']:>+6.2f}%"
            )


@cli.command()
@click.argument("tickers", nargs=-1, required=True)
@click.option("--top", default=20, help="Show top N by absolute spread.")
def rs(tickers: tuple[str, ...], top: int):
    """Compute relative-strength spread for tickers vs their industry's weekly perf.

    A high positive spread = ticker is leading its industry (idiosyncratic strength).
    A high negative spread = ticker is dragging its industry (idiosyncratic weakness).
    Both are signal — high-conviction trades happen at the extremes.

    Uses today's industry snapshot (live-fetches if missing).
    """
    import json
    from datetime import datetime

    from tradekit.data.finviz_elite import FinvizEliteProvider, compute_rs_spread

    fp = FinvizEliteProvider()

    # Get today's industry snapshot (cached or live)
    today_iso = datetime.now().strftime("%Y-%m-%d")
    snap_path = group_snapshot(today_iso)
    if snap_path.exists():
        groups_data = json.loads(snap_path.read_text(encoding="utf-8"))
        if "industry" not in groups_data:
            console.print("[bold]Cached snapshot missing industry, fetching...[/bold]")
            groups_data["industry"] = fp.get_group("industry").to_dict("records")
    else:
        console.print("[bold]Fetching industry snapshot...[/bold]")
        groups_data = {"industry": fp.get_group("industry").to_dict("records")}

    console.print(f"[bold]Pulling quotes for {len(tickers)} tickers...[/bold]")
    quotes_df = fp.get_quotes(
        list(tickers),
        cols=[
            "ticker",
            "company",
            "industry",
            "perf_w",
            "price",
            "ah_close",
            "ah_change",
        ],
    )

    rs_df = compute_rs_spread(quotes_df, groups_data["industry"])
    if rs_df.empty:
        console.print("[red]No RS data computed — check ticker symbols[/red]")
        return

    console.print("\n[bold cyan]RELATIVE STRENGTH SPREAD — week, ranked by |spread|[/bold cyan]")
    console.print(f"  {'TICKER':<7}{'INDUSTRY':<42}{'TKR_W':>9}{'IND_W':>9}{'SPREAD':>10}")
    console.print("  " + "-" * 77)
    for r in rs_df.head(top).itertuples():
        style = "green" if r.rs_spread > 0 else "red"
        console.print(
            f"  {r.ticker:<7}{r.industry[:40]:<42}"
            f"[{style}]{r.ticker_w:>+8.2f}%[/{style}]"
            f"{r.industry_w:>+8.2f}%"
            f"[bold {style}]{r.rs_spread:>+9.2f}pp[/bold {style}]"
        )

    console.print("\n[dim]Tip: spread > +10pp = idiosyncratic strength | spread < -10pp = idiosyncratic weakness[/dim]")


@cli.command()
@click.argument("ticker")
@click.option("--period", default="1mo", help="History period for context.")
@click.option(
    "--level",
    type=click.Choice(["fast", "standard", "smart"]),
    default="standard",
    help="Inference level: fast=haiku, standard=sonnet, smart=opus.",
)
@click.option("--no-persist", is_flag=True, help="Skip writing transcript to disk.")
@source_option
def debate(ticker: str, period: str, level: str, no_persist: bool, source: str | None):
    """Run a bull/bear LLM debate on a ticker — TradingAgents-style decision layer.

    Fetches real context (price, ATR, RVOL, levels, recent OHLC) from the configured
    data provider, then runs parallel bull/bear analyst agents and a judge agent.
    Persists full transcript to tradekit's debates dir unless --no-persist.
    """
    import asyncio

    from tradekit.agents.debate import bull_bear_debate
    from tradekit.analysis.indicators import compute_all_indicators
    from tradekit.analysis.levels import find_support_resistance, get_nearest_levels
    from tradekit.analysis.volume import add_volume_indicators

    settings = get_settings()
    presets = settings.load_indicator_presets()
    provider = get_provider(source)
    ticker = ticker.upper()

    console.print(f"[bold]Building context for {ticker}...[/bold]")
    quote = provider.get_quote(ticker)
    df = provider.get_history(ticker, period=period)
    if df.empty:
        console.print(f"[red]No data for {ticker}[/red]")
        return

    df = compute_all_indicators(df, presets=presets)
    df = add_volume_indicators(df)
    latest = df.iloc[-1]
    sr_levels = find_support_resistance(df)
    current_price = quote.get("price", float(latest.get("close", 0)))
    nearest = get_nearest_levels(current_price, sr_levels)

    recent_bars = df.tail(5)[["open", "high", "low", "close", "volume"]].to_dict("records")

    context = {
        "current_price": current_price,
        "session": _market_session(),
        "atr_14": float(latest.get("atr") or 0),
        "atr_pct": float(latest.get("atr_pct") or 0),
        "rvol": float(latest.get("relative_volume") or 0),
        "vwap": float(latest.get("vwap") or 0),
        "rsi_14": float(latest.get("rsi") or 0),
        "macd_histogram": float(latest.get("macd_histogram") or 0),
        "stoch_k": float(latest.get("stoch_k") or 0),
        "nearest_support": nearest.get("support"),
        "nearest_resistance": nearest.get("resistance"),
        "recent_5_bars": recent_bars,
        "premarket": provider.get_premarket(ticker) if hasattr(provider, "get_premarket") else None,
    }

    console.print(f"[bold]Running bull/bear debate ({level})...[/bold]")
    result = asyncio.run(bull_bear_debate(ticker, context, level=level, persist=not no_persist))

    if result.error:
        console.print(f"[red]Debate failed: {result.error}[/red]")
        if result.bull.parsed:
            console.print(f"[yellow]Bull case (raw):[/yellow] {result.bull.parsed}")
        if result.bear.parsed:
            console.print(f"[yellow]Bear case (raw):[/yellow] {result.bear.parsed}")
        return

    bull_p = result.bull.parsed or {}
    bear_p = result.bear.parsed or {}
    j = result.judge

    console.print()
    console.print(
        f"[bold green]BULL ({result.bull.latency_ms}ms, conviction {bull_p.get('conviction', 'n/a')}):[/bold green]"
    )
    console.print(f"  Thesis: {bull_p.get('thesis', '')}")
    for e in bull_p.get("evidence", []):
        console.print(f"  - {e}")
    console.print(f"  Invalidation: {bull_p.get('invalidation', '')}")

    console.print()
    console.print(
        f"[bold red]BEAR ({result.bear.latency_ms}ms, conviction {bear_p.get('conviction', 'n/a')}):[/bold red]"
    )
    console.print(f"  Thesis: {bear_p.get('thesis', '')}")
    for e in bear_p.get("evidence", []):
        console.print(f"  - {e}")
    console.print(f"  Invalidation: {bear_p.get('invalidation', '')}")

    if j:
        console.print()
        verdict_style = {"long": "bold green", "short": "bold red", "skip": "yellow"}.get(j.verdict, "white")
        console.print(
            f"[{verdict_style}]VERDICT: {j.verdict.upper()}  "
            f"(confidence {j.confidence:.2f}, stronger side: {j.stronger_side})[/{verdict_style}]"
        )
        console.print(f"  Rationale: {j.rationale}")
        kl = j.key_levels or {}
        console.print(f"  Entry {kl.get('entry')}  /  Stop {kl.get('stop')}  /  Target {kl.get('target')}")
        console.print(f"  [dim]judge latency {j.latency_ms}ms[/dim]")

    if not no_persist:
        console.print(f"\n[dim]Transcript saved to {debate_dir()}[/dim]")


def _massive_source(chain: dict) -> str:
    """The gex Data line for a Massive chain: freshness, as-of times, where spot came from, coverage."""

    def at(when) -> str:
        return when.astimezone(ET).strftime("%a %m-%d %H:%M ET") if when else "time unknown"

    freshness = chain["freshness"] if chain["freshness"] != "unknown" else "delay not reported by the plan"
    spot = "spot from the options snapshot"
    if chain.get("spot_source") == "stock snapshot":
        spot = f"spot {chain['current_price']:.2f} from the stock snapshot, {at(chain.get('spot_asof'))}"
    return (
        f"Massive ({freshness}; options as of {at(chain.get('asof'))}; {spot}; "
        f"{chain['contracts']:,} contracts in {chain['pages']} pages)"
    )


@cli.command()
@click.option("--ticker", default="SPY", help="Underlying symbol (default SPY).")
@click.option(
    "--max-dte",
    type=int,
    default=30,
    help="Include expiries within N days (default 30). Use a short window for an intraday read.",
)
@click.option(
    "--rate",
    type=float,
    default=GEX_DEFAULT_RATE,
    show_default=True,
    help="Risk-free rate — the 3-month bill, not fed funds.",
)
@click.option(
    "--source",
    "chain_source",
    type=click.Choice(["massive", "cboe"], case_sensitive=False),
    default="massive",
    show_default=True,
    help="Option chain: Massive's options snapshot (needs the Massive API key and an options plan), "
    "or CBOE (blocked, #55).",
)
@click.option("--json", "as_json", is_flag=True, help="Emit raw JSON instead of markdown.")
def gex(ticker: str, max_dte: int, rate: float, chain_source: str, as_json: bool):
    """Dealer gamma exposure snapshot — the regime read for the morning plan.

    Negative GEX means dealers amplify moves: trends extend and breakouts follow
    through. Positive GEX means they dampen: ranges hold and fades work. The top
    magnet strikes double as intraday targets and as acceleration levels when price
    breaks through one.

    The chain (open interest and implied volatility per contract) comes from Massive's
    options chain snapshot by default. CBOE's free chain now refuses automated access (#55).
    """
    import datetime as dt
    import json

    from tradekit.analysis.gex import GEXError, compute_gex, format_markdown, to_dict

    if chain_source.lower() == "cboe":
        from tradekit.data.cboe import CBOEError, fetch_cboe_chain

        try:
            chain = fetch_cboe_chain(ticker)
        except CBOEError as exc:
            raise click.ClickException(
                f"{exc}. CBOE blocks automated access since about 2026-11-19 (#55); use --source massive."
            ) from exc
        source = "CBOE (delayed)"
    else:
        from tradekit.data.massive_rest import MassiveError, MassiveREST

        try:
            client = MassiveREST()
            # Ask only for the window compute_gex will use: fewer pages, same answer.
            chain = client.option_chain(ticker, expiration_lte=now_et().date() + dt.timedelta(days=max_dte))
        except MassiveError as exc:
            if exc.status == "no-key":
                hint = f"set {env_var('massive_api_key')} in .env"
            elif exc.status == 403:
                hint = "Massive refused it (403): this key's plan doesn't include options chain snapshots"
            else:
                hint = str(exc)
            raise click.ClickException(f"Option chain unavailable from Massive: {hint}") from exc
        source = _massive_source(chain)

    try:
        result = compute_gex(chain, ticker=ticker, max_dte=max_dte, rate=rate, now=now_et())
    except GEXError as exc:
        raise click.ClickException(str(exc)) from exc
    result["source"] = source

    if as_json:
        click.echo(json.dumps(to_dict(result), indent=2, default=str))
    else:
        # click.echo, not console.print — rich would treat the markdown table's
        # square brackets as markup and eat them.
        click.echo(format_markdown(result))


# ----- putcall: daily put/call history from Massive's option chain -----

#: SPX options trade to 16:15 ET and the Starter feed runs 15 minutes behind: before this the
#: day's volume isn't final, so ``putcall record`` won't store it.
PUTCALL_FINAL_AFTER = "16:30"


@cli.group()
def putcall():
    """Daily put/call ratio (volume and open interest) from Massive, kept so the history builds up.

    Massive's option snapshot has no open-interest history, so the only way to have one is to
    record it each session. `putcall record` runs once after the close (the packaged timer does
    it); `putcall show` prints the stored days with 5- and 10-day averages.
    """


@putcall.command("record")
@click.argument("underlyings", nargs=-1)
@click.option("--force", is_flag=True, help="Replace a row already stored for the session.")
@click.option("--no-save", is_flag=True, help="Compute and print only; works at any time of day.")
@click.option("--max-pages", type=int, default=400, show_default=True, help="Snapshot page cap (250 contracts a page).")
@click.option("--json", "as_json", is_flag=True, help="Emit the rows as JSON.")
def putcall_record(underlyings: tuple[str, ...], force: bool, no_save: bool, max_pages: int, as_json: bool):
    """Record today's put/call row for each underlying (default: SPX SPY).

    Skips weekends and market holidays (Massive's /v1/marketstatus/upcoming) and exits 0, so a
    weekday timer needs no holiday calendar. Refuses to store before 16:30 ET, when the day's
    volume isn't final, and refuses a snapshot whose session isn't today. A session already
    stored is kept unless --force. Exits 1 if any underlying failed, so systemd shows the failure.
    """
    import datetime as dt
    import json

    from tradekit.analysis.putcall import PutCallError, compute_putcall
    from tradekit.data import putcall_store
    from tradekit.data.massive_rest import MassiveError, MassiveREST

    symbols = [u.upper() for u in underlyings] or ["SPX", "SPY"]
    now = now_et()
    today = now.date()

    try:
        client = MassiveREST(app="tradekit-putcall")
    except MassiveError as exc:
        raise click.ClickException(f"set {env_var('massive_api_key')} in .env ({exc})") from exc

    if not no_save:
        # A closed day comes first: a Persistent= catch-up run on a Saturday morning must exit 0.
        closed = _closed_today(client, today)
        if closed:
            click.echo(f"{today}: {closed}; nothing to record.")
            return
        if now.time() < dt.time.fromisoformat(PUTCALL_FINAL_AFTER):
            raise click.ClickException(
                f"it's {now:%H:%M} ET: the day's option volume isn't final until {PUTCALL_FINAL_AFTER} ET. "
                "Use --no-save to look without storing."
            )

    rows, failed = [], []
    for symbol in symbols:
        try:
            results, pages = client.option_snapshot(symbol, max_pages=max_pages, hint="raise --max-pages")
            row = compute_putcall(results, underlying=symbol)
        except (MassiveError, PutCallError) as exc:
            hint = " (this key's plan doesn't include options snapshots)" if getattr(exc, "status", None) == 403 else ""
            click.echo(f"{symbol}: {exc}{hint}", err=True)
            failed.append(symbol)
            continue
        row["pages"] = pages
        row["source"] = "massive /v3/snapshot/options"
        if not no_save:
            if row["session_date"] != today.isoformat():
                click.echo(
                    f"{symbol}: the snapshot is for the {row['session_date']} session, not {today}; not stored.",
                    err=True,
                )
                failed.append(symbol)
                continue
            row["stored"] = putcall_store.save(row, replace=force)
        rows.append(row)

    if as_json:
        click.echo(json.dumps(rows, indent=2, default=str))
    else:
        for row in rows:
            click.echo(_putcall_line(row))
    if failed:
        sys.exit(1)


def _closed_today(client, today) -> str | None:
    """Why the US market is closed today ("Saturday", "Christmas"), or None when it's open."""
    if today.weekday() >= 5:
        return str(today.strftime("%A"))
    from tradekit.data.massive_rest import MassiveError

    try:
        holidays = client.market_holidays()
    except MassiveError as exc:
        # The session check below still refuses a stale holiday snapshot.
        logger.warning("market holidays unavailable (%s); assuming open", exc)
        return None
    for h in holidays:
        if h.get("date") == today.isoformat() and h.get("status") == "closed":
            return f"market closed ({h.get('name') or 'holiday'})"
    return None


def _fmt_ratio(value) -> str:
    return f"{value:.2f}" if value is not None else "n/a"


def _putcall_line(row: dict) -> str:
    stored = {True: "stored", False: "already stored, kept", None: "not saved"}[row.get("stored")]
    return (
        f"{row['underlying']} {row['session_date']}: volume P/C {_fmt_ratio(row['volume_ratio'])} "
        f"({row['put_volume']:,} puts / {row['call_volume']:,} calls), "
        f"OI P/C {_fmt_ratio(row['oi_ratio'])}; front expiry {row['front_expiry']} volume P/C "
        f"{_fmt_ratio(row['front_volume_ratio'])}, OI P/C {_fmt_ratio(row['front_oi_ratio'])}. "
        f"{row['contracts']:,} contracts, {stored}."
    )


@putcall.command("show")
@click.argument("underlying", default="SPX")
@click.option("--days", type=click.IntRange(min=1), default=20, show_default=True, help="Sessions to show.")
@click.option("--json", "as_json", is_flag=True, help="Emit the rows (with the averages) as JSON.")
def putcall_show(underlying: str, days: int, as_json: bool):
    """Stored put/call history for UNDERLYING (default SPX), oldest first, with 5- and 10-day averages.

    Open interest on each row is as of the prior session's close (OCC publishes it overnight).
    """
    import json

    from tradekit.analysis.putcall import moving_average
    from tradekit.data import putcall_store

    # Read 9 extra sessions so the first shown row can carry a 10-day average.
    rows = putcall_store.history(underlying, days=days + 9)
    ratios = [r["volume_ratio"] for r in rows]
    for row, ma5, ma10 in zip(rows, moving_average(ratios, 5), moving_average(ratios, 10), strict=True):
        row["volume_ratio_ma5"], row["volume_ratio_ma10"] = ma5, ma10
    rows = rows[-days:]
    if as_json:
        click.echo(json.dumps(rows, indent=2, default=str))
        return
    if not rows:
        click.echo(f"No {underlying.upper()} put/call rows stored yet. `tradekit putcall record` adds today's.")
        return
    click.echo("| Session | Vol P/C | 5d avg | 10d avg | OI P/C | Front exp | Front vol P/C |")
    click.echo("|---|---|---|---|---|---|---|")
    for r in rows:
        click.echo(
            f"| {r['session_date']} | {_fmt_ratio(r['volume_ratio'])} | {_fmt_ratio(r['volume_ratio_ma5'])} | "
            f"{_fmt_ratio(r['volume_ratio_ma10'])} | {_fmt_ratio(r['oi_ratio'])} | {r['front_expiry']} | "
            f"{_fmt_ratio(r['front_volume_ratio'])} |"
        )


@cli.command()
@click.argument("ticker")
@click.option(
    "--date",
    "event_date",
    default=None,
    metavar="YYYY-MM-DD",
    help="Earnings release date. Default: looked up from Finviz Elite.",
)
@click.option(
    "--timing",
    type=click.Choice(["BMO", "AMC", "unknown"], case_sensitive=False),
    default=None,
    help="Before market open, after market close, or unknown (treated as AMC). Default: from Finviz Elite.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
def earnings(ticker: str, event_date: str | None, timing: str | None, as_json: bool):
    """Implied earnings move, priced on the first option expiry after the release (#27).

    The ATM straddle on that expiry, divided by spot. A same-day or earlier expiry holds
    no event and would understate the move several times over, so it is never used: when
    no expiry within 30 days of the event qualifies, the move is reported as unavailable.

    Date and timing come from Finviz Elite (FINVIZ_AUTH_TOKEN) unless --date and --timing
    are both given. Option quotes come from IB Gateway (IBKR_HOST, IBKR_PORT; OPRA via the
    US Equity and Options Add-On; tradekit-cli[ibkr]): live during the session, else the last
    (frozen) quotes, which are labelled. CBOE's free chain now blocks automated access (#55).
    """
    import datetime as dt
    import json

    from tradekit.analysis.earnings import implied_move, select_event_expiry
    from tradekit.data.ibkr import IBKRSnapshotError, fetch_event_chain

    ticker = ticker.upper()
    timing = {"bmo": "BMO", "amc": "AMC"}.get((timing or "").lower(), timing)
    given_day = None
    if event_date:
        try:
            given_day = dt.date.fromisoformat(event_date)
        except ValueError as e:
            raise click.BadParameter(f"{event_date!r} is not YYYY-MM-DD", param_hint="--date") from e
    source = "given"
    if given_day and timing:
        day = given_day
    else:
        from tradekit.data.finviz_elite import FinvizEliteConfig, FinvizEliteProvider

        cfg = FinvizEliteConfig.from_env()
        if cfg is None:
            raise click.ClickException("No FINVIZ_AUTH_TOKEN to look up the earnings date: pass --date and --timing.")
        event = FinvizEliteProvider(cfg).get_earnings_event(ticker)
        if event is None:
            raise click.ClickException(f"Finviz has no earnings date for {ticker}: pass --date and --timing.")
        found_day, found_timing = event
        if given_day:
            # Finviz's timing describes its own date; for any other date, timing is unknown.
            day = given_day
            timing = found_timing if day == found_day else "unknown"
        else:
            day, timing = found_day, timing or found_timing
        source = "Finviz Elite"

    def event_expiry(expiries: set[dt.date]) -> dt.date | None:
        # The #27 rule, passed to the fetch so it quotes only the expiry that holds the event.
        return select_event_expiry(expiries, day, timing).expiry  # type: ignore[arg-type]

    try:
        chain = fetch_event_chain(ticker, event_expiry)
    except IBKRSnapshotError as exc:
        raise click.ClickException(f"Option quotes unavailable: {exc}") from exc
    result = implied_move(chain, ticker=ticker, event_date=day, timing=timing)  # type: ignore[arg-type]
    result["source"] = source
    result["quotes"] = f"IB Gateway ({chain['freshness']})"

    if as_json:
        click.echo(json.dumps(result, indent=2, default=str))
        return

    # Plain click.echo: rich would colour the digits and could wrap the numbers apart.
    ago = (now_et().date() - day).days
    when = f" ({ago} days ago)" if ago > 1 else " (yesterday)" if ago == 1 else ""
    click.echo(
        f"{ticker} earnings {day.isoformat()} {timing}{when} — date from {source}, quotes from {result['quotes']}"
    )
    if chain["freshness"] != "live":
        click.echo("  Quotes are the last ones from the previous session (market closed); spreads may be wide.")
    if result["implied_move_pct"] is None:
        why = (
            "no option expiry within 30 days after the event"
            if result["event_expiry"] is None
            else f"no priced ATM straddle on the {result['event_expiry']} expiry"
        )
        click.echo(f"  Implied move UNAVAILABLE: {why}. A non-event expiry is never substituted.")
        return
    days = result["days_after_event"]
    click.echo(
        f"  Spot {result['spot']:.2f} | event expiry {result['event_expiry']} "
        f"({result['expiry_quality']}, {days} day{'s' if days != 1 else ''} after the release)"
    )
    click.echo(
        f"  ATM {result['atm_strike']:g} straddle {result['straddle']:.2f}"
        f" → implied move ±{result['implied_move_pct']:.2f}%"
    )
    if result["expiry_quality"] == "diluted":
        click.echo("  Diluted: the first qualifying expiry is far from the event, so this overstates the event move.")


@cli.command()
@click.argument("ticker")
@click.option("--date", "session", default=None, help="Session YYYY-MM-DD (default: the previous weekday).")
@click.option("--tick", type=float, default=None, help="Price bin (default ~0.1% of price, min 0.01).")
@click.option("--value-share", type=float, default=None, help="Value area share of volume (default 0.70).")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON instead of markdown.")
def profile(ticker: str, session: str | None, tick: float | None, value_share: float, as_json: bool):
    """Prior-session volume profile: point of control, value area high and low.

    Regular-session 1-minute bars (Massive REST for one symbol, flat file as the fallback), volume
    spread across each bar's range. The three levels anchor the morning plan: an open
    outside value that gets back in tends to rotate to the other side of value.
    """
    import datetime as _dt
    import json

    from tradekit.analysis.volume_profile import (
        DEFAULT_VALUE_SHARE,
        VolumeProfileError,
        compute_profile,
        format_markdown,
        to_dict,
    )
    from tradekit.data.minute_bars import fetch_session_bars

    ticker = ticker.upper()
    day = _dt.date.fromisoformat(session) if session else previous_session()
    try:
        bars = fetch_session_bars(ticker, day)
        result = compute_profile(ticker, day, bars, tick=tick, value_share=value_share or DEFAULT_VALUE_SHARE)
    except VolumeProfileError as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(to_dict(result), indent=2))
    else:
        click.echo(format_markdown(result))


@cli.group()
def depth():
    """Order-book depth capture (#9): depth can't be backfilled, so record it as it happens."""


def _seconds_until_et(hhmm: str) -> float:
    """Seconds from now until today's ``HH:MM`` US Eastern; an error if that time has passed."""
    import datetime as dt

    try:
        target = dt.time.fromisoformat(hhmm)
    except ValueError as e:
        raise click.BadParameter(f"{hhmm!r} is not HH:MM", param_hint="--until") from e
    now = now_et()
    seconds = (dt.datetime.combine(now.date(), target, tzinfo=now.tzinfo) - now).total_seconds()
    if seconds <= 0:
        raise click.BadParameter(f"{hhmm} ET has already passed today", param_hint="--until")
    return seconds


@depth.command("record")
@click.argument("symbols", nargs=-1, required=True)
@click.option(
    "--source",
    type=click.Choice(["auto", "das", "ibkr", "alpaca"]),
    default="auto",
    show_default=True,
    help="auto = DAS, falling back to IBKR Gateway. alpaca = level 1 only, never chosen by auto.",
)
@click.option("--levels", type=int, default=10, show_default=True, help="Book levels per side (depth sources).")
@click.option("--until", "until", default=None, metavar="HH:MM", help="Stop at this ET time. Default: until Ctrl-C.")
@click.option(
    "--out",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Output root. Default: $TRADEKIT_DEPTH_DIR, else the data dir's depth/.",
)
@click.option("--retry", type=float, default=30.0, show_default=True, help="Seconds between reconnect attempts.")
@click.option(
    "--overlap", type=float, default=30.0, show_default=True, help="Seconds both sources run when DAS returns."
)
def depth_record(
    symbols: tuple[str, ...],
    source: str,
    levels: int,
    until: str | None,
    out: Path | None,
    retry: float,
    overlap: float,
):
    """Record order-book depth for SYMBOLS to Parquet, failing over between sources.

    With --source auto the recorder starts on DAS and falls back to IBKR Gateway when DAS is
    unavailable, switching back (with --overlap seconds of both) when DAS returns. Gaps with no
    source are written as markers. Alpaca records top-of-book quotes and trades only, so it is
    used only with --source alpaca and never substituted for depth.
    """
    import asyncio
    import signal

    from tradekit.depth.recorder import Recorder, build_sources
    from tradekit.depth.sink import ParquetSink
    from tradekit.depth.sources import factories
    from tradekit.paths import depth_dir

    stop_after = _seconds_until_et(until) if until else None
    root = out or depth_dir()
    sources = build_sources(source, factories(levels=levels))
    if any(s.name == "das" for s in sources):
        from tradekit.config import get_settings
        from tradekit.depth.sources.das import missing_settings as das_missing

        d = get_settings().data
        missing = das_missing(d.das_host, d.das_port, d.das_user, d.das_password, d.das_account)
        if missing:
            message = f"DAS source needs {', '.join(missing)} (set on the DAS machine; the host is 127.0.0.1)"
            if source == "das":  # the only source: recording would capture nothing
                raise click.UsageError(message)
            click.echo(f"Warning: no DAS this run, recording from the fallback. {message}.", err=True)
    if any(s.name == "ibkr" for s in sources):
        from tradekit.config import get_settings
        from tradekit.depth.sources.ibkr import (
            depth_limit_message,
            missing_settings,
            missing_settings_message,
            symbols_over_depth_limit,
        )

        data = get_settings().data
        missing = missing_settings(data.ibkr_host, data.ibkr_port)
        if missing and source == "ibkr":  # the only source: recording would capture nothing
            raise click.UsageError(missing_settings_message(missing))
        if missing:
            click.echo(f"Warning: no IBKR fallback this run. {missing_settings_message(missing)}.", err=True)
        else:
            # G13: say before the session which symbols the depth cap will refuse. Never truncate:
            # every symbol is still requested, so each refusal is recorded as a marker.
            over = symbols_over_depth_limit(symbols, data.ibkr_depth_limit)
            if over:
                when = "" if source == "ibkr" else "If recording falls back to IBKR: "
                click.echo(f"Warning: {when}{depth_limit_message(over, data.ibkr_depth_limit)}.", err=True)
    sink = ParquetSink(root)
    chain = " → ".join(s.name for s in sources)
    click.echo(f"Recording {', '.join(s.upper() for s in symbols)} from {chain} into {root}")
    if source == "alpaca":
        click.echo("Alpaca is level 1 only (best bid/ask and trades): this is not depth.")
    click.echo(f"Stopping at {until} ET." if until else "Ctrl-C to stop.")

    async def main() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:  # Windows: Ctrl-C arrives as KeyboardInterrupt instead
                pass
        if stop_after is not None:
            loop.call_later(stop_after, stop.set)
        recorder = Recorder(sources, symbols, sink, retry_seconds=retry, overlap_seconds=overlap)
        await recorder.run(stop)

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    finally:
        sink.close()
    click.echo(f"Stopped. {sink.rows_written} rows written under {root}")


@depth.command("das-probe")
@click.argument("symbols", nargs=-1, required=True)
@click.option("--kinds", default="Lv1,Lv2,tms", show_default=True, help="Comma-separated SB subscription kinds.")
@click.option("--seconds", type=float, default=60.0, show_default=True, help="How long to listen after subscribing.")
@click.option(
    "--out",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="JSONL capture path. Default: the depth dir's das-probe-<UTC time>.jsonl.",
)
def depth_das_probe(symbols: tuple[str, ...], kinds: str, seconds: float, out: Path | None):
    """Read-only probe of the DAS CMD API (#9). Run it on the DAS machine, during a session.

    Logs in in WATCH mode (which can't place orders), sends only SB subscriptions, and records
    every line to a JSONL capture with the password, user and account masked. It answers two open questions:
    what DAS's Level 2 messages look like (if it has any), and whether DAS streams symbols that
    aren't loaded in a montage. Include at least one symbol that is NOT in any montage.
    """
    import asyncio
    import datetime as dt

    from tradekit.config import get_settings
    from tradekit.depth import das_cmd
    from tradekit.paths import depth_dir

    data = get_settings().data
    needed = {
        "das_host": data.das_host,
        "das_port": data.das_port,
        "das_user": data.das_user,
        "das_password": data.das_password,
        "das_account": data.das_account,
    }
    missing = [env_var(name) for name, value in needed.items() if not value]
    if missing:
        raise click.UsageError(
            f"set {', '.join(missing)} in .env. On the DAS machine the host is 127.0.0.1; the port is "
            "DAS's own (Setup > API), with no default."
        )
    capture = out or depth_dir() / f"das-probe-{dt.datetime.now(dt.UTC):%Y%m%dT%H%M%SZ}.jsonl"
    kind_list = [k.strip() for k in kinds.split(",") if k.strip()]

    async def main():
        conn = await das_cmd.WatchConnection.open(data.das_host, data.das_port)
        return await das_cmd.probe(
            conn,
            login=das_cmd.login_line(data.das_user, data.das_password, data.das_account),
            password=data.das_password,
            user=data.das_user,
            account=data.das_account,
            symbols=symbols,
            kinds=kind_list,
            capture=capture,
            listen=seconds,
        )

    try:
        result = asyncio.run(main())
    except (OSError, TimeoutError) as e:
        raise click.ClickException(
            f"can't reach DAS at {data.das_host}:{data.das_port} ({type(e).__name__}). DAS binds loopback: "
            "run this on the DAS machine, with DAS running and its API enabled."
        ) from e
    click.echo(f"Capture: {result.capture}")
    click.echo("Login reply: " + (" | ".join(result.login_reply) if result.login_reply else "(nothing)"))
    if result.login_refused:
        click.echo("Login looks refused, so nothing was subscribed.")
    if result.closed_by_server:
        click.echo("DAS closed the connection.")
    click.echo(f"Sent {len(result.sent)} lines; received {result.received}.")
    for token, n in result.first_tokens.most_common(12):
        click.echo(f"  {token}: {n}")
    for s in (x.upper() for x in symbols):
        click.echo(f"  lines naming {s}: {result.lines_per_symbol.get(s, 0)}")
    click.echo("Attach the capture to #9: the password, user and account are already masked.")


@cli.group()
def cards():
    """Canonical report cards: render and inspect stored game plans."""


def _risk_config_from_opts(
    r_dollars: float | None,
    daily_max_r: float | None,
    per_trade_max_r: float | None,
    max_trades: int | None,
):
    """Build a RiskConfig only if the caller actually specified risk numbers.

    Returning ``None`` when nothing was passed matters: the renderers omit the
    risk block entirely for ``None``, whereas a default-constructed config would
    silently publish someone else's 1R figure as if it were the trader's own.
    """
    from tradekit.reporting import RiskConfig

    if all(v is None for v in (r_dollars, daily_max_r, per_trade_max_r, max_trades)):
        return None
    defaults = RiskConfig()
    return RiskConfig(
        r_dollars=defaults.r_dollars if r_dollars is None else r_dollars,
        daily_max_r=defaults.daily_max_r if daily_max_r is None else daily_max_r,
        per_trade_max_r=defaults.per_trade_max_r if per_trade_max_r is None else per_trade_max_r,
        max_trades=max_trades,
    )


@cards.command("gameplan")
@click.argument("date", required=False)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["dw", "table", "json"]),
    default="dw",
    help="dw = Discipline Workshop post format, table = analyst view, json = raw record.",
)
@click.option(
    "--out",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Write to a file instead of stdout. Use this when piping — stdout carries a banner.",
)
@click.option("--scope", default="GLOBAL", help="Record scope partition.")
@click.option(
    "--store",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Report store root (default ~/.tradekit/reports).",
)
@click.option("--r-dollars", type=float, default=None, help="Dollar value of 1R.")
@click.option("--daily-max-r", type=float, default=None, help="Daily loss limit in R.")
@click.option("--per-trade-max-r", type=float, default=None, help="Max risk per trade in R.")
@click.option("--max-trades", type=int, default=None, help="Hard cap on round-trips for the session.")
def cards_gameplan(
    date: str | None,
    fmt: str,
    out: Path | None,
    scope: str,
    store: Path | None,
    r_dollars: float | None,
    daily_max_r: float | None,
    per_trade_max_r: float | None,
    max_trades: int | None,
):
    """Render the stored game plan for DATE (default: today, ET).

    The 'dw' format is the one the Discipline Workshop expects in the channel by
    9:00 AM market time; 'table' is the analyst view with Z-scores and
    covariance.
    """
    import json as _json

    from tradekit.reporting import (
        FileReportStore,
        GamePlanRecord,
        render_dw_plan,
        render_game_plan,
    )

    date = date or now_et().strftime("%Y-%m-%d")
    report_store = FileReportStore(root=store)

    item = report_store.get("GAMEPLAN", date, scope=scope)
    if item is None:
        # Name the exact location checked, so a wrong --store or --scope is
        # obvious rather than looking like a missing plan. Raised as a
        # ClickException so it lands on stderr unwrapped and unstyled -- callers
        # piping the plan need the error kept out of the document.
        raise click.ClickException(f"No game plan stored for {date} (scope {scope}) under {report_store.root}")

    if fmt == "json":
        text = _json.dumps(item, indent=2, sort_keys=True)
    else:
        plan = GamePlanRecord.from_item(item)
        config = _risk_config_from_opts(r_dollars, daily_max_r, per_trade_max_r, max_trades)
        text = render_dw_plan(plan, config) if fmt == "dw" else render_game_plan(plan, config)

    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        console.print(f"[green]Wrote {fmt} game plan for {date} to {out}[/green]")
    else:
        # click.echo, not console.print: Rich would interpret bracketed text in
        # the plan's notes as markup and eat it.
        click.echo(text, nl=False)


@cards.command("ingest")
@click.option(
    "--falcon-stats",
    "falcon_stats_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    required=True,
    help="JSON file: falcon-stats ingest output (list of per-account dicts, or its 'accounts' list).",
)
@click.option(
    "--narrative",
    "narrative_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="JSON file: trades/discipline/patterns/lessons/etc (see build_daily_card docstring).",
)
@click.argument("date", required=False)
@click.option("--scope", default="GLOBAL", help="Record scope partition.")
@click.option(
    "--store",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Report store root (default ~/.tradekit/reports).",
)
def cards_ingest(
    falcon_stats_path: Path,
    narrative_path: Path | None,
    date: str | None,
    scope: str,
    store: Path | None,
):
    """Build a DailyReportCard from falcon-stats output + narrative judgment, and persist it.

    This is the DailyReview workflow's Step 9 — falcon owns the deterministic
    numbers (carried through unchanged from --falcon-stats), tradekit's
    narrative.json carries the grades/discipline/patterns/lessons. Run this
    before 'cards publish', which reads back what this command writes.
    """
    import json as _json

    from tradekit.reporting import FileReportStore, ingest_daily

    date = date or now_et().strftime("%Y-%m-%d")
    falcon_stats = _json.loads(falcon_stats_path.read_text(encoding="utf-8"))
    narrative = _json.loads(narrative_path.read_text(encoding="utf-8")) if narrative_path else None
    report_store = FileReportStore(root=store)
    if scope != "GLOBAL":
        # ReportDocument.scope() is fixed to GLOBAL on the base schema today;
        # a non-default scope would silently write to GLOBAL anyway, which is
        # worse than refusing. Revisit if per-scope cards are ever needed.
        raise click.ClickException(f"--scope {scope!r} not supported yet — DailyReportCard.scope() is fixed to GLOBAL")
    card = ingest_daily(date, falcon_stats, narrative, report_store)
    console.print(
        f"[green]✓ Ingested daily card for {date} — "
        f"discipline {card.discipline.as_label()} ({card.discipline.graduation}), {len(card.trades)} trades — "
        f"→ {report_store.root}[/green]"
    )


@cards.command("trend")
@click.option("--since", default=None, help="Inclusive ISO start date.")
@click.option("--until", default=None, help="Inclusive ISO end date.")
@click.option("--scope", default="GLOBAL", help="Record scope partition.")
@click.option(
    "--store",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Report store root (default ~/.tradekit/reports).",
)
@click.option(
    "--out",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Write to a file instead of stdout.",
)
def cards_trend(since: str | None, until: str | None, scope: str, store: Path | None, out: Path | None):
    """Render the canonical multi-day trend table across stored daily cards.

    Same column set (date / LIVE P&L / LIVE RTs / SIM P&L / discipline / avg
    grade / key pattern) as DailyReview Step 5 and WeeklyReview's Daily
    Breakdown — see tradekit.reporting.aggregate.DAY_COLUMNS.
    """
    from tradekit.reporting import FileReportStore, multi_day_trend, render_multi_day_trend

    report_store = FileReportStore(root=store)
    items = report_store.query("DAILYCARD", scope=scope, since=since, until=until)
    if not items:
        raise click.ClickException(
            f"No daily cards found under {report_store.root} for scope {scope!r} "
            f"in range [{since or '...'}, {until or '...'}] — run 'cards ingest' first."
        )
    rows = multi_day_trend(items)
    text = render_multi_day_trend(rows)

    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        console.print(f"[green]Wrote {len(rows)}-day trend to {out}[/green]")
    else:
        click.echo(text, nl=False)


# ── cards publish: the deterministic multi-target step function ────────────
#
# DailyReview's HARD RULE 4 says publish is not optional and not askable once
# synthesis (cards ingest) has completed. Before this command existed, that
# rule lived only in prose, and firing all four targets (private file, Slack,
# Notion, Daily PNL Tracker) depended on whoever was running the workflow
# remembering every step by hand — which is exactly how the Daily PNL Tracker
# went stale for four months (2026-05-08 → 2026-09-15) without anyone noticing.
# This command makes the publish set a single, reviewable code path instead.

_DEFAULT_SLACK_CHANNEL = "C0B5U2DHB0U"  # #watchlist
_DEFAULT_PNL_TRACKER_DATA_SOURCE = "335973b9-8fae-80c2-b221-000be8988c79"  # Daily PNL Tracker


def _publish_card_to_slack(text: str, *, channel_id: str, thread_ts: str | None) -> None:
    """Post the public-clean summary to Slack, via the Slack MCP the parent Claude session holds auth for."""
    import subprocess

    thread_note = f" Post it as a threaded reply to message ts {thread_ts}." if thread_ts else ""
    cmd = [
        "claude",
        "--print",
        "--model",
        "haiku",
        "--allowed-tools",
        "mcp__claude_ai_Slack__slack_send_message",
        "--system-prompt",
        (
            "You have access to the Slack MCP. Post the exact text given by the user, verbatim, "
            f"as a message to channel_id {channel_id!r}.{thread_note} Do not edit, summarize, "
            "reformat, or add commentary of your own. Reply with just the message link on success."
        ),
    ]
    subprocess.run(cmd, input=text, text=True, timeout=60)


def _publish_card_to_notion_page(text: str, *, page_id: str) -> None:
    """Append the public-clean EOD Review section to an existing Notion page."""
    import subprocess

    cmd = [
        "claude",
        "--print",
        "--model",
        "haiku",
        "--allowed-tools",
        "mcp__claude_ai_Notion__notion-update-page",
        "--system-prompt",
        (
            f"You have access to the Notion MCP. Call notion-update-page with page_id {page_id!r}, "
            "command 'insert_content', position {'type': 'end'}, and content set to a level-2 "
            "heading 'EOD Review' followed by the exact text given by the user, verbatim. Do not "
            "edit, summarize, or add dollar amounts. Reply with just 'done' on success."
        ),
    ]
    subprocess.run(cmd, input=text, text=True, timeout=60)


def _publish_card_to_pnl_tracker(card, *, data_source_id: str) -> None:
    """Add one row to the Daily PNL Tracker database."""
    import json as _json
    import subprocess

    combined = card.combined_realized
    notes = card.headline or f"Discipline {card.discipline.as_label()}."
    payload = _json.dumps(
        {
            "Trading Date": card.date,
            "date:Date:start": card.date,
            "PNL": combined,
            "Day Result": "Green" if combined >= 0 else "Red",
            "Notes": notes,
        }
    )
    cmd = [
        "claude",
        "--print",
        "--model",
        "haiku",
        "--allowed-tools",
        "mcp__claude_ai_Notion__notion-create-pages",
        "--system-prompt",
        (
            f"You have access to the Notion MCP. Create ONE page in data_source_id {data_source_id!r} "
            "using the JSON object given by the user, verbatim, as the page's properties. Reply with "
            "just the page URL on success."
        ),
    ]
    subprocess.run(cmd, input=payload, text=True, timeout=60)


@cards.command("publish")
@click.argument("date", required=False)
@click.option("--scope", default="GLOBAL", help="Record scope partition.")
@click.option(
    "--store",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Report store root (default ~/.tradekit/reports).",
)
@click.option(
    "--reviews-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help=(
        "Directory for the full private review (with $ amounts + behavioral contract), written as "
        "<date>-review.md. Default: the canonical Reviews directory ($TRADEKIT_REVIEWS_DIR, else the "
        "LifeOS trading Reviews dir if present, else ~/.local/share/trading-reviews)."
    ),
)
@click.option("--slack-channel", default=_DEFAULT_SLACK_CHANNEL, help="Slack channel id for the public post.")
@click.option("--slack-thread", default=None, help="Reply into this thread ts instead of posting fresh.")
@click.option("--notion-page-id", default=None, help="Notion page id to append the public EOD Review section to.")
@click.option(
    "--pnl-tracker-id",
    default=_DEFAULT_PNL_TRACKER_DATA_SOURCE,
    help="Daily PNL Tracker data_source_id.",
)
@click.option("--live-r-dollars", type=float, default=28.0, help="1R in dollars for the LIVE account.")
@click.option("--sim-r-dollars", type=float, default=75.0, help="1R in dollars for the SIM account.")
@click.option("--skip-slack", is_flag=True, help="Skip the Slack post.")
@click.option("--skip-notion", is_flag=True, help="Skip the Notion EOD Review append.")
@click.option("--skip-pnl-tracker", is_flag=True, help="Skip the Daily PNL Tracker entry.")
@click.option("--skip-reviews", is_flag=True, help="Skip the private Reviews file.")
@click.option("--dry-run", is_flag=True, help="Render every target and print it; publish nothing.")
def cards_publish(
    date: str | None,
    scope: str,
    store: Path | None,
    reviews_dir: Path | None,
    slack_channel: str,
    slack_thread: str | None,
    notion_page_id: str | None,
    pnl_tracker_id: str,
    live_r_dollars: float,
    sim_r_dollars: float,
    skip_slack: bool,
    skip_notion: bool,
    skip_pnl_tracker: bool,
    skip_reviews: bool,
    dry_run: bool,
):
    """Publish a stored daily card to every deterministic target in one step.

    Loads the DailyReportCard already written by 'cards ingest' for DATE, then
    fires the private Reviews file (<date>-review.md in the canonical Reviews
    directory, or --reviews-dir), Slack, the Notion
    EOD Review section, and the Daily PNL Tracker entry. Per HARD RULE 4, this
    command does not ask for confirmation and has no "publish y/n" mode —
    pass --skip-* flags or --dry-run if a target genuinely shouldn't fire.

    Slack and Notion delegate to a scoped headless `claude --print` call
    (same pattern as 'publish-review') rather than holding API credentials in
    tradekit itself.
    """
    from tradekit.reporting import (
        DailyReportCard,
        FileReportStore,
        RiskConfig,
        render_daily_card,
        render_public_summary,
    )
    from tradekit.reporting.schema import AccountKind

    date = date or now_et().strftime("%Y-%m-%d")
    report_store = FileReportStore(root=store)
    item = report_store.get("DAILYCARD", date, scope=scope)
    if item is None:
        raise click.ClickException(
            f"No daily card stored for {date} (scope {scope}) under {report_store.root} — run 'cards ingest' first."
        )
    card = DailyReportCard.from_item(item)

    configs = {
        AccountKind.LIVE: RiskConfig(r_dollars=live_r_dollars, account="LIVE"),
        AccountKind.SIM: RiskConfig(r_dollars=sim_r_dollars, account="SIM"),
    }
    public_text = render_public_summary(card, configs)

    private_path = review_file(date, "review", root=reviews_dir or reviews_dir_default())

    if dry_run:
        console.print(f"[yellow]--dry-run for {date}: rendered output only, nothing published[/yellow]\n")
        if not skip_reviews:
            # Plain echo: rich highlights the digits and wraps long paths, which splits the
            # filename apart in a terminal (and broke this check in CI).
            click.echo(f"Private review would be written to {private_path}\n")
        click.echo(public_text)
        return

    if not skip_reviews:
        private_path.parent.mkdir(parents=True, exist_ok=True)
        private_path.write_text(render_daily_card(card), encoding="utf-8")
        console.print(f"[green]✓ Private review written to {private_path}[/green]")

    if not skip_slack:
        _publish_card_to_slack(public_text, channel_id=slack_channel, thread_ts=slack_thread)
        console.print("[green]✓ Slack published[/green]")
    if not skip_notion:
        if notion_page_id is None:
            console.print("[yellow]⚠ --notion-page-id not given — skipping the Notion EOD Review append[/yellow]")
        else:
            _publish_card_to_notion_page(public_text, page_id=notion_page_id)
            console.print("[green]✓ Notion EOD Review appended[/green]")
    if not skip_pnl_tracker:
        _publish_card_to_pnl_tracker(card, data_source_id=pnl_tracker_id)
        console.print("[green]✓ Daily PNL Tracker entry added[/green]")
