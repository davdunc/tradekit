"""Lambda handlers for the RS-filter Step Functions workflow (see ../README.md).

Four small, idempotent steps. The math lives in ``rs_filter.py``, a copy of
``tradekit/analysis/rs_filter.py`` made by ``make build``, so the cloud run and ``tradekit rsfilter``
use one implementation. Only stdlib + boto3 + pandas (AWS SDK for pandas layer) are imported.

Secrets: the Massive API key is read from Secrets Manager (``MASSIVE_SECRET_ID``) at cold start and
never logged; errors log the exception type only (CWE-209). The key travels as a query parameter,
so URLs are never logged either.
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import boto3
from botocore.exceptions import ClientError

log = logging.getLogger()
log.setLevel(logging.INFO)

NY = ZoneInfo("America/New_York")
BASE = "https://api.polygon.io"
BUCKET = os.environ.get("BUCKET", "")
PREFIX = os.environ.get("PREFIX", "rs-filter")
# Whole-market grouped daily bars are shared with falcon-distill (falcon-actions stack): same key
# (grouped/{day}.json.gz), same body (Massive's raw `results` list, gzip), empty list = holiday.
GROUPED_BUCKET = os.environ.get("GROUPED_BUCKET") or BUCKET
_s3 = boto3.client("s3")
_key_cache: dict[str, str] = {}


# ── Massive (Polygon) REST, stdlib only ──────────────────────────────────────


def _api_key() -> str:
    if "k" not in _key_cache:
        raw = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["MASSIVE_SECRET_ID"])["SecretString"]
        try:  # either a plain string or {"MASSIVE_API_KEY": "..."}
            doc = json.loads(raw)
            raw = doc.get("MASSIVE_API_KEY") or doc.get("POLYGON_API_KEY") or "" if isinstance(doc, dict) else raw
        except json.JSONDecodeError:
            pass
        _key_cache["k"] = raw.strip()
    return _key_cache["k"]


class MassiveError(RuntimeError):
    pass


def _get(path: str, params: dict | None = None, *, url: str | None = None, attempts: int = 3) -> dict:
    """GET with the key appended. 429/5xx back off and retry; 403 and other 4xx fail at once."""
    if url is None:
        url = f"{BASE}{path}?{urllib.parse.urlencode({**(params or {}), 'apiKey': _api_key()})}"
    elif "apiKey=" not in url:
        url += ("&" if "?" in url else "?") + f"apiKey={_api_key()}"
    for i in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and i < attempts - 1:
                time.sleep(2 ** (i + 1))
                continue
            raise MassiveError(f"Massive HTTP {e.code} on {path or 'next_url'}") from None
        except urllib.error.URLError as e:
            if i < attempts - 1:
                time.sleep(2 ** (i + 1))
                continue
            raise MassiveError(f"Massive {type(e).__name__} on {path or 'next_url'}") from None
    raise MassiveError("unreachable")


# ── S3 helpers ───────────────────────────────────────────────────────────────


def _day_key(day: str) -> str:
    return f"grouped/{day}.json.gz"  # falcon-distill's key, in GROUPED_BUCKET


def _exists(key: str, bucket: str | None = None) -> bool:
    try:
        _s3.head_object(Bucket=bucket or BUCKET, Key=key)
        return True
    except ClientError:
        return False


def _put_json(key: str, obj, *, gz: bool = False, bucket: str | None = None) -> None:
    body = json.dumps(obj, separators=(",", ":")).encode()
    extra = {"ContentEncoding": "gzip"} if gz else {}
    if gz:
        body = gzip.compress(body)
    _s3.put_object(Bucket=bucket or BUCKET, Key=key, Body=body, ContentType="application/json", **extra)


def _get_json(key: str, *, gz: bool = False, bucket: str | None = None):
    body = _s3.get_object(Bucket=bucket or BUCKET, Key=key)["Body"].read()
    return json.loads(gzip.decompress(body) if gz else body)


# ── Step 1: plan ─────────────────────────────────────────────────────────────


def plan_sessions(event, _ctx=None) -> dict:
    """Weekdays to have on hand: ``sessions`` + a holiday margin, ending the day before ``asof``.

    Input: ``{"sessions": 50, "mode": "premarket"|"eod", "asof": "YYYY-MM-DD"?}``. In ``eod`` mode
    the session being closed is included. Returns the full date list and the subset still to fetch.
    """
    mode = event.get("mode", "premarket")
    asof = dt.date.fromisoformat(event["asof"]) if event.get("asof") else dt.datetime.now(NY).date()
    sessions = int(event.get("sessions", 50))
    day = asof if mode == "eod" else asof - dt.timedelta(days=1)
    days: list[str] = []
    while len(days) < sessions + max(5, sessions // 5):  # ~1 holiday per 20 sessions, plus slack
        if day.weekday() < 5:
            days.append(day.isoformat())
        day -= dt.timedelta(days=1)
    days.reverse()
    missing = [d for d in days if not _exists(_day_key(d), GROUPED_BUCKET)]
    return {**event, "mode": mode, "asof": asof.isoformat(), "days": days, "to_fetch": missing}


# ── Step 2: fetch one grouped day (Map item) ─────────────────────────────────


def fetch_day(event, _ctx=None) -> dict:
    """Store one session's whole-market daily bars. Idempotent; a holiday stores an empty list."""
    day = event["day"]
    key = _day_key(day)
    if _exists(key, GROUPED_BUCKET):
        return {"day": day, "rows": None, "cached": True}
    rows = _get(f"/v2/aggs/grouped/locale/us/market/stocks/{day}", {"adjusted": "true"}).get("results") or []
    today = dt.datetime.now(NY).date().isoformat()
    if day < today or rows:  # same rule as distill: cache holidays, never an empty today
        _put_json(key, rows, gz=True, bucket=GROUPED_BUCKET)
    return {"day": day, "rows": len(rows), "cached": False}


# ── Step 3: compute ──────────────────────────────────────────────────────────


def _universe() -> set[str]:
    """Active common stocks and ADRs, cached in S3 for the day."""
    key = f"{PREFIX}/universe/{dt.datetime.now(NY).date().isoformat()}.json"
    if _exists(key):
        return set(_get_json(key))
    out: list[str] = []
    for kind in ("CS", "ADRC"):
        page = _get("/v3/reference/tickers", {"market": "stocks", "type": kind, "active": "true", "limit": 1000})
        out += [r["ticker"] for r in page.get("results") or []]
        for _ in range(20):
            if not page.get("next_url"):
                break
            page = _get("", url=page["next_url"])
            out += [r["ticker"] for r in page.get("results") or []]
    _put_json(key, sorted(set(out)))
    return set(out)


def _snapshot_rows(today: str) -> list[dict]:
    j = _get("/v2/snapshot/locale/us/markets/stocks/tickers")
    rows = []
    for t in j.get("tickers") or []:
        day, mn, last = t.get("day") or {}, t.get("min") or {}, t.get("lastTrade") or {}
        price = last.get("p") or mn.get("c") or day.get("c")
        if price:
            rows.append(
                {
                    "ticker": t.get("ticker"),
                    "date": today,
                    "high": max(day.get("h") or 0, price),
                    "low": min(day.get("l") or price, price),
                    "close": price,
                    "volume": day.get("v") or mn.get("av") or 0,
                }
            )
    return rows


def compute(event, _ctx=None) -> dict:
    """Run the filter over the stored sessions (+ the live snapshot in premarket mode); store results."""
    import pandas as pd
    from rs_filter import RSFilterParams, compute_rs_filter

    p = RSFilterParams(**(event.get("params") or {}))
    frames = []
    for day in event["days"]:
        key = _day_key(day)
        rows = _get_json(key, gz=True, bucket=GROUPED_BUCKET) if _exists(key, GROUPED_BUCKET) else []
        if rows:
            cols = {"T": "ticker", "h": "high", "l": "low", "c": "close", "v": "volume"}
            df = pd.DataFrame(rows).rename(columns=cols)[list(cols.values())]
            df["date"] = day
            frames.append(df)
    frames = frames[-p.sessions_needed :]
    if len(frames) < p.sessions_needed:
        raise MassiveError(f"only {len(frames)} sessions stored, need {p.sessions_needed}")
    bars = pd.concat(frames, ignore_index=True)
    if event.get("mode") == "premarket" and event.get("live", True):
        bars = pd.concat([bars, pd.DataFrame(_snapshot_rows(event["asof"]))], ignore_index=True)
    # Cached grouped files written before a split are never re-adjusted (a 1:10 reverse split reads as
    # +900%), so names with a split inside the window are left out.
    since = min(event["days"])
    page = _get("/v3/reference/splits", {"execution_date.gte": since, "limit": 1000})
    split = {r["ticker"] for r in page.get("results") or []}
    for _ in range(20):
        if not page.get("next_url"):
            break
        page = _get("", url=page["next_url"])
        split |= {r["ticker"] for r in page.get("results") or []}
    bars = bars[~bars["ticker"].isin(split - {p.benchmark})]
    if not event.get("include_etfs"):
        bars = bars[bars["ticker"].isin(_universe() | {p.benchmark})]
    result = compute_rs_filter(bars, p)

    top = int(event.get("top", 25))

    def rows(df):
        return [
            {"ticker": t, **{k: None if pd.isna(v) else round(float(v), 4) for k, v in r.items()}}
            for t, r in df.iterrows()
        ]

    out = {
        "asof": event["asof"],
        "mode": event.get("mode"),
        "session": result.attrs["session"],
        "benchmark": result.attrs["benchmark"],
        "benchmark_pct_today": round(result.attrs["benchmark_pct_today"], 4),
        "benchmark_pct_n": round(result.attrs["benchmark_pct_n"], 4),
        "params": result.attrs["params"],
        "scored": int(len(result)),
        "excluded_splits": len(split),
        "leaders": rows(result[result["signal"] == 1].head(top)),
        "laggards": rows(result[result["signal"] == -1].sort_values("score").head(top)),
    }
    key = f"{PREFIX}/results/{event['asof']}/{event.get('mode', 'premarket')}.json"
    _put_json(key, out)
    _put_json(f"{PREFIX}/results/latest.json", out)
    return {
        "result_key": key,
        "session": out["session"],
        "scored": out["scored"],
        "leaders": [r["ticker"] for r in out["leaders"]],
        "laggards": [r["ticker"] for r in out["laggards"]],
        "benchmark_pct_today": out["benchmark_pct_today"],
        "benchmark_pct_n": out["benchmark_pct_n"],
        "mode": out["mode"],
    }


# ── Step 4: publish ──────────────────────────────────────────────────────────


def _slack(text: str) -> dict:
    """chat.postMessage with the account's existing Slack secret ({bot_token, channel})."""
    secret = os.environ.get("SLACK_SECRET_ID")
    if not secret:
        return {"published": False, "reason": "no SLACK_SECRET_ID"}
    cfg = json.loads(boto3.client("secretsmanager").get_secret_value(SecretId=secret)["SecretString"])
    token, channel = cfg.get("bot_token") or cfg.get("SLACK_BOT_TOKEN"), cfg.get("channel")
    if not token or not channel:
        log.error("slack secret missing bot_token/channel; keys %s", sorted(cfg))  # names only
        return {"published": False, "reason": "slack secret incomplete"}
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        data=json.dumps({"channel": channel, "text": text}).encode(),
        headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            body = json.load(r)
    except urllib.error.URLError as e:
        log.error("slack publish failed: %s", type(e).__name__)
        return {"published": False, "reason": type(e).__name__}
    return {"published": bool(body.get("ok")), "reason": body.get("error"), "ts": body.get("ts")}


def publish(event, _ctx=None) -> dict:
    """Post the leader / laggard tickers to Slack. Tickers and % values only."""
    s = event["summary"] if "summary" in event else event
    return _slack(
        f":bar_chart: `[rs-filter]` {s['mode']} · session {s['session']} · SPY today "
        f"{s['benchmark_pct_today']:+.2f}% / 5-session {s['benchmark_pct_n']:+.2f}% · {s['scored']} scored\n"
        f"• leaders: {', '.join(s['leaders'][:15]) or 'none'}\n"
        f"• laggards: {', '.join(s['laggards'][:15]) or 'none'}\n"
        f"• full table: s3://{BUCKET}/{s['result_key']}"
    )


def notify_failure(event, _ctx=None) -> dict:
    """Catch-all: post the failed run's error type (never the message) to Slack."""
    err = (event.get("error") or {}).get("Error", "Unknown")
    return _slack(f":red_circle: `[rs-filter]` {event.get('mode', '?')} run for {event.get('asof', '?')} FAILED: {err}")
