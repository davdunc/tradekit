"""tradekit putcall: daily put/call ratios from Massive's option chain, stored in SQLite.

Offline: ``requests.get`` is faked with the two pages in
``fixtures/massive/spx_chain_snapshot.json``, shaped like Massive's ``GET /v3/snapshot/options/I:SPX``
response as the Starter options plan returned it on 2026-12-18 (no quotes or trades; ``day``
holds only ``previous_close`` and ``volume`` for a contract that hasn't traded).
"""

import datetime as dt
import json
import pathlib
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from tradekit import cli as cli_mod
from tradekit.analysis.putcall import PutCallError, compute_putcall, moving_average, session_of
from tradekit.config import ET
from tradekit.data import massive_rest, putcall_store
from tradekit.data.massive_rest import MassiveREST

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "massive" / "spx_chain_snapshot.json"
TEST_BASE = "https://massive.test"
AFTER_CLOSE = dt.datetime(2026, 12, 18, 17, 20, tzinfo=ET)  # a Friday


def pages():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["pages"]


def results():
    return [r for p in pages() for r in p["results"]]


@pytest.fixture(autouse=True)
def isolated_db(monkeypatch, tmp_path):
    db = tmp_path / "putcall.sqlite"
    monkeypatch.setenv("TRADEKIT_PUTCALL_DB", str(db))
    return db


# ----- computation -----


def test_whole_chain_and_front_expiry_ratios():
    row = compute_putcall(results(), underlying="spx")
    assert row["session_date"] == "2026-12-18"
    assert row["underlying"] == "SPX"
    assert (row["put_volume"], row["call_volume"]) == (25_000, 21_000)
    assert row["volume_ratio"] == pytest.approx(25_000 / 21_000, abs=1e-4)
    assert (row["put_oi"], row["call_oi"]) == (125_854, 91_000)
    assert row["oi_ratio"] == pytest.approx(125_854 / 91_000, abs=1e-4)
    # The front expiry is the 0DTE SPXW; the untraded SPX 200 put counts toward its OI.
    assert row["front_expiry"] == "2026-12-18"
    assert (row["front_put_volume"], row["front_call_volume"]) == (20_000, 16_000)
    assert row["front_volume_ratio"] == 1.25
    assert (row["front_put_oi"], row["front_call_oi"]) == (66_854, 40_000)
    assert row["contracts"] == 9


def test_session_is_the_new_york_date_of_the_latest_update():
    day, when = session_of(results())
    assert day == dt.date(2026, 12, 18)
    assert (when.hour, when.minute) == (16, 14)


def test_untraded_snapshot_has_no_session():
    untraded = [r for r in results() if not r["day"]["volume"]]
    with pytest.raises(PutCallError, match="session is unknown"):
        compute_putcall(untraded, underlying="SPX")


def test_empty_snapshot_is_an_error():
    with pytest.raises(PutCallError, match="no contracts"):
        compute_putcall([], underlying="SPX")


def test_no_calls_gives_no_ratio_rather_than_a_division_error():
    puts_only = [r for r in results() if r["details"]["contract_type"] == "put"]
    with pytest.raises(PutCallError, match="no call volume"):
        compute_putcall(puts_only, underlying="SPX")


def test_other_contract_types_count_on_neither_side():
    rows = results() + [{**results()[0], "details": {**results()[0]["details"], "contract_type": "other"}}]
    assert compute_putcall(rows, underlying="SPX")["put_volume"] == 25_000


def test_moving_average_waits_for_a_full_window():
    assert moving_average([1.0, 2.0, 3.0, None, 5.0, 6.0], 3) == [None, None, 2.0, None, None, None]
    assert moving_average([1.0, 1.0, 2.0, 2.0], 2) == [None, 1.0, 1.5, 2.0]


# ----- client paging -----


class FakeResponse:
    def __init__(self, payload, url):
        self.status_code, self._payload, self.url, self.reason = 200, payload, url, "OK"

    def json(self):
        return self._payload


def fake_massive(monkeypatch, *, holidays=()):
    calls = []
    chain = pages()

    def get(url, params=None, timeout=None):
        calls.append(url)
        if url.endswith("/v1/marketstatus/upcoming"):
            return FakeResponse(list(holidays), url)
        payload = chain[0] if "cursor" not in url else chain[1]
        return FakeResponse(payload, url)

    monkeypatch.setattr(massive_rest.requests, "get", get)
    return calls


def client():
    return MassiveREST(api_key="test-key", limiter=SimpleNamespace(acquire=lambda: None), base_url=TEST_BASE)


def test_option_snapshot_follows_every_page_under_the_index_prefix(monkeypatch):
    calls = fake_massive(monkeypatch)
    rows, n = client().option_snapshot("spx")
    assert n == 2 and len(rows) == 9
    assert calls[0] == f"{TEST_BASE}/v3/snapshot/options/I:SPX"


# ----- store -----


def row(session="2026-12-18", ratio=1.19):
    r = compute_putcall(results(), underlying="SPX")
    return {**r, "session_date": session, "volume_ratio": ratio, "pages": 2, "source": "test"}


def test_a_stored_session_is_kept_unless_replaced(isolated_db):
    assert putcall_store.save(row(ratio=1.0)) is True
    assert putcall_store.save(row(ratio=2.0)) is False
    assert putcall_store.history("SPX")[0]["volume_ratio"] == 1.0
    assert putcall_store.save(row(ratio=2.0), replace=True) is True
    assert putcall_store.history("spx")[0]["volume_ratio"] == 2.0


def test_history_is_the_latest_days_oldest_first(isolated_db):
    for d in ("2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17"):
        putcall_store.save(row(session=d))
    assert [r["session_date"] for r in putcall_store.history("SPX", days=2)] == ["2026-12-16", "2026-12-17"]


# ----- CLI -----


def run(monkeypatch, args, *, now=AFTER_CLOSE, holidays=()):
    fake_massive(monkeypatch, holidays=holidays)
    monkeypatch.setattr(cli_mod, "now_et", lambda: now)
    monkeypatch.setattr(massive_rest, "MassiveREST", lambda **kw: client())
    return CliRunner().invoke(cli_mod.cli, ["putcall", *args])


def test_record_stores_once_and_is_idempotent(monkeypatch, isolated_db):
    first = run(monkeypatch, ["record", "SPX"])
    assert first.exit_code == 0, first.output
    assert "SPX 2026-12-18: volume P/C 1.19" in first.output and "stored." in first.output
    again = run(monkeypatch, ["record", "SPX"])
    assert again.exit_code == 0 and "already stored, kept" in again.output
    assert len(putcall_store.history("SPX")) == 1


def test_record_refuses_before_the_volume_is_final(monkeypatch, isolated_db):
    result = run(monkeypatch, ["record", "SPX"], now=AFTER_CLOSE.replace(hour=15, minute=50))
    assert result.exit_code != 0 and "isn't final until 16:30 ET" in result.output
    assert putcall_store.history("SPX") == []


def test_no_save_works_intraday_and_stores_nothing(monkeypatch, isolated_db):
    result = run(monkeypatch, ["record", "SPX", "--no-save", "--json"], now=AFTER_CLOSE.replace(hour=11))
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)[0]["oi_ratio"] == pytest.approx(1.383, abs=1e-3)
    assert putcall_store.history("SPX") == []


def test_weekends_and_holidays_are_skipped_without_failing(monkeypatch, isolated_db):
    saturday = run(monkeypatch, ["record"], now=AFTER_CLOSE + dt.timedelta(days=1))
    assert saturday.exit_code == 0 and "Saturday; nothing to record" in saturday.output
    christmas = dt.datetime(2026, 12, 25, 17, 20, tzinfo=ET)
    holiday = [{"date": "2026-12-25", "exchange": "NYSE", "name": "Christmas", "status": "closed"}]
    closed = run(monkeypatch, ["record"], now=christmas, holidays=holiday)
    assert closed.exit_code == 0 and "market closed (Christmas)" in closed.output


def test_a_catch_up_run_on_a_closed_morning_exits_0(monkeypatch, isolated_db):
    saturday_morning = dt.datetime(2026, 12, 19, 9, 5, tzinfo=ET)  # Persistent= catch-up of Friday's run
    result = run(monkeypatch, ["record"], now=saturday_morning)
    assert result.exit_code == 0 and "Saturday; nothing to record" in result.output


def test_a_stale_snapshot_is_not_stored_under_today(monkeypatch, isolated_db):
    monday = dt.datetime(2026, 12, 21, 17, 20, tzinfo=ET)  # snapshot still shows Friday's session
    result = run(monkeypatch, ["record", "SPX"], now=monday)
    assert result.exit_code == 1
    assert "snapshot is for the 2026-12-18 session, not 2026-12-21" in result.output
    assert putcall_store.history("SPX") == []


def test_show_prints_the_history_with_averages(monkeypatch, isolated_db):
    days = [f"2026-12-{d:02d}" for d in (1, 2, 3, 4, 7, 8, 9, 10, 11, 14, 15, 16)]
    for i, d in enumerate(days):
        putcall_store.save(row(session=d, ratio=1.0 + i / 10))
    result = CliRunner().invoke(cli_mod.cli, ["putcall", "show", "SPX", "--days", "3", "--json"])
    rows = json.loads(result.stdout)
    assert [r["session_date"] for r in rows] == days[-3:]
    assert rows[-1]["volume_ratio_ma5"] == pytest.approx(sum(1.0 + i / 10 for i in range(7, 12)) / 5)
    assert rows[-1]["volume_ratio_ma10"] == pytest.approx(sum(1.0 + i / 10 for i in range(2, 12)) / 10)
    table = CliRunner().invoke(cli_mod.cli, ["putcall", "show"])
    assert "| 2026-12-16 | 2.10 |" in table.output


def test_show_with_nothing_stored_says_how_to_start(isolated_db):
    result = CliRunner().invoke(cli_mod.cli, ["putcall", "show"])
    assert "No SPX put/call rows stored yet" in result.output
