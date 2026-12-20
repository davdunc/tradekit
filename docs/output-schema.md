# tradekit Output Schema

Reference for the structured data files `tradekit` emits. These are tradekit's own
machine-readable outputs (snapshots it writes and later re-reads for diffs, plus debate
transcripts). Human-facing rendering — terminal tables, `REVIEW.md`, Notion — is produced
separately by the `reports/` package and the markdown renderers in `cli.py` and is **not** a
stable data contract.

> **Suite note:** these files are *not* consumed by `falcon-stats`. falcon-stats ingests
> broker execution data (DAS CSV / Cobra Excel), not tradekit output. For how the three
> falcon-suite components actually exchange data, see
> [falcon-suite-compatibility.md](falcon-suite-compatibility.md).
>
> **Format note:** all files below are written with `json.dumps(..., indent=2, default=str)`,
> i.e. a **single pretty-printed JSON document per file** — *not* line-delimited JSON (JSONL).
> Each file is one complete object/array. `default=str` means any non-JSON-native value
> (timestamps, numpy scalars, etc.) is coerced to its string form.

---

## 1. Group rotation snapshot

Sector / industry / country performance pulled from Finviz Elite. The primary weekly-review
input and the most-consumed output.

**Written by:** `tradekit groups` ([cli.py:1519](../src/tradekit/cli.py#L1519)) and
`tradekit weekly-review` ([cli.py:1716](../src/tradekit/cli.py#L1716))
**Path:** `$XDG_DATA_HOME/tradekit/groups_<YYYY-MM-DD>.json` (default `~/.local/share/tradekit/`)

### Top-level shape

```json
{
  "sector":   [ <GroupRecord>, ... ],
  "industry": [ <GroupRecord>, ... ],
  "country":  [ <GroupRecord>, ... ]
}
```

Keys present depend on the `--group` flag: `tradekit groups --group sector` writes only the
`"sector"` key, while `--group all` (default) and `weekly-review` write all three.
`sector` ≈ 11 GICS-style sectors, `industry` ≈ 144 sub-industries, `country` = international list.

### GroupRecord

Each element is one row of a Finviz Elite group export, normalized in
[finviz_elite.py:32](../src/tradekit/data/finviz_elite.py#L32).

| Field      | Type    | Description                                              |
|------------|---------|----------------------------------------------------------|
| `no`       | int     | Finviz row number (`No.`)                                |
| `name`     | string  | Group name (sector / industry / country)                 |
| `perf_w`   | float   | Performance, week, in **percent** (e.g. `2.41` = +2.41%) |
| `perf_m`   | float   | Performance, month, percent                              |
| `perf_q`   | float   | Performance, quarter, percent                            |
| `perf_h`   | float   | Performance, half-year, percent                          |
| `perf_y`   | float   | Performance, year, percent                               |
| `perf_ytd` | float   | Performance, year-to-date, percent                       |
| `rvol`     | float   | Relative volume (1.0 = average)                          |
| `change`   | float   | Day change, percent                                      |
| `stocks`   | int     | Number of constituent stocks in the group               |

Notes:
- Percentage fields are stored as **bare numbers** (the `%` sign is stripped on ingest);
  `_pct()` coerces blanks / `-` to `0.0`.
- The exact column set is governed by `DEFAULT_GROUP_COLS` and may not include every field
  above on every run — consumers should treat missing keys defensively.

### Diff derivation (not persisted)

`diff_groups()` ([finviz_elite.py:235](../src/tradekit/data/finviz_elite.py#L235)) compares two
snapshots and yields, per group, `{name, today, prior, delta}` sorted by `delta` descending.
This is computed on the fly for the `--diff` flag and the weekly review; it is rendered into
markdown, not written as its own JSON file.

---

## 2. Debate transcript

Full bull / bear / judge debate for a single ticker, persisted for replay and backtest.

**Written by:** `bull_bear_debate(..., persist=True)`
([debate.py:188](../src/tradekit/agents/debate.py#L188)) — invoked by `weekly-review --with-debates`
**Path:** `$XDG_DATA_HOME/tradekit/debates/<TICKER>_<TIMESTAMP>.json`
(timestamp slug = first 15 chars of the UTC ISO timestamp with `:` and `-` removed)

### DebateResult

Serialized from the `DebateResult` dataclass ([debate.py:90](../src/tradekit/agents/debate.py#L90))
via `asdict`.

| Field       | Type                  | Description                                          |
|-------------|-----------------------|------------------------------------------------------|
| `ticker`    | string                | e.g. `"NVDA"`                                         |
| `timestamp` | string (ISO 8601 UTC) | When the debate ran                                  |
| `context`   | object                | The structured signal context fed to the agents     |
| `bull`      | AgentCase             | Bull-side analyst output                             |
| `bear`      | AgentCase             | Bear-side analyst output                             |
| `judge`     | JudgeVerdict \| null  | Final verdict; `null` if a side failed to parse      |
| `error`     | string \| null        | Top-level error message, else `null`                 |

#### AgentCase (`bull`, `bear`)

| Field        | Type            | Description                                             |
|--------------|-----------------|---------------------------------------------------------|
| `role`       | string          | `"bull"` or `"bear"`                                     |
| `raw_output` | string          | Raw model text                                          |
| `parsed`     | object \| null  | Parsed JSON case (below), or `null` if parse failed     |
| `latency_ms` | int             | Inference latency                                       |
| `error`      | string \| null  | Per-side error, else `null`                             |

`parsed` (when present) is the analyst's structured case:

```json
{
  "thesis": "one-sentence directional thesis",
  "evidence": ["specific data point", "..."],
  "invalidation": "price level or signal that kills the thesis",
  "conviction": 0.0
}
```

#### JudgeVerdict (`judge`)

| Field           | Type            | Description                                           |
|-----------------|-----------------|-------------------------------------------------------|
| `verdict`       | string          | `"long"`, `"short"`, or `"skip"`                      |
| `confidence`    | float           | `0.0`–`1.0`                                           |
| `rationale`     | string          | Why this side won and why this confidence             |
| `key_levels`    | object          | `{ "entry": float\|null, "stop": float\|null, "target": float\|null }` |
| `stronger_side` | string          | `"bull"`, `"bear"`, or `"neither"`                    |
| `raw_output`    | string          | Raw judge model text                                  |
| `latency_ms`    | int             | Inference latency                                     |

### `context` object (typical fields)

The context is open-ended — richer is better. As built by `weekly-review`
([cli.py:1755](../src/tradekit/cli.py#L1755)) it contains:

`current_price`, `ah_price`, `ah_change_pct`, `industry`, `ticker_perf_week`,
`industry_perf_week`, `rs_spread_pp`, `atr`, `rsi`, `recent_5_bars` (list of OHLCV dicts),
`setup_note`.

---

## 3. Weekly review (markdown — not a data contract)

**Written by:** `tradekit weekly-review` ([cli.py:1806](../src/tradekit/cli.py#L1806))
**Path:** `~/.claude/MEMORY/WORK/<YYYYMMDD>_weekly-review/REVIEW.md` (override with `--out-dir`)

Editable markdown composed from the group snapshot (§1), per-ticker RS spreads, and optional
debate verdicts (§2). It also (re)writes the group snapshot in §1 as a side effect. Treat
`REVIEW.md` as a human deliverable; consume the underlying `groups_<DATE>.json` and debate
JSON for data.

---

## File locations at a glance

| Output                | Path                                                          | Format             |
|-----------------------|---------------------------------------------------------------|--------------------|
| Group rotation        | `$XDG_DATA_HOME/tradekit/groups_<YYYY-MM-DD>.json`            | pretty JSON object |
| Debate transcript     | `$XDG_DATA_HOME/tradekit/debates/<TICKER>_<TS>.json`          | pretty JSON object |
| Weekly review         | `~/.claude/MEMORY/WORK/<YYYYMMDD>_weekly-review/REVIEW.md`    | markdown           |
| 52-week-high scan     | stdout only (`tradekit scan --near-high PCT --json`)          | pretty JSON object |

---

## Regime assessment

Per-dimension market regime. This is the contract LifeOS reads: the MorningGamePlan workflow runs
`tradekit regime --json` and renders its regime table and Notion `Regime` field from this document.
Intent and rules: [intents/market-regime.md](intents/market-regime.md).

**Written by:** `tradekit regime` (stdout with `--json`; stored unless `--no-save`)
**Path:** `<data_dir>/regime/<as_of>/<assessment_id>.json` (`$XDG_DATA_HOME/tradekit`, or the legacy `~/market_data` where it exists). Records are never rewritten;
new information produces a new `assessment_id`.

```json
{
  "schema_version": "1.0",
  "classifier_version": "1.0.0",
  "configuration_version": "2026-10-06.1-proposed",
  "configuration_status": "experimental | validated",
  "assessment_id": "16-hex hash of inputs + state + transition",
  "as_of": "YYYY-MM-DD",
  "scope": {"kind": "market", "benchmark": "SPY", "confirm": "QQQ", "timeframe": "daily_pre_session"},
  "state": {
    "direction": "up | down | neutral | unknown",
    "structure": "trend | range | transition | unknown",
    "volatility": "low | normal | high | extreme | unknown",
    "participation": "broad | narrow | mixed | unknown",
    "liquidity": "normal | impaired | unknown",
    "event_flags": [{"type": "fomc", "label": "FOMC minutes 13:00 CT"}],
    "data_quality": "valid | degraded | unusable"
  },
  "glance": {
    "headline": "🔁 RANGE DAY — fade the edges, trade catalysts",
    "chips": ["→ Neutral", "🔁 Range", "● Normal vol", "◐ Mixed", "⚠ QQQ up vs SPY neutral"],
    "trade": ["range edge fade", "day1 news ORB"],
    "careful": ["fashionably late long (structure is range)"],
    "off": [],
    "provisional": true
  },
  "evidence": {"direction": {...}, "structure": {...}, "volatility": {...}, "participation": {...},
               "confirm_QQQ": {"direction": "...", ...}},
  "conflicts": ["QQQ direction=neutral vs SPY direction=up"],
  "data_quality_reasons": ["participation_unknown", "liquidity_unknown(no_quote_data)"],
  "transition": {"previous_confirmed": ["up", "trend"], "candidate": ["up", "range"],
                 "candidate_sessions": 1, "confirmed": ["up", "trend"], "status": "stable | pending | confirmed"},
  "model_book": [{"id": "M3", "name": "range", "rule": "structure=range"},
                 {"id": "M5", "name": "divergence", "rule": "...", "overlay": true}],
  "playbooks": [{"playbook": "range_edge_fade", "decision": "eligible | conditional | blocked",
                 "reasons": ["all_conditions_met"]}],
  "provenance": {"source": "massive", "requests": 3, "grouped_session": "YYYY-MM-DD", "errors": [], "config_path": "..."},
  "note": "Regime describes conditions and gates playbook eligibility. It is never a trade signal."
}
```

**`glance` is what a human reads first.** Renderers (the game plan, Notion) lead with `headline`,
then `chips`, then Trade / Careful / Off, and put `evidence` underneath. `glance` is derived only from
the assessment's own fields, so it never says more than the evidence does.

Consumers must read `configuration_status`. While it is `experimental` the thresholds are uncalibrated
proposals and the read is provisional.

---

## Position size plan

One trade's size, targets, exit plan, and clearance. The rules are in
[intents/position-sizing.md](intents/position-sizing.md).

**Written by:** `tradekit size --json` (stdout only; never stored)
**Read by:** LifeOS trading workflows, which pass `--daily-stop` = 3R and `--max-risk` = 1R for the trade's account

Money fields are in the caller's currency units; tradekit never converts them. R fields are multiples of `distance`.

```json
{
  "grade": "A+ | A | B | C | D",
  "allocation": 0.15,
  "daily_stop": 1000.0,
  "risk_budget": 150.0,
  "capped": false,
  "direction": "long | short | null",
  "entry": 30.0,
  "stop": 30.5,
  "distance": 0.5,
  "shares": 300,
  "actual_risk": 150.0,
  "target_1r": 29.5,
  "target_2r": 29.0,
  "strategy": "standard | spencer | rubberband | fashionably-late",
  "tranches": [
    {"index": 1, "label": "1/3 distance", "pct": 33.33, "r": 1.0, "price": 29.5, "shares": 100, "pnl": 50.0}
  ],
  "scenarios": [
    {"name": "Stop before T1", "pnl": -150.0, "r": -1.0},
    {"name": "All targets hit", "pnl": 300.0, "r": 2.0}
  ],
  "max_r": 3.0,
  "checks": {
    "grade_allocated": true,
    "stop_structure_valid": true,
    "shares_at_least_1": true,
    "stop_outside_noise": true
  },
  "warnings": [],
  "valid": true,
  "clearance": {"status": "READY | NOT READY | NO TRADE", "message": "..."}
}
```

- `tranches` and `scenarios` are empty for `standard` and when `direction` is null or `shares` is 0.
- `checks.stop_outside_noise` is present only when `--atr` was given.
- `valid` is the AND of `checks`. `warnings` never affect `valid`.
- Consumers gate on `clearance.status == "READY"`, not on `valid` alone, because the checklist is part of clearance.

## Overnight-risk check

One position's carry check: the options-implied move over the hold, the gap-adjusted loss per
share, the largest carry that fits the risk, and a verdict. The rules are in the
`tradekit.analysis.overnight` module docstring.

**Written by:** `tradekit overnight TICKER --json` (stdout only; never stored)

Money fields are in the caller's currency units. Volatilities are annualized decimals.

```json
{
  "symbol": "AAPL",
  "direction": "long | short",
  "price": 344.87,
  "stop": 335.0,
  "risk": 100.0,
  "iv": 0.3012,
  "hv": 0.2905,
  "sessions": 1.0,
  "gap_sigmas": 2.0,
  "stop_distance": 9.87,
  "one_sigma": 6.5434,
  "gap_move": 13.0868,
  "loss_per_share": 13.0868,
  "carry_shares": 7,
  "shares": 20,
  "gap_loss": 261.74,
  "iv_hv_ratio": 1.0368,
  "verdict": "CARRY | REDUCE | NO CARRY | SIZE",
  "as_of": "2026-11-20",
  "hold_end": "2026-11-23",
  "dividend_checked": true,
  "ex_dividend_date": "2026-12-18",
  "dividend_per_share": 1.8311,
  "dividend_in_hold": false,
  "dividend_owed": null,
  "borrow_status": "available | hard to borrow | not available",
  "shares_available": 6093985,
  "warnings": [],
  "source": "given | IB Gateway (live) | IB Gateway (frozen)"
}
```

- `loss_per_share` = max(`stop_distance`, `gap_move`), and `gap_move` = `gap_sigmas` × `one_sigma`.
- `shares` and `gap_loss` are null when no `--shares` was given; `verdict` is then `SIZE`.
- `hv` and `iv_hv_ratio` are null when no HV was available.
- `warnings` never change `verdict`. Consumers gate on `verdict`, not on `warnings`.
- `hold_end` is `as_of` plus `ceil(sessions)` weekdays. Exchange holidays aren't skipped.
- The short-side fields (`dividend_checked` through `shares_available`) are null for a long.
- For a short, `dividend_checked` false or `borrow_status` null means that check had no data.
  A warning says so.
- `ex_dividend_date` null with `dividend_checked` true means the broker reports no scheduled
  dividend. `dividend_in_hold` is true when `as_of < ex_dividend_date <= hold_end`.
- `dividend_owed` is set only when the ex-date is inside the hold and `shares` was given.

## 52-week-high scan

Every stock (funds excluded) within `within_pct` % of its 52-week high, closest to the high
first. The data comes from one Finviz Elite export (#69).

**Written by:** `tradekit scan --near-high PCT --json` (stdout only; never stored)

```json
{
  "within_pct": 5.0,
  "min_price": 2.0,
  "max_price": null,
  "min_avg_volume": 500000,
  "count": 141,
  "results": [
    {
      "ticker": "PTC",
      "name": "PTC Inc",
      "sector": "Technology",
      "industry": "Software - Application",
      "price": 196.18,
      "change_pct": -0.34,
      "off_high_pct": -0.49,
      "high_52w": 197.15,
      "off_low_pct": 38.2,
      "low_52w": 141.95,
      "market_cap_m": 21388.66,
      "avg_volume": 1234000,
      "rvol": 0.77
    }
  ],
  "source": "finviz elite"
}
```

- `off_high_pct` is the percentage distance from the 52-week high: always `<= 0`, and `0` means
  at the high. `results` is sorted by it, highest first. Rows without a value are dropped,
  never reported as 0.
- `high_52w` and `low_52w` are the 52-week high and low **prices**, derived from `price` and the
  two distances. Finviz reports `(price - level) / level * 100`, so
  `level = price / (1 + distance / 100)`, rounded to cents. `off_low_pct` is the distance above the 52-week low
  (`>= 0`). A missing distance gives `null` for its price, never 0.
- `change_pct` is today's change in percent (`-0.34` = −0.34%), not a fraction.
- `avg_volume` is in **shares**. The export reports thousands, and tradekit converts them.
  `market_cap_m` stays in **millions**, as exported.
- `min_price` and `min_avg_volume` are the floors applied. `min_avg_volume` is `--min-volume`
  when given, otherwise the screener's `min_avg_volume`. `max_price` is null unless
  `--max-price` was given.
- `count` equals `len(results)`. An empty `results` means no stock qualified. A Finviz failure
  or a missing `FINVIZ_AUTH_TOKEN` exits non-zero instead and emits no JSON.

## Per-ticker Finviz export

One ticker's Finviz Elite `/export/stock` CSV: price history at any timeframe and range, or the
options chain, latest filings, short interest or financial statements (#69).

**Written by:** `tradekit finviz-export TICKER` (stdout, or a CSV file with `--out`; never cached)
**Python:** `FinvizEliteProvider.get_stock_export(ticker, view=, timeframe=, date_range=)`

```bash
tradekit finviz-export MSFT -p d -r ytd            # year-to-date daily bars, CSV on stdout
tradekit finviz-export AAL -p i15 -r d5 --out aal.csv
tradekit finviz-export AAL --view options --json   # options chain as JSON records
```

| `--view` | Finviz `ty` | `--timeframe` / `--range` |
|---|---|---|
| `history` (default) | omitted | allowed |
| `options` | `oc` | refused |
| `filings` | `lf` | refused |
| `short-interest` | `si` | refused |
| `statements` | `statements` | refused |

- `--timeframe` / `-p` is Finviz's `p`: `d` (default), `w`, `m`, `i1`, `i2`, `i3`, `i5`, `i10`,
  `i15`, `i30` (minutes), `h`, `h2`, `h4` (hours).
- `--range` / `-r` is Finviz's `r`: `d1`, `d5`, `m1`, `m3`, `m6`, `ytd`, `y1`, `y2`, `y5`, `max`.
  Without it Finviz returns all available history (daily and weekly about 10 years).
- **Columns are Finviz's own headers**, passed through unchanged; this is not a tradekit schema.
  `--json` is `df.to_json(orient="records")`: one object per CSV row.

### What tradekit refuses, and why

Finviz answers several bad requests with *other data* rather than an error, so each is refused
before any request (exit 2, nothing fetched):

- **A ticker list** (`MSFT,AAPL`): only the first symbol would be exported.
- **An unknown view, timeframe or range**: an unknown `ty` returns price history and an
  unknown `p` returns daily bars.
- **`--timeframe` or `--range` with any view but `history`**: on the options chain, filings
  and short-interest views an invalid `p` or `r` returns price history instead of the view.

After the request, a non-history view that came back with Date/Open/High/Low/Close/Volume
headers is reported as an error (exit 1), never printed as if it were that view. The statements
sub-section parameters (`e`, `s`, `growth`) are not sent; a malformed one is an HTTP 400, which
is also reported as an error. A missing `FINVIZ_AUTH_TOKEN` exits 1; a throttle exits 3, like
every Finviz command.
