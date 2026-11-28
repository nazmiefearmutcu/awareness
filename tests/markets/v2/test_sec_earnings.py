"""SEC-confirmed earnings (8-K item 2.02, XBRL EPS), the collector, and GET /earnings/history/{symbol}.

Fixtures are real SEC payloads under tests/markets/fixtures/v2/sec (submissions trimmed to the most recent
60 filings; the EPS concept is complete). Nothing here touches the network.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from awareness.markets.app import create_app
from awareness.markets.calendar.corp_merge import upsert_merged
from awareness.markets.calendar.corporate import corp_event_id
from awareness.markets.calendar.sec_earnings import (
    CURSOR_KEY,
    MAX_SYMBOLS_PER_RUN,
    SecEarningsCollector,
    _next_batch,
    build_earnings_events,
    parse_eps_concept,
    reported_dates,
    time_of_day,
)
from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError, FetchResult
from awareness.markets.models import CorpEvent, ProviderRef
from awareness.markets.routes.earnings import normalise_symbol
from awareness.markets.store import MarketsStore

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
SEC_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "sec"
TICKERS_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "sec_company_tickers.json"
AAPL_CIK = 320193
MSFT_CIK = 789019
AAPL_SEC_URL = "https://www.sec.gov/Archives/edgar/data/320193/000032019326000024/aapl-20261102.htm"
AAPL_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK0000320193.json"
AAPL_EPS_URL = (
    "https://data.sec.gov/api/xbrl/companyconcept/CIK0000320193/us-gaap/EarningsPerShareDiluted.json"
)
MSFT_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK0000789019.json"
MSFT_EPS_URL = (
    "https://data.sec.gov/api/xbrl/companyconcept/CIK0000789019/us-gaap/EarningsPerShareDiluted.json"
)


def _fixture_bytes(name: str) -> bytes:
    return (SEC_FIXTURES / name).read_bytes()


def _fixture_json(name: str) -> dict[str, Any]:
    return json.loads(_fixture_bytes(name))


def _aapl() -> dict[str, Any]:
    return _fixture_json("AAPL_submissions.json")


def _msft() -> dict[str, Any]:
    return _fixture_json("MSFT_submissions.json")


def _eps_rows(name: str) -> list[dict[str, Any]]:
    return parse_eps_concept(_fixture_json(name))


def _submissions(rows: list[dict[str, Any]], name: str = "Test Co") -> dict[str, Any]:
    columns = ["form", "filingDate", "acceptanceDateTime", "items", "accessionNumber", "primaryDocument"]
    recent = {c: [r.get(c) for r in rows] for c in columns}
    return {"name": name, "filings": {"recent": recent}}


def _filing(
    form: str, filed: str, accepted: str, items: str, accession: str, document: str = "x.htm"
) -> dict[str, Any]:
    return {
        "form": form,
        "filingDate": filed,
        "acceptanceDateTime": accepted,
        "items": items,
        "accessionNumber": accession,
        "primaryDocument": document,
    }


def _quarter(start: str, end: str, filed: str, val: float, fy: int, fp: str, accn: str) -> dict[str, Any]:
    return {
        "start": start,
        "end": end,
        "val": val,
        "filed": filed,
        "fy": fy,
        "fp": fp,
        "accn": accn,
        "form": "10-Q",
    }


def _concept(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"units": {"USD/shares": rows}}


def _event_for(events: list[CorpEvent], day: date) -> CorpEvent:
    matches = [e for e in events if e.date == day]
    assert len(matches) == 1, f"expected one event on {day}, got {len(matches)}"
    return matches[0]


# ── 8-K item 2.02 detection ─────────────────────────────────────────────────


def test_reported_dates_finds_aapl_2026_11_02_release() -> None:
    found = reported_dates(_aapl(), since=date(2026, 1, 1))
    assert found == [
        (date(2026, 7, 30), datetime(2026, 7, 30, 20, 30, 28, tzinfo=UTC), "0000320193-26-000018"),
        (date(2026, 11, 2), datetime(2026, 11, 2, 21, 30, 23, tzinfo=UTC), "0000320193-26-000024"),
    ]


def test_reported_dates_respects_since() -> None:
    assert [d for d, _, _ in reported_dates(_aapl(), since=date(2026, 11, 1))] == [date(2026, 11, 2)]


def test_reported_dates_ignores_filings_without_item_202() -> None:
    subs = _submissions(
        [
            _filing("8-K", "2026-05-05", "2026-05-05T20:05:00.000Z", "9.01", "0000000001-26-000001"),
            _filing("10-Q", "2026-05-06", "2026-05-06T20:05:00.000Z", "2.02", "0000000001-26-000002"),
            _filing("8-K", "2026-05-07", "2026-05-07T20:05:00.000Z", "5.02,9.01", "0000000001-26-000003"),
        ]
    )
    assert reported_dates(subs, since=date(2026, 1, 1)) == []


def test_reported_dates_includes_amendments_with_item_202() -> None:
    subs = _submissions(
        [_filing("8-K/A", "2026-05-05", "2026-05-05T20:05:00.000Z", "2.02", "0000000001-26-000004")]
    )
    assert [a for _, _, a in reported_dates(subs, since=date(2026, 1, 1))] == ["0000000001-26-000004"]


def test_reported_dates_skips_filing_without_acceptance_time() -> None:
    subs = _submissions([_filing("8-K", "2026-05-05", "", "2.02", "0000000001-26-000005")])
    assert reported_dates(subs, since=date(2026, 1, 1)) == []


# ── time of day ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("instant", "expected"),
    [
        (datetime(2026, 7, 30, 13, 29, tzinfo=UTC), "bmo"),  # 09:29 EDT
        (datetime(2026, 7, 30, 13, 30, tzinfo=UTC), "dmh"),  # 09:30 EDT
        (datetime(2026, 7, 30, 19, 59, tzinfo=UTC), "dmh"),  # 15:59 EDT
        (datetime(2026, 7, 30, 20, 0, tzinfo=UTC), "amc"),  # 16:00 EDT
        (datetime(2026, 11, 2, 14, 29, tzinfo=UTC), "bmo"),  # 09:29 EST after the DST change
        (datetime(2026, 11, 2, 21, 30, 23, tzinfo=UTC), "amc"),  # 16:30 EST
    ],
)
def test_time_of_day_uses_new_york_session_boundaries(instant: datetime, expected: str) -> None:
    assert time_of_day(instant) == expected


# ── EPS concept ─────────────────────────────────────────────────────────────


def test_aapl_quarterly_eps_rows_are_three_month_periods_only() -> None:
    rows = _eps_rows("AAPL_EarningsPerShareDiluted.json")
    recent = {r["fiscal_period"]: r for r in rows if r["fiscal_period"] in {"2026Q1", "2026Q2", "2026Q3"}}
    assert recent["2026Q1"]["val"] == 2.84 and recent["2026Q1"]["end"] == date(2025, 12, 27)
    assert recent["2026Q2"]["val"] == 2.01 and recent["2026Q2"]["start"] == date(2025, 12, 28)
    assert recent["2026Q3"]["val"] == 2.02 and recent["2026Q3"]["filed"] == date(2026, 7, 31)
    # the six-month year-to-date value (4.85) is not a quarter
    assert all(r["val"] != 4.85 for r in rows)


def test_aapl_derived_q4_is_fy_minus_three_quarters() -> None:
    rows = _eps_rows("AAPL_EarningsPerShareDiluted.json")
    q4 = [r for r in rows if r["fiscal_period"] == "2026Q4"]
    assert len(q4) == 1
    assert q4[0]["val"] == round(8.98 - 2.84 - 2.01 - 2.02, 4) == 2.11
    assert q4[0]["derived"] is True
    assert q4[0]["start"] == date(2026, 6, 28)
    assert q4[0]["end"] == date(2026, 9, 26)
    assert q4[0]["filed"] == date(2026, 11, 3)


def test_msft_derived_q4_matches_fy_arithmetic() -> None:
    rows = _eps_rows("MSFT_EarningsPerShareDiluted.json")
    q4 = [r for r in rows if r["fiscal_period"] == "2026Q4"]
    assert len(q4) == 1 and q4[0]["derived"] is True
    assert q4[0]["val"] == round(17.95 - 3.72 - 5.16 - 4.27, 4) == 4.8


def test_quarter_labels_follow_the_fiscal_calendar_of_the_period() -> None:
    rows = _eps_rows("MSFT_EarningsPerShareDiluted.json")
    labels = {r["end"]: r["fiscal_period"] for r in rows}
    assert labels[date(2026, 9, 30)] == "2027Q1"  # MSFT fiscal year ends June
    assert labels[date(2025, 9, 30)] == "2026Q1"


def test_comparative_rows_filed_long_after_their_period_get_no_label() -> None:
    rows = _eps_rows("MSFT_EarningsPerShareDiluted.json")
    old = [r for r in rows if r["end"] == date(2008, 9, 30)]
    assert old and old[0]["fiscal_period"] is None


def test_derived_q4_needs_three_contiguous_quarters() -> None:
    fy = _quarter("2025-01-01", "2025-12-31", "2026-02-10", 10.0, 2025, "FY", "k")
    q1 = _quarter("2025-01-01", "2025-03-31", "2025-05-01", 2.0, 2025, "Q1", "a")
    q2 = _quarter("2025-04-01", "2025-06-30", "2025-08-01", 2.5, 2025, "Q2", "b")
    q3 = _quarter("2025-07-01", "2025-09-30", "2025-11-01", 2.0, 2025, "Q3", "c")
    complete = parse_eps_concept(_concept([fy, q1, q2, q3]))
    assert [r["fiscal_period"] for r in complete if r["derived"]] == ["2025Q4"]
    assert [r["val"] for r in complete if r["derived"]] == [3.5]
    missing_q2 = parse_eps_concept(_concept([fy, q1, q3]))
    assert not [r for r in missing_q2 if r["derived"]]


def test_reported_q4_row_is_never_replaced_by_a_derived_one() -> None:
    fy = _quarter("2025-01-01", "2025-12-31", "2026-02-10", 10.0, 2025, "FY", "k")
    q1 = _quarter("2025-01-01", "2025-03-31", "2025-05-01", 2.0, 2025, "Q1", "a")
    q2 = _quarter("2025-04-01", "2025-06-30", "2025-08-01", 2.5, 2025, "Q2", "b")
    q3 = _quarter("2025-07-01", "2025-09-30", "2025-11-01", 2.0, 2025, "Q3", "c")
    q4 = _quarter("2025-10-01", "2025-12-31", "2026-02-10", 3.4, 2025, "Q4", "d")
    rows = parse_eps_concept(_concept([fy, q1, q2, q3, q4]))
    assert not [r for r in rows if r["derived"]]
    assert [r["val"] for r in rows if r["end"] == date(2025, 12, 31)] == [3.4]


def test_later_filings_of_a_period_do_not_change_its_value() -> None:
    q1 = _quarter("2025-01-01", "2025-03-31", "2025-05-01", 2.0, 2025, "Q1", "a")
    restated = _quarter("2025-01-01", "2025-03-31", "2026-05-01", 9.9, 2026, "Q1", "z")
    rows = parse_eps_concept(_concept([restated, q1]))
    assert [r["val"] for r in rows] == [2.0]


# ── events ──────────────────────────────────────────────────────────────────


def test_aapl_2026_11_02_event_fields_and_provenance() -> None:
    fetched = datetime(2026, 11, 29, 9, 0, tzinfo=UTC)
    events = build_earnings_events(
        "AAPL",
        AAPL_CIK,
        _aapl(),
        _eps_rows("AAPL_EarningsPerShareDiluted.json"),
        fetched_at=fetched,
        since=date(2026, 1, 1),
    )
    event = _event_for(events, date(2026, 11, 2))
    assert event.id == corp_event_id("earnings", "AAPL", date(2026, 11, 2))
    assert event.type == "earnings" and event.status == "reported"
    assert event.symbol == "AAPL" and event.company == "Apple Inc."
    assert event.time_of_day == "amc"
    assert event.datetime_utc == datetime(2026, 11, 2, 21, 30, 23, tzinfo=UTC)
    assert event.fields["sec_accession"] == "0000320193-26-000024"
    assert event.fields["sec_url"] == AAPL_SEC_URL
    assert event.fields["reported_at"] == "2026-11-02T21:30:23+00:00"
    assert event.fields["eps_actual"] == 2.11
    assert event.fields["fiscal_period"] == "2026Q4"
    assert event.fields["period_end"] == "2026-09-26"
    assert event.fields["eps_actual_derived"] is True
    assert event.sources == [
        ProviderRef(provider="sec", url=AAPL_SEC_URL, fetched_at=fetched, basis="native")
    ]


def test_aapl_2026_07_30_event_takes_the_q3_eps_actual() -> None:
    events = build_earnings_events(
        "AAPL",
        AAPL_CIK,
        _aapl(),
        _eps_rows("AAPL_EarningsPerShareDiluted.json"),
        fetched_at=NOW,
        since=date(2026, 1, 1),
    )
    event = _event_for(events, date(2026, 7, 30))
    assert event.fields["eps_actual"] == 2.02
    assert event.fields["fiscal_period"] == "2026Q3"
    assert event.fields["period_end"] == "2026-06-27"
    assert event.fields["eps_actual_derived"] is False


def test_msft_release_matched_to_its_quarter() -> None:
    events = build_earnings_events(
        "MSFT",
        MSFT_CIK,
        _msft(),
        _eps_rows("MSFT_EarningsPerShareDiluted.json"),
        fetched_at=NOW,
        since=date(2026, 1, 1),
    )
    event = _event_for(events, date(2026, 10, 28))
    assert event.time_of_day == "amc"
    assert event.company == "MICROSOFT CORP"
    assert event.fields["eps_actual"] == 4.92
    assert event.fields["fiscal_period"] == "2027Q1"
    assert event.fields["period_end"] == "2026-09-30"


def test_no_event_without_item_202_and_no_eps_without_a_match() -> None:
    subs = _submissions(
        [
            _filing("8-K", "2026-05-05", "2026-05-05T20:05:00.000Z", "9.01", "0000000001-26-000001"),
            _filing("8-K", "2026-06-02", "2026-06-02T20:05:00.000Z", "2.02,9.01", "0000000001-26-000002"),
        ]
    )
    # The Q1 row was first filed 55 days after the release: outside the 0..45 day window, so no EPS.
    q1 = _quarter("2026-01-01", "2026-03-31", "2026-07-27", 1.1, 2026, "Q1", "a")
    events = build_earnings_events(
        "TEST", 1, subs, parse_eps_concept(_concept([q1])), fetched_at=NOW, since=date(2026, 1, 1)
    )
    assert [e.date for e in events] == [date(2026, 6, 2)]
    assert "eps_actual" not in events[0].fields


def test_eps_is_matched_to_the_latest_quarter_that_ended_before_the_release() -> None:
    subs = _submissions(
        [_filing("8-K", "2026-05-05", "2026-05-05T20:05:00.000Z", "2.02", "0000000001-26-000003")]
    )
    earlier = _quarter("2026-01-01", "2026-03-31", "2026-05-05", 1.0, 2026, "Q1", "a")
    later = _quarter("2026-04-01", "2026-06-30", "2026-06-15", 0.5, 2026, "Q2", "b")  # ends after the release
    events = build_earnings_events(
        "TEST", 1, subs, parse_eps_concept(_concept([earlier, later])), fetched_at=NOW, since=date(2026, 1, 1)
    )
    assert events[0].fields["eps_actual"] == 1.0


def test_amendment_on_the_same_day_is_one_event() -> None:
    subs = _submissions(
        [
            _filing("8-K", "2026-05-05", "2026-05-05T20:05:00.000Z", "2.02", "0000000001-26-000010"),
            _filing("8-K/A", "2026-05-05", "2026-05-05T21:05:00.000Z", "2.02", "0000000001-26-000011"),
        ]
    )
    events = build_earnings_events("TEST", 1, subs, [], fetched_at=NOW, since=date(2026, 1, 1))
    assert len(events) == 1


# ── collector ───────────────────────────────────────────────────────────────


class FakeFetcher:
    def __init__(self, responses: dict[str, bytes | Exception]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    async def get(self, url: str, **kwargs: Any) -> FetchResult:
        assert kwargs.get("profile") == "sec"
        self.calls.append(url)
        value = self.responses.get(url)
        if value is None:
            raise FetchError(url, 404, "not found")
        if isinstance(value, Exception):
            raise value
        return FetchResult(url=url, status=200, content=value, headers={}, fetched_at=NOW)


def _context(
    tmp_path: Path, http: FakeFetcher, watchlist: list[str]
) -> tuple[CollectorContext, MarketsStore]:
    settings = MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon")
    settings.ref_dir.mkdir(parents=True, exist_ok=True)
    (settings.ref_dir / "company_tickers.json").write_bytes(TICKERS_FIXTURE.read_bytes())
    store = MarketsStore(tmp_path / "m.sqlite")
    store.set_watchlist(watchlist)
    ctx = CollectorContext(settings=settings, store=store, http=http, registry=None, now=lambda: NOW)  # type: ignore[arg-type]
    return ctx, store


def test_collector_stores_reported_events_with_eps(tmp_path: Path) -> None:
    http = FakeFetcher(
        {
            AAPL_SUBMISSIONS_URL: _fixture_bytes("AAPL_submissions.json"),
            AAPL_EPS_URL: _fixture_bytes("AAPL_EarningsPerShareDiluted.json"),
            MSFT_SUBMISSIONS_URL: _fixture_bytes("MSFT_submissions.json"),
            MSFT_EPS_URL: _fixture_bytes("MSFT_EarningsPerShareDiluted.json"),
        }
    )
    ctx, store = _context(tmp_path, http, ["AAPL", "MSFT", "BTC"])
    result = _run(SecEarningsCollector(), ctx)
    assert result.items == 3
    assert result.notes == []
    stored = store.query_corp(date(2026, 1, 1), date(2026, 12, 31), types=["earnings"])
    by_key = {(e.symbol, e.date): e for e in stored}
    assert by_key[("AAPL", date(2026, 11, 2))].fields["eps_actual"] == 2.11
    assert by_key[("MSFT", date(2026, 10, 28))].status == "reported"
    assert set(http.calls) == {AAPL_SUBMISSIONS_URL, AAPL_EPS_URL, MSFT_SUBMISSIONS_URL, MSFT_EPS_URL}


def test_collector_reports_partial_failures_in_notes(tmp_path: Path) -> None:
    http = FakeFetcher(
        {
            AAPL_SUBMISSIONS_URL: _fixture_bytes("AAPL_submissions.json"),
            AAPL_EPS_URL: _fixture_bytes("AAPL_EarningsPerShareDiluted.json"),
        }
    )
    ctx, store = _context(tmp_path, http, ["AAPL", "MSFT"])
    result = _run(SecEarningsCollector(), ctx)
    assert result.items == 2
    assert any("MSFT" in note for note in result.notes)
    assert {e.symbol for e in store.query_corp(date(2026, 1, 1), date(2026, 12, 31), types=["earnings"])} == {
        "AAPL"
    }


def test_collector_raises_when_every_symbol_fails(tmp_path: Path) -> None:
    http = FakeFetcher({AAPL_SUBMISSIONS_URL: FetchError(AAPL_SUBMISSIONS_URL, 503, "down")})
    ctx, _ = _context(tmp_path, http, ["AAPL"])
    with pytest.raises(FetchError):
        _run(SecEarningsCollector(), ctx)


def test_collector_without_sec_symbols_does_nothing(tmp_path: Path) -> None:
    http = FakeFetcher({})
    ctx, _ = _context(tmp_path, http, ["BTC", "SOL"])
    result = _run(SecEarningsCollector(), ctx)
    assert result.items == 0 and http.calls == []
    assert result.notes == ["no SEC-listed symbols in scope"]


class _KV:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    def kv_get(self, key: str) -> Any:
        return self.values.get(key)

    def kv_set(self, key: str, value: Any) -> None:
        self.values[key] = value


def test_symbol_batches_rotate_with_a_cursor() -> None:
    universe = [f"S{i:03d}" for i in range(130)]
    store = _KV()
    first = _next_batch(store, universe)
    second = _next_batch(store, universe)
    third = _next_batch(store, universe)
    assert len(first) == len(second) == MAX_SYMBOLS_PER_RUN == 60
    assert first == universe[:60] and second == universe[60:120]
    assert third == universe[120:] + universe[:50]
    assert store.values[CURSOR_KEY] == 50


def _run(collector: SecEarningsCollector, ctx: CollectorContext) -> Any:
    return asyncio.run(collector.run(ctx))


# ── GET /earnings/history/{symbol} ──────────────────────────────────────────


def test_normalise_symbol_keeps_bist_suffix() -> None:
    assert normalise_symbol(" brk.b ") == "BRK-B"
    assert normalise_symbol("thyao.is") == "THYAO.IS"


def _seed_store(store: MarketsStore) -> None:
    sec = build_earnings_events(
        "AAPL",
        AAPL_CIK,
        _aapl(),
        _eps_rows("AAPL_EarningsPerShareDiluted.json"),
        fetched_at=NOW,
        since=date(2026, 1, 1),
    )
    zacks = CorpEvent(
        id=corp_event_id("earnings", "AAPL", date(2026, 7, 30)),
        type="earnings",
        symbol="AAPL",
        company="Apple Inc.",
        date=date(2026, 7, 30),
        time_of_day="amc",
        status="scheduled",
        fields={"eps_estimate": 2.0, "revenue_estimate": 95000000000.0},
        sources=[ProviderRef(provider="zacks", url="https://www.zacks.com/x", fetched_at=NOW)],
    )
    upsert_merged(store, [*sec, zacks])
    kap_fr = CorpEvent(
        id="kap-fr-1",
        type="filing",
        symbol="THYAO.IS",
        company="TURK HAVA YOLLARI",
        date=date(2026, 8, 12),
        datetime_utc=datetime(2026, 8, 12, 7, 30, tzinfo=UTC),
        status="filed",
        fields={"form": "FR", "subject": "Finansal Rapor", "url": "https://www.kap.org.tr/tr/Bildirim/1"},
        sources=[
            ProviderRef(provider="corp.kap", url="https://www.kap.org.tr/tr/Bildirim/1", fetched_at=NOW)
        ],
    )
    kap_other = kap_fr.model_copy(
        update={
            "id": "kap-other-1",
            "date": date(2026, 8, 13),
            "fields": {
                "form": "ODA",
                "subject": "Özel Durum Açıklaması",
                "url": "https://www.kap.org.tr/tr/Bildirim/2",
            },
        }
    )
    store.upsert_corp_events([kap_fr, kap_other])


def _client(tmp_path: Path) -> TestClient:
    settings = MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon")
    store = MarketsStore(settings.store_path)
    _seed_store(store)
    return TestClient(create_app(settings, start_runner=False, collectors=[]))


def test_history_returns_sec_rows_newest_first_with_surprise(tmp_path: Path) -> None:
    response = _client(tmp_path).get("/v1/markets/earnings/history/AAPL")
    assert response.status_code == 200
    rows = response.json()["data"]
    assert [r["date"] for r in rows] == ["2026-11-02", "2026-07-30"]
    latest, previous = rows
    assert latest["eps_actual"] == 2.11 and latest["fiscal_period"] == "2026Q4"
    assert latest["eps_estimate"] is None and latest["eps_surprise_pct"] is None
    assert latest["sec_url"] == AAPL_SEC_URL and latest["time_of_day"] == "amc"
    assert previous["eps_actual"] == 2.02 and previous["eps_estimate"] == 2.0
    assert previous["eps_surprise_pct"] == 1.0  # (2.02 - 2.00) / 2.00 * 100, computed here
    providers = {s["provider"] for s in previous["sources"]}
    assert providers == {"sec", "zacks"}


def test_history_limit_and_bounds(tmp_path: Path) -> None:
    client = _client(tmp_path)
    limited = client.get("/v1/markets/earnings/history/AAPL", params={"limit": 1}).json()
    assert [r["date"] for r in limited["data"]] == ["2026-11-02"]
    assert client.get("/v1/markets/earnings/history/AAPL", params={"limit": 41}).status_code == 422


def test_history_matches_bist_symbol_and_lists_only_financial_reports(tmp_path: Path) -> None:
    response = _client(tmp_path).get("/v1/markets/earnings/history/thyao")
    rows = response.json()["data"]
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "reported" and row["date"] == "2026-08-12"
    assert row["url"] == "https://www.kap.org.tr/tr/Bildirim/1"
    assert row["sources"][0]["provider"] == "corp.kap"


def test_history_unknown_symbol_is_empty_with_note(tmp_path: Path) -> None:
    body = _client(tmp_path).get("/v1/markets/earnings/history/ZZZZ").json()
    assert body["data"] == []
    assert any("no earnings history" in note for note in body["meta"]["notes"])
    assert [p["provider"] for p in body["meta"]["providers"]] == [
        "corp.sec_earnings",
        "corp.zacks",
        "corp.yahoo",
        "corp.kap",
    ]


def test_an_eps_row_is_attached_to_one_release_only() -> None:
    subs = _submissions(
        [
            _filing("8-K", "2026-01-02", "2026-01-02T14:05:00.000Z", "2.02", "0000000001-26-000020"),
            _filing("8-K", "2026-01-28", "2026-01-28T21:05:00.000Z", "2.02", "0000000001-26-000021"),
        ]
    )
    q4 = _quarter("2025-10-01", "2025-12-31", "2026-01-28", 0.24, 2025, "Q4", "q")
    events = build_earnings_events(
        "TEST", 1, subs, parse_eps_concept(_concept([q4])), fetched_at=NOW, since=date(2025, 1, 1)
    )
    early, release = events
    assert early.date == date(2026, 1, 2) and "eps_actual" not in early.fields
    assert release.date == date(2026, 1, 28) and release.fields["eps_actual"] == 0.24


def test_same_day_8k_and_amendment_keep_the_original_and_its_eps() -> None:
    subs = _submissions(
        [
            _filing("8-K", "2026-05-05", "2026-05-05T20:05:00.000Z", "2.02", "0000000001-26-000010"),
            _filing("8-K/A", "2026-05-05", "2026-05-05T21:05:00.000Z", "2.02", "0000000001-26-000011"),
        ]
    )
    q1 = _quarter("2026-01-01", "2026-03-31", "2026-05-05", 1.25, 2026, "Q1", "a")
    events = build_earnings_events(
        "TEST", 1, subs, parse_eps_concept(_concept([q1])), fetched_at=NOW, since=date(2026, 1, 1)
    )
    assert len(events) == 1
    kept = events[0]
    assert kept.fields["sec_accession"] == "0000000001-26-000010"
    assert kept.fields["eps_actual"] == 1.25
    assert kept.fields["fiscal_period"] == "2026Q1"


def test_eps_stays_on_the_original_release_when_an_amendment_follows_on_a_later_day() -> None:
    subs = _submissions(
        [
            _filing("8-K", "2026-10-21", "2026-10-21T20:05:00.000Z", "2.02", "0000000001-26-000030"),
            _filing("8-K/A", "2026-10-25", "2026-10-25T20:05:00.000Z", "2.02", "0000000001-26-000031"),
        ]
    )
    q3 = _quarter("2026-07-01", "2026-09-30", "2026-11-05", 1.85, 2026, "Q3", "a")
    events = build_earnings_events(
        "TEST", 1, subs, parse_eps_concept(_concept([q3])), fetched_at=NOW, since=date(2026, 1, 1)
    )
    release, amendment = events
    assert release.date == date(2026, 10, 21) and release.fields["sec_accession"] == "0000000001-26-000030"
    assert release.fields["eps_actual"] == 1.85 and release.fields["fiscal_period"] == "2026Q3"
    assert amendment.date == date(2026, 10, 25) and "eps_actual" not in amendment.fields


def test_eps_is_matched_to_the_latest_release_day_when_two_days_fit() -> None:
    subs = _submissions(
        [
            _filing("8-K", "2026-04-30", "2026-04-30T20:05:00.000Z", "2.02", "0000000001-26-000012"),
            _filing("8-K", "2026-05-05", "2026-05-05T20:05:00.000Z", "2.02", "0000000001-26-000013"),
        ]
    )
    q1 = _quarter("2026-01-01", "2026-03-31", "2026-05-06", 1.25, 2026, "Q1", "a")
    events = build_earnings_events(
        "TEST", 1, subs, parse_eps_concept(_concept([q1])), fetched_at=NOW, since=date(2026, 1, 1)
    )
    assert [e.date for e in events] == [date(2026, 4, 30), date(2026, 5, 5)]
    assert "eps_actual" not in events[0].fields
    assert events[1].fields["eps_actual"] == 1.25


@pytest.mark.parametrize(
    "bad_row",
    [
        "not a dict",
        None,
        42,
        {
            "start": "2026-01-01",
            "end": "2026-03-31",
            "filed": "2026-05-01",
            "val": None,
            "fy": 2026,
            "fp": "Q1",
        },
        {
            "start": "2026-01-01",
            "end": "2026-03-31",
            "filed": "2026-05-01",
            "val": True,
            "fy": 2026,
            "fp": "Q1",
        },
        {
            "start": "2026-01-01",
            "end": "2026-03-31",
            "filed": "2026-05-01",
            "val": "1.25",
            "fy": 2026,
            "fp": "Q1",
        },
        {"start": "", "end": "2026-03-31", "filed": "2026-05-01", "val": 1.25, "fy": 2026, "fp": "Q1"},
        {
            "start": "2026-01-01",
            "end": "not-a-date",
            "filed": "2026-05-01",
            "val": 1.25,
            "fy": 2026,
            "fp": "Q1",
        },
        {"start": "2026-01-01", "end": "2026-03-31", "filed": None, "val": 1.25, "fy": 2026, "fp": "Q1"},
        {
            "start": "2026-03-31",
            "end": "2026-01-01",
            "filed": "2026-05-01",
            "val": 1.25,
            "fy": 2026,
            "fp": "Q1",
        },
        {"start": "2026-01-01", "end": "2026-03-31", "filed": "2026-05-01", "val": float("nan"), "fy": 2026},
    ],
)
def test_parse_eps_concept_skips_malformed_rows(bad_row: Any) -> None:
    good = _quarter("2026-04-01", "2026-06-30", "2026-08-01", 2.0, 2026, "Q2", "g")
    rows = parse_eps_concept({"units": {"USD/shares": [bad_row, good]}})
    assert [r["val"] for r in rows] == [2.0]


@pytest.mark.parametrize(
    "units",
    [None, "USD/shares", [], {"USD": []}, {"USD/shares": "2.0"}, {"USD/shares": None}],
)
def test_parse_eps_concept_handles_missing_or_non_list_units(units: Any) -> None:
    assert parse_eps_concept({"units": units} if units is not None else {}) == []
    assert parse_eps_concept({"units": {"USD/shares": units}} if isinstance(units, str) else {}) == []


def test_parse_eps_concept_rejects_non_dict_payload() -> None:
    assert parse_eps_concept([]) == []  # type: ignore[arg-type]
    assert parse_eps_concept({"units": {"USD/shares": "rows"}}) == []


def test_parse_eps_concept_bad_fy_or_fp_leaves_row_unlabelled() -> None:
    row = {
        "start": "2026-04-01",
        "end": "2026-06-30",
        "filed": "2026-08-01",
        "val": 2.0,
        "fy": "2026",
        "fp": None,
    }
    rows = parse_eps_concept(_concept([row]))
    assert len(rows) == 1 and rows[0]["fiscal_period"] is None


@pytest.mark.parametrize(
    ("form", "filed", "accepted", "items", "accession"),
    [
        ("8-K", "", "2026-05-05T20:05:00.000Z", "2.02", "0000000001-26-000030"),  # blank filingDate
        ("8-K", "not-a-date", "2026-05-05T20:05:00.000Z", "2.02", "0000000001-26-000031"),
        ("8-K", "2026-05-05", "2026-05-05T20:05:00.000Z", "2.02", ""),  # blank accessionNumber
        ("8-K", "2026-05-05", "garbage", "2.02", "0000000001-26-000032"),
        (None, "2026-05-05", "2026-05-05T20:05:00.000Z", "2.02", "0000000001-26-000033"),
        ("8-K", "2026-05-05", "2026-05-05T20:05:00.000Z", None, "0000000001-26-000034"),
    ],
)
def test_submissions_with_blank_or_invalid_fields_yield_no_events(
    form: Any, filed: str, accepted: str, items: Any, accession: str
) -> None:
    subs = _submissions([_filing(form, filed, accepted, items, accession)])
    assert reported_dates(subs, since=date(2026, 1, 1)) == []
    assert build_earnings_events("TEST", 1, subs, [], fetched_at=NOW, since=date(2026, 1, 1)) == []


def test_short_parallel_arrays_do_not_crash_and_keep_complete_rows() -> None:
    subs = {
        "name": "Short Co",
        "filings": {
            "recent": {
                "form": ["8-K", "8-K"],
                "filingDate": ["2026-05-05"],  # second row has no filingDate
                "acceptanceDateTime": ["2026-05-05T20:05:00.000Z"],
                "items": ["2.02", "2.02"],
                "accessionNumber": ["0000000001-26-000040", "0000000001-26-000041"],
                "primaryDocument": [],
            }
        },
    }
    found = reported_dates(subs, since=date(2026, 1, 1))
    assert found == [(date(2026, 5, 5), datetime(2026, 5, 5, 20, 5, tzinfo=UTC), "0000000001-26-000040")]
    events = build_earnings_events("SHORT", 1, subs, [], fetched_at=NOW, since=date(2026, 1, 1))
    assert len(events) == 1 and events[0].fields["sec_url"].endswith("/")


@pytest.mark.parametrize("submissions", [None, [], "text", {"filings": None}, {"filings": {"recent": []}}])
def test_malformed_submissions_produce_nothing(submissions: Any) -> None:
    assert reported_dates(submissions, since=date(2026, 1, 1)) == []
    assert build_earnings_events("TEST", 1, submissions, [], fetched_at=NOW, since=date(2026, 1, 1)) == []
