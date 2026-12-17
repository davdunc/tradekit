"""The Step Functions handlers, run locally against an in-memory S3 and a fake Massive."""

import datetime as dt
import gzip
import importlib.util
import json
import pathlib
import sys

import pytest
from botocore.exceptions import ClientError

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "infra" / "rs-filter" / "src" / "handlers.py"


class FakeS3:
    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def head_object(self, Bucket, Key):  # noqa: N803
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")

    def put_object(self, Bucket, Key, Body, ContentType=None, ContentEncoding=None):  # noqa: N803
        self.objects[Key] = Body

    def get_object(self, Bucket, Key):  # noqa: N803
        body = self.objects[Key]
        return {"Body": type("B", (), {"read": lambda self: body})()}


@pytest.fixture
def handlers(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("BUCKET", "test-bucket")
    sys.path.insert(0, str(ROOT / "src" / "tradekit" / "analysis"))  # rs_filter.py, as `make build` copies it
    spec = importlib.util.spec_from_file_location("rs_handlers", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod._s3 = FakeS3()
    yield mod
    sys.path.remove(str(ROOT / "src" / "tradekit" / "analysis"))


def _grouped(day: str, i: int) -> dict:
    spy = 100 + 0.1 * i
    lead = 50 * (1.01**i)
    lag = 50 * (0.99**i)
    rows = [
        {"T": "SPY", "o": spy, "h": spy * 1.01, "l": spy * 0.99, "c": spy, "v": 5e7},
        {"T": "LEAD", "o": lead, "h": lead * 1.01, "l": lead * 0.99, "c": lead, "v": 5e6},
        {"T": "LAGG", "o": lag, "h": lag * 1.01, "l": lag * 0.99, "c": lag, "v": 5e6},
    ]
    return {"results": [] if dt.date.fromisoformat(day) == dt.date(2026, 11, 26) else rows}  # Thanksgiving


def test_plan_fetch_compute(handlers, monkeypatch):
    calls = []

    def fake_get(path, params=None, *, url=None, attempts=3):
        calls.append(path)
        if "/grouped/" in path:
            day = path.rsplit("/", 1)[1]
            return _grouped(day, calls.count(path) + len(calls))
        if path == "/v3/reference/splits":
            return {"results": [{"ticker": "SPLT"}]}
        if path == "/v3/reference/tickers":
            return {"results": [{"ticker": "LEAD"}, {"ticker": "LAGG"}]}
        raise AssertionError(path)

    monkeypatch.setattr(handlers, "_get", fake_get)
    plan = handlers.plan_sessions({"mode": "eod", "sessions": 60, "asof": "2026-12-11"})
    assert plan["days"][-1] == "2026-12-11" and len(plan["to_fetch"]) == len(plan["days"])

    for day in plan["to_fetch"]:
        handlers.fetch_day({"day": day})
    assert handlers.fetch_day({"day": plan["days"][0]})["cached"] is True  # idempotent
    replan = handlers.plan_sessions({"mode": "eod", "sessions": 60, "asof": "2026-12-11"})
    assert replan["to_fetch"] == []

    summary = handlers.compute({**replan, "params": {"min_dollar_volume": 0}, "top": 5})
    assert summary["leaders"] == ["LEAD"]
    assert summary["laggards"] == ["LAGG"]
    stored = json.loads(handlers._s3.objects["rs-filter/results/latest.json"])
    day0 = json.loads(gzip.decompress(handlers._s3.objects[f"grouped/{plan['days'][-1]}.json.gz"]))
    assert {"T", "o", "h", "l", "c", "v"} <= set(day0[0])  # distill's raw format, shared cache
    assert stored["session"] == "2026-12-11"
    assert "apiKey" not in json.dumps(stored)
    holiday = json.loads(gzip.decompress(handlers._s3.objects["grouped/2026-11-26.json.gz"]))
    assert holiday == []


def test_publish_without_webhook_is_a_noop(handlers, monkeypatch):
    monkeypatch.delenv("SLACK_SECRET_ID", raising=False)
    summary = {
        "mode": "eod",
        "session": "2026-12-11",
        "benchmark_pct_today": 0.25,
        "benchmark_pct_n": -3.1,
        "scored": 2,
        "leaders": ["LEAD"],
        "laggards": [],
        "result_key": "k",
    }
    assert handlers.publish({"summary": summary})["published"] is False
    assert handlers.notify_failure({"error": {"Error": "MassiveError"}})["published"] is False
