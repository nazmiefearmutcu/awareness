"""v2 optional-key corporate calendars: Alpha Vantage and Finnhub parsers, key handling and collector runs.

Parsers run on fixtures (Alpha Vantage: real CSV captured with the documented ``demo`` key; Finnhub: the
illustrative shape file). Collectors run against a fake fetcher; nothing touches the network.
"""

from __future__ import annotations

import csv
import io
import json
import logging
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from awareness.markets.calendar.corporate import corp_event_id
from awareness.markets.calendar.keyed import (
    ALPHAVANTAGE_URL,
    AlphaVantageCalendarCollector,
    FinnhubCalendarCollector,
    _alphavantage_error,
    _symbol,
    parse_alphavantage_earnings,
    parse_alphavantage_ipos,
    parse_finnhub_earnings,
    parse_finnhub_ipos,
)
from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import Fetcher, FetchError, FetchResult
from awareness.markets.scheduler import V2_FACTORIES
from awareness.markets.store import MarketsStore

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
KEY = "SECRETKEY-123"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "keyed"
AV_EARNINGS_CSV = (FIXTURES / "alphavantage_earnings_demo.csv").read_text(encoding="utf-8")
AV_IPO_CSV = (FIXTURES / "alphavantage_ipo_demo.csv").read_text(encoding="utf-8")
FH_EARNINGS_TEXT = (FIXTURES / "finnhub_earnings.json").read_text(encoding="utf-8")
FH_IPO_TEXT = (FIXTURES / "finnhub_ipo.json").read_text(encoding="utf-8")
AV_SHOWN = "https://www.alphavantage.co/query?function=EARNINGS_CALENDAR&horizon=3month&apikey=***"


def _settings(tmp_path: Path, **keys: str | None) -> MarketsSettings:
    base: dict[str, Any] = {"alphavantage_api_key": None, "finnhub_api_key": None}
    base.update(keys)
    return MarketsSettings(
        data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon", **base
    )


def _result(url: str, body: str, *, content_type: str = "text/csv") -> FetchResult:
    return FetchResult(
        url=url,
        status=200,
        content=body.encode("utf-8"),
        headers={"content-type": content_type},
        fetched_at=NOW,
    )


class FakeFetcher:
    """Stands in for ``ctx.http``: ``handler(url, params)`` returns a FetchResult or raises."""

    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    async def get(self, url: str, **kw: Any) -> FetchResult:
        self.calls.append({"url": url, **kw})
        return self.handler(url, dict(kw.get("params") or {}))


def _ctx(tmp_path: Path, http: FakeFetcher, **keys: str | None) -> CollectorContext:
    return CollectorContext(
        settings=_settings(tmp_path, **keys),
        store=MarketsStore(tmp_path / "m.sqlite"),
        http=http,  # type: ignore[arg-type]
        registry=None,  # type: ignore[arg-type]
        now=lambda: NOW,
    )


def _av_handler(earnings: str | Exception, ipo: str | Exception):
    def handle(url: str, params: dict[str, str]) -> FetchResult:
        outcome = earnings if params.get("function") == "EARNINGS_CALENDAR" else ipo
        if isinstance(outcome, Exception):
            raise outcome
        return _result(url, outcome)

    return handle


def _fh_handler(earnings: str | Exception, ipo: str | Exception):
    def handle(url: str, params: dict[str, str]) -> FetchResult:
        outcome = earnings if url.endswith("/earnings") else ipo
        if isinstance(outcome, Exception):
            raise outcome
        return _result(url, outcome, content_type="application/json")

    return handle


# ── Alpha Vantage parsers on the captured fixture ─────────────────────────


def test_av_earnings_fixture_maps_fields() -> None:
    events = parse_alphavantage_earnings(AV_EARNINGS_CSV, fetched_at=NOW, url=AV_SHOWN)
    rows = list(csv.DictReader(io.StringIO(AV_EARNINGS_CSV)))
    expected = [r for r in rows if r["symbol"].strip() and r["name"].strip() and r["reportDate"].strip()]
    assert len(events) == len(expected) > 500

    bosc = next(e for e in events if e.symbol == "BOSC")
    assert bosc.id == corp_event_id("earnings", "BOSC", date(2026, 11, 30))
    assert bosc.type == "earnings"
    assert bosc.company == "B.O.S. BETTER ONLINE SOLUTIONS"
    assert bosc.date == date(2026, 11, 30)
    assert bosc.time_of_day == "bmo"
    assert bosc.status == "scheduled"
    assert bosc.fields == {"fiscal_period_end": "2026-09-30", "currency": "USD"}
    assert [s.provider for s in bosc.sources] == ["alphavantage"]
    assert bosc.sources[0].url == AV_SHOWN

    cang = next(e for e in events if e.symbol == "CANG")
    assert cang.time_of_day == "amc"
    assert cang.fields["eps_estimate"] == -0.35

    aiv = next(e for e in events if e.symbol == "AIV")
    assert aiv.time_of_day == "unknown"
    assert "eps_estimate" not in aiv.fields

    assert {e.time_of_day for e in events} <= {"bmo", "amc", "unknown"}


def test_av_ipo_fixture_zero_prices_are_absent() -> None:
    events = parse_alphavantage_ipos(AV_IPO_CSV, fetched_at=NOW, url=AV_SHOWN)
    assert [e.symbol for e in events] == ["CPQI", "CPQL"]
    first = events[0]
    assert first.id == corp_event_id("ipo", "CPQI", date(2026, 11, 30), "Northern Lights Fund Trust III")
    assert first.type == "ipo"
    assert first.status == "scheduled"
    assert first.exchange == "NYSE"
    # Demo rows carry 0 for both bounds: "not set", so no price field is invented.
    assert first.fields == {"currency": "USD", "exchange": "NYSE"}


# ── Alpha Vantage edge cases ───────────────────────────────────────────────


def test_av_skips_malformed_rows_and_keeps_valid_ones() -> None:
    text = (
        "symbol,name,reportDate,fiscalDateEnding,estimate,currency,timeOfTheDay\n"
        "GOOD,Good Co,2026-12-10,2026-10-31,1.25,USD,pre-market\n"
        "NODATE,No Date Co,,2026-10-31,1.0,USD,\n"
        "BADDATE,Bad Date Co,2026/12/10,2026-10-31,1.0,USD,\n"
        "NONAME,,2026-12-11,2026-10-31,1.0,USD,\n"
        ",Blank Symbol,2026-12-12,2026-10-31,1.0,USD,\n"
        "WEIRD,Weird Co,2026-12-13,2026-10-31,n/a,USD,during-market\n"
    )
    events = parse_alphavantage_earnings(text, fetched_at=NOW, url=AV_SHOWN)
    assert [e.symbol for e in events] == ["GOOD", "WEIRD"]
    assert events[0].time_of_day == "bmo"
    assert events[0].fields["eps_estimate"] == 1.25
    assert events[1].time_of_day == "unknown"
    assert "eps_estimate" not in events[1].fields


def test_av_unexpected_csv_header_raises() -> None:
    with pytest.raises(FetchError, match="unexpected CSV header"):
        parse_alphavantage_earnings("foo,bar\n1,2\n", fetched_at=NOW, url=AV_SHOWN)


@pytest.mark.parametrize(
    "body",
    [
        '{"Information": "Our standard API rate limit is 25 requests per day."}',
        '{"Note": "Thank you for using Alpha Vantage! API call frequency is 5 calls per minute."}',
        '{"Error Message": "Invalid API call."}',
        '{"unexpected": true}',
        '{"Information": ',
    ],
)
def test_av_json_payloads_raise_instead_of_parsing_as_csv(body: str) -> None:
    with pytest.raises(FetchError):
        _alphavantage_error(body, AV_SHOWN)


def test_av_csv_body_is_not_an_error() -> None:
    _alphavantage_error(AV_EARNINGS_CSV, AV_SHOWN)  # no raise


# ── Finnhub parsers on the shape fixture ──────────────────────────────────


def test_finnhub_earnings_maps_status_time_and_fiscal_period() -> None:
    events = parse_finnhub_earnings(json.loads(FH_EARNINGS_TEXT), fetched_at=NOW, url="https://finnhub.io/x")
    assert [e.symbol for e in events] == ["ACME", "BOLT", "CRUX", "BRK-B"]  # BADD has an unparseable date

    acme = events[0]
    assert acme.id == corp_event_id("earnings", "ACME", date(2026, 11, 30))
    assert acme.status == "reported"
    assert acme.time_of_day == "bmo"
    assert acme.fields["eps_actual"] == 1.52
    assert acme.fields["eps_estimate"] == 1.31
    assert acme.fields["revenue_actual"] == 8120000000.0
    assert acme.fields["fiscal_period"] == "2026Q3"
    assert acme.sources[0].provider == "finnhub"

    bolt = events[1]
    assert bolt.status == "scheduled"
    assert bolt.time_of_day == "amc"
    assert "eps_actual" not in bolt.fields
    assert "revenue_actual" not in bolt.fields
    assert bolt.fields["revenue_estimate"] == 512000000.0

    crux = events[2]
    assert crux.time_of_day == "unknown"
    assert crux.fields == {}

    brk = events[3]
    assert brk.symbol == "BRK-B"
    assert brk.time_of_day == "dmh"
    assert brk.status == "reported"  # epsActual 0 is a reported value, not absent
    assert brk.fields["eps_actual"] == 0.0
    assert brk.fields["revenue_actual"] == 0.0


def test_finnhub_ipos_map_status_and_price() -> None:
    events = parse_finnhub_ipos(json.loads(FH_IPO_TEXT), fetched_at=NOW, url="https://finnhub.io/x")
    assert len(events) == 4
    exrb, sample, demo, withdrawn = events

    assert exrb.id == corp_event_id("ipo", "EXRB", date(2026, 12, 5), "Example Robotics Inc")
    assert exrb.type == "ipo"
    assert exrb.status == "priced"
    assert exrb.exchange == "NASDAQ"
    assert exrb.fields == {"price": 12.5, "shares": 5000000, "deal_value": 62500000.0, "exchange": "NASDAQ"}

    # Blank symbol -> None; "expected" -> scheduled; a price range is not a number, so price stays absent.
    assert sample.symbol is None
    assert sample.id == corp_event_id("ipo", None, date(2026, 12, 9), "Sample Fund Trust")
    assert sample.status == "scheduled"
    assert "price" not in sample.fields
    assert "shares" not in sample.fields

    assert demo.status == "filed"
    assert demo.symbol is None
    assert demo.fields["shares"] == 2000000

    assert withdrawn.status == "withdrawn"
    assert withdrawn.symbol == "WDCO"


@pytest.mark.parametrize(
    "payload",
    [{"error": "Invalid API key."}, {}, {"earningsCalendar": "oops"}, [1, 2]],
)
def test_finnhub_bad_payloads_raise(payload: Any) -> None:
    with pytest.raises(FetchError):
        parse_finnhub_earnings(payload, fetched_at=NOW, url="https://finnhub.io/x")


def test_finnhub_error_message_is_surfaced() -> None:
    with pytest.raises(FetchError, match="Invalid API key"):
        parse_finnhub_ipos({"error": "Invalid API key."}, fetched_at=NOW, url="https://finnhub.io/x")


# ── enabled() and the key ─────────────────────────────────────────────────


@pytest.mark.parametrize(("value", "expected"), [(None, False), ("", False), ("   ", False), (KEY, True)])
def test_enabled_follows_the_configured_key(tmp_path: Path, value: str | None, expected: bool) -> None:
    av = _settings(tmp_path, alphavantage_api_key=value)
    fh = _settings(tmp_path, finnhub_api_key=value)
    assert AlphaVantageCalendarCollector.enabled(av) is expected
    assert FinnhubCalendarCollector.enabled(fh) is expected


def test_collectors_declare_name_interval_and_lock_group() -> None:
    assert AlphaVantageCalendarCollector.name == "corp.alphavantage"
    assert AlphaVantageCalendarCollector.interval_s == 43200
    assert AlphaVantageCalendarCollector.lock_group == "corp"
    assert FinnhubCalendarCollector.name == "corp.finnhub"
    assert FinnhubCalendarCollector.interval_s == 21600
    assert FinnhubCalendarCollector.lock_group == "corp"


def test_both_collectors_are_preregistered() -> None:

    assert ("awareness.markets.calendar.keyed", "AlphaVantageCalendarCollector") in V2_FACTORIES
    assert ("awareness.markets.calendar.keyed", "FinnhubCalendarCollector") in V2_FACTORIES


# ── collector runs with a fake fetcher ────────────────────────────────────


async def test_av_run_makes_exactly_two_requests_and_stores_events(tmp_path: Path) -> None:
    http = FakeFetcher(_av_handler(AV_EARNINGS_CSV, AV_IPO_CSV))
    ctx = _ctx(tmp_path, http, alphavantage_api_key=KEY)
    result = await AlphaVantageCalendarCollector().run(ctx)

    assert len(http.calls) == 2
    assert all(call["url"] == ALPHAVANTAGE_URL for call in http.calls)
    assert all(call["params"]["apikey"] == KEY for call in http.calls)
    assert result.notes == []
    assert result.items > 500

    stored = ctx.store.get_corp(corp_event_id("earnings", "BOSC", date(2026, 11, 30)))
    assert stored is not None
    assert stored.time_of_day == "bmo"
    ipos = ctx.store.query_corp(date(2026, 11, 1), date(2027, 1, 31), types=["ipo"])
    assert {e.symbol for e in ipos} == {"CPQI", "CPQL"}
    for event in ctx.store.query_corp(date(2026, 11, 1), date(2027, 1, 31), types=["earnings", "ipo"]):
        for ref in event.sources:
            assert KEY not in (ref.url or "")
            assert "apikey=***" in (ref.url or "")


async def test_av_key_absent_from_notes_when_one_request_fails(tmp_path: Path) -> None:
    refusal = FetchError(
        f"{ALPHAVANTAGE_URL}?function=EARNINGS_CALENDAR&apikey={KEY}", 429, f"rate limited for apikey={KEY}"
    )
    http = FakeFetcher(_av_handler(refusal, AV_IPO_CSV))
    ctx = _ctx(tmp_path, http, alphavantage_api_key=KEY)
    result = await AlphaVantageCalendarCollector().run(ctx)

    assert len(result.notes) == 1
    assert "alphavantage earnings not stored" in result.notes[0]
    assert KEY not in " ".join(result.notes)
    assert "apikey=***" in result.notes[0]
    assert ctx.store.query_corp(date(2026, 11, 1), date(2027, 1, 31), types=["ipo"])


async def test_av_information_payload_becomes_a_note(tmp_path: Path) -> None:
    limit = '{"Information": "Our standard API rate limit is 25 requests per day."}'
    http = FakeFetcher(_av_handler(limit, AV_IPO_CSV))
    ctx = _ctx(tmp_path, http, alphavantage_api_key=KEY)
    result = await AlphaVantageCalendarCollector().run(ctx)
    assert any("rate limit" in note for note in result.notes)
    assert ctx.store.query_corp(date(2026, 11, 1), date(2027, 1, 31), types=["earnings"]) == []


async def test_av_total_failure_raises_with_redacted_error(tmp_path: Path) -> None:
    boom = FetchError(f"{ALPHAVANTAGE_URL}?apikey={KEY}", 503, f"upstream down apikey={KEY}")
    http = FakeFetcher(_av_handler(boom, boom))
    ctx = _ctx(tmp_path, http, alphavantage_api_key=KEY)
    with pytest.raises(FetchError) as caught:
        await AlphaVantageCalendarCollector().run(ctx)
    assert KEY not in str(caught.value)
    assert KEY not in caught.value.message
    assert "apikey=***" in caught.value.url


async def test_av_run_without_key_fetches_nothing(tmp_path: Path) -> None:
    http = FakeFetcher(_av_handler(AV_EARNINGS_CSV, AV_IPO_CSV))
    ctx = _ctx(tmp_path, http)
    result = await AlphaVantageCalendarCollector().run(ctx)
    assert http.calls == []
    assert result.items == 0
    assert result.notes


async def test_finnhub_run_requests_window_and_stores_events(tmp_path: Path) -> None:
    http = FakeFetcher(_fh_handler(FH_EARNINGS_TEXT, FH_IPO_TEXT))
    ctx = _ctx(tmp_path, http, finnhub_api_key=KEY)
    result = await FinnhubCalendarCollector().run(ctx)

    assert len(http.calls) == 2
    assert {call["url"] for call in http.calls} == {
        "https://finnhub.io/api/v1/calendar/earnings",
        "https://finnhub.io/api/v1/calendar/ipo",
    }
    for call in http.calls:
        assert call["params"]["token"] == KEY
        assert call["params"]["from"] == "2026-11-22"  # today - 7
        assert call["params"]["to"] == "2026-12-29"  # today + 30
    assert result.notes == []
    acme = ctx.store.get_corp(corp_event_id("earnings", "ACME", date(2026, 11, 30)))
    assert acme is not None and acme.status == "reported"
    for event in ctx.store.query_corp(date(2026, 11, 1), date(2027, 1, 31), types=["earnings", "ipo"]):
        for ref in event.sources:
            assert KEY not in (ref.url or "")
            assert "token=***" in (ref.url or "")


async def test_finnhub_malformed_json_is_a_note_and_key_is_hidden(tmp_path: Path) -> None:
    http = FakeFetcher(_fh_handler("<html>blocked</html>", FH_IPO_TEXT))
    ctx = _ctx(tmp_path, http, finnhub_api_key=KEY)
    result = await FinnhubCalendarCollector().run(ctx)
    assert len(result.notes) == 1
    assert "malformed JSON" in result.notes[0]
    assert KEY not in " ".join(result.notes)


async def test_finnhub_partial_failure_keeps_other_endpoint(tmp_path: Path) -> None:
    refusal = FetchError(
        f"https://finnhub.io/api/v1/calendar/earnings?token={KEY}", 429, f"token={KEY} limited"
    )
    http = FakeFetcher(_fh_handler(refusal, FH_IPO_TEXT))
    ctx = _ctx(tmp_path, http, finnhub_api_key=KEY)
    result = await FinnhubCalendarCollector().run(ctx)
    assert len(result.notes) == 1
    assert KEY not in result.notes[0]
    assert ctx.store.query_corp(date(2026, 11, 1), date(2027, 1, 31), types=["ipo"])


async def test_finnhub_total_failure_raises_redacted(tmp_path: Path) -> None:
    refusal = FetchError(f"https://finnhub.io/api/v1/calendar/ipo?token={KEY}", 403, f"forbidden token={KEY}")
    http = FakeFetcher(_fh_handler(refusal, refusal))
    ctx = _ctx(tmp_path, http, finnhub_api_key=KEY)
    with pytest.raises(FetchError) as caught:
        await FinnhubCalendarCollector().run(ctx)
    assert KEY not in str(caught.value)
    assert "token=***" in caught.value.url


async def test_finnhub_run_without_key_fetches_nothing(tmp_path: Path) -> None:
    http = FakeFetcher(_fh_handler(FH_EARNINGS_TEXT, FH_IPO_TEXT))
    ctx = _ctx(tmp_path, http)
    result = await FinnhubCalendarCollector().run(ctx)
    assert http.calls == []
    assert result.notes


async def test_alphavantage_and_finnhub_merge_into_one_row(tmp_path: Path) -> None:
    """AIV reports 2026-11-30 at both providers: one row, the stronger status, both provenance refs."""
    ctx = _ctx(
        tmp_path,
        FakeFetcher(_av_handler(AV_EARNINGS_CSV, AV_IPO_CSV)),
        alphavantage_api_key=KEY,
        finnhub_api_key=KEY,
    )
    await AlphaVantageCalendarCollector().run(ctx)

    aiv_payload = {
        "earningsCalendar": [
            {
                "date": "2026-11-30",
                "epsActual": 1.1,
                "epsEstimate": 1.0,
                "hour": "bmo",
                "quarter": 3,
                "revenueActual": None,
                "revenueEstimate": None,
                "symbol": "AIV",
                "year": 2026,
            }
        ]
    }
    finnhub_http = FakeFetcher(_fh_handler(json.dumps(aiv_payload), json.dumps({"ipoCalendar": []})))
    ctx.http = finnhub_http  # type: ignore[assignment]
    await FinnhubCalendarCollector().run(ctx)

    merged = ctx.store.get_corp(corp_event_id("earnings", "AIV", date(2026, 11, 30)))
    assert merged is not None
    assert merged.status == "reported"
    assert (
        merged.company == "APARTMENT INVESTMENT AND MANAGEMENT COMPANY"
    )  # first named provider keeps its name
    assert {ref.provider for ref in merged.sources} == {"alphavantage", "finnhub"}
    assert merged.fields["eps_actual"] == 1.1
    assert merged.fields["eps_estimate"] == 1.0
    assert merged.fields["field_sources"]["eps_actual"] == "finnhub"


# ── review fixes: key never logged, symbol convention, company and IPO status ──

AIV_FINNHUB_PAYLOAD = {
    "earningsCalendar": [
        {
            "date": "2026-11-30",
            "epsActual": 1.1,
            "epsEstimate": 1.0,
            "hour": "bmo",
            "quarter": 3,
            "revenueActual": None,
            "revenueEstimate": None,
            "symbol": "AIV",
            "year": 2026,
        }
    ]
}


async def test_request_log_never_carries_the_key(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """httpx logs each request URL at INFO with its query string; during a keyed run the key must not reach any
    log record, and the logger levels are left as they were."""
    caplog.set_level(logging.DEBUG)
    # Another test may have run the service's logging setup, which quiets httpx to WARNING; make sure httpx
    # logs its request line here so the scrubber is actually exercised (restored by monkeypatch-free finally).
    httpx_logger = logging.getLogger("httpx")
    previous_level = httpx_logger.level
    httpx_logger.setLevel(logging.INFO)
    levels_before = {name: logging.getLogger(name).level for name in ("httpx", "httpcore")}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text='{"ipoCalendar": []}'))
    fetcher = Fetcher(_settings(tmp_path), transport=transport)
    try:
        await FinnhubCalendarCollector().run(_ctx(tmp_path, fetcher, finnhub_api_key=KEY))  # type: ignore[arg-type]
        levels_after = {name: logging.getLogger(name).level for name in ("httpx", "httpcore")}
    finally:
        await fetcher.aclose()
        httpx_logger.setLevel(previous_level)
    assert levels_after == levels_before
    assert any(record.name == "httpx" for record in caplog.records)  # the request was logged, then scrubbed
    assert any("token=***" in record.getMessage() for record in caplog.records)
    assert KEY not in caplog.text
    assert all(KEY not in record.getMessage() for record in caplog.records)

    assert not logging.getLogger("httpx").filters  # the scrubber is removed after the run


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("thyao.is", "THYAO.IS"),
        ("THYAO.IS", "THYAO.IS"),
        ("BRK.B", "BRK-B"),
        ("BRK-B", "BRK-B"),
        ("bf.b", "BF-B"),
        ("  aapl ", "AAPL"),
        ("", None),
        (None, None),
    ],
)
def test_symbol_convention(raw: str | None, expected: str | None) -> None:
    assert _symbol(raw) == expected


def test_bist_and_share_class_symbols_survive_the_parsers() -> None:
    text = (
        "symbol,name,reportDate,fiscalDateEnding,estimate,currency,timeOfTheDay\n"
        "THYAO.IS,Turk Hava Yollari AO,2026-12-10,2026-09-30,1.0,TRY,\n"
        "BRK.B,Berkshire Hathaway Inc,2026-12-11,2026-09-30,1.0,USD,\n"
    )
    events = parse_alphavantage_earnings(text, fetched_at=NOW, url=AV_SHOWN)
    assert [e.symbol for e in events] == ["THYAO.IS", "BRK-B"]
    assert events[0].id == corp_event_id("earnings", "THYAO.IS", date(2026, 12, 10))

    finnhub = parse_finnhub_earnings(
        {"earningsCalendar": [{"date": "2026-12-10", "symbol": "THYAO.IS", "hour": "", "epsActual": None}]},
        fetched_at=NOW,
        url="https://finnhub.io/x",
    )
    assert finnhub[0].symbol == "THYAO.IS"
    assert finnhub[0].id == corp_event_id("earnings", "THYAO.IS", date(2026, 12, 10))


def test_finnhub_earnings_never_store_the_ticker_as_company() -> None:
    events = parse_finnhub_earnings(json.loads(FH_EARNINGS_TEXT), fetched_at=NOW, url="https://finnhub.io/x")
    assert events
    assert all(e.company == "" for e in events)
    assert all(e.company != e.symbol for e in events)


async def test_finnhub_first_then_alphavantage_fills_the_company(tmp_path: Path) -> None:
    """Finnhub stores AIV without a name; a later Alpha Vantage run supplies the real company name."""
    finnhub_http = FakeFetcher(_fh_handler(json.dumps(AIV_FINNHUB_PAYLOAD), json.dumps({"ipoCalendar": []})))
    ctx = _ctx(tmp_path, finnhub_http, finnhub_api_key=KEY, alphavantage_api_key=KEY)
    await FinnhubCalendarCollector().run(ctx)
    before = ctx.store.get_corp(corp_event_id("earnings", "AIV", date(2026, 11, 30)))
    assert before is not None
    assert before.company == ""

    ctx.http = FakeFetcher(_av_handler(AV_EARNINGS_CSV, AV_IPO_CSV))  # type: ignore[assignment]
    await AlphaVantageCalendarCollector().run(ctx)
    merged = ctx.store.get_corp(corp_event_id("earnings", "AIV", date(2026, 11, 30)))
    assert merged is not None
    assert merged.company == "APARTMENT INVESTMENT AND MANAGEMENT COMPANY"
    assert merged.status == "reported"
    assert {ref.provider for ref in merged.sources} == {"alphavantage", "finnhub"}


def test_finnhub_ipo_blank_or_unmapped_status_is_skipped_not_guessed() -> None:
    def row(name: str, status: str | None) -> dict[str, Any]:
        item: dict[str, Any] = {"date": "2026-12-05", "exchange": "NASDAQ", "name": name, "symbol": None}
        if status is not None:
            item["status"] = status
        return item

    payload = {
        "ipoCalendar": [
            row("Blank Status Co", ""),
            row("Odd Status Co", "rescheduled"),
            row("Missing Status Co", None),
            row("Known Co", "Priced"),
        ]
    }
    events = parse_finnhub_ipos(payload, fetched_at=NOW, url="https://finnhub.io/x")
    assert [e.company for e in events] == ["Known Co"]
    assert events[0].status == "priced"
