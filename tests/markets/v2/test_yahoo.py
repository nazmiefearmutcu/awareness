"""Yahoo quoteSummary corporate collector: real fixtures, stale-date handling, crumb flow, store merge."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from awareness.markets.calendar import yahoo as module
from awareness.markets.calendar.corporate import corp_event_id
from awareness.markets.calendar.yahoo import (
    PROVIDER,
    YahooCorporateCollector,
    _window,
    parse_quote_summary,
    yahoo_symbol,
)
from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError
from awareness.markets.models import CorpEvent, ProviderRef
from awareness.markets.store import MarketsStore

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "yahoo"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
FETCHED = NOW
URL = "https://query2.finance.yahoo.com/v10/finance/quoteSummary/X"
FIXTURE_BY_SYMBOL = {
    "AAPL": "quote_summary_AAPL.json",
    "MSFT": "quote_summary_MSFT.json",
    "SAP.DE": "quote_summary_SAP_DE.json",
    "THYAO.IS": "quote_summary_THYAO_IS.json",
}


def _load(symbol: str) -> dict[str, Any]:
    return json.loads((FIXTURES / FIXTURE_BY_SYMBOL[symbol]).read_text(encoding="utf-8"))


def _parse(symbol: str, today: date) -> list[CorpEvent]:
    return parse_quote_summary(_load(symbol), symbol=symbol, fetched_at=FETCHED, url=URL, today=today)


def _by_type(events: list[CorpEvent], type_: str) -> list[CorpEvent]:
    return [e for e in events if e.type == type_]


# ── symbols ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("AAPL", "AAPL"),
        ("aapl", "AAPL"),
        ("BRK-B", "BRK-B"),
        ("THYAO.IS", "THYAO.IS"),
        ("SAP.DE", "SAP.DE"),
        ("SPY", "SPY"),
        ("BTC", ""),
        ("ETH", ""),
        ("SOL", ""),
        ("BTC-USD", ""),
        ("^GSPC", ""),
        ("EURUSD=X", ""),
        ("", ""),
        ("  ", ""),
    ],
)
def test_yahoo_symbol(raw: str, expected: str) -> None:
    assert yahoo_symbol(raw) == expected


# ── parsing on real fixtures ───────────────────────────────────────────────


def test_aapl_earnings_fields_from_fixture() -> None:
    events = _parse("AAPL", date(2026, 11, 10))
    earnings = _by_type(events, "earnings")
    assert len(earnings) == 1
    ev = earnings[0]
    assert ev.id == corp_event_id("earnings", "AAPL", date(2027, 1, 28))
    assert ev.date == date(2027, 1, 28)
    assert ev.symbol == "AAPL"
    assert ev.status == "confirmed"
    assert ev.fields["date_confirmed"] is True
    assert ev.fields["eps_estimate"] == pytest.approx(2.91057)
    assert ev.fields["eps_estimate_low"] == pytest.approx(2.83)
    assert ev.fields["eps_estimate_high"] == pytest.approx(3.18)
    assert ev.fields["revenue_estimate"] == 156429989490
    assert ev.fields["revenue_estimate_low"] == 154257600000
    assert ev.fields["revenue_estimate_high"] == 158132000000
    assert ev.fields["earnings_call_at"] == "2026-11-02T22:00:00+00:00"
    history = ev.fields["eps_history"]
    assert len(history) == 4
    assert history[0] == {
        "period": "-4q",
        "quarter_end": "2025-12-31",
        "eps_actual": 2.84,
        "eps_estimate": pytest.approx(2.6708),
        "surprise_pct": 6.34,
    }
    assert ev.sources == [ProviderRef(provider=PROVIDER, url=URL, fetched_at=FETCHED)]


def test_msft_estimated_earnings_date() -> None:
    ev = _by_type(_parse("MSFT", date(2026, 11, 10)), "earnings")[0]
    assert ev.date == date(2027, 1, 27)
    assert ev.status == "estimated"
    assert ev.fields["date_confirmed"] is False
    assert ev.fields["eps_estimate"] == pytest.approx(4.85492)


def test_sap_de_earnings_confirmed_and_no_dividend_when_ex_date_stale() -> None:
    events = _parse("SAP.DE", date(2026, 11, 10))
    assert [e.date for e in _by_type(events, "earnings")] == [date(2027, 1, 28)]
    # exDividendDate 2026-05-06 is months before the window: no dividend event, and no invented pay date.
    assert _by_type(events, "dividend") == []


def test_dividend_event_from_aapl_fixture() -> None:
    dividends = _by_type(_parse("AAPL", date(2026, 11, 10)), "dividend")
    assert len(dividends) == 1
    ev = dividends[0]
    assert ev.id == corp_event_id("dividend", "AAPL", date(2026, 11, 12), "yahoo")
    assert ev.type == "dividend"
    assert ev.status == "confirmed"
    assert ev.date == date(2026, 11, 12)
    assert ev.fields == {
        "ex_date": "2026-11-12",
        "pay_date": "2026-11-16",
        "annual_rate": 1.08,
        "yield": 0.003,
    }


def test_msft_dividend_is_ex_date_2026_11_19_with_pay_date() -> None:
    dividends = _by_type(_parse("MSFT", date(2026, 11, 10)), "dividend")
    assert [d.date for d in dividends] == [date(2026, 11, 19)]
    assert dividends[0].fields["pay_date"] == "2026-12-10"


def test_stale_thyao_earnings_and_dividend_skipped_at_real_today() -> None:
    # THYAO.IS sample: earnings date 2026-11-04 and ex-dividend 2025-09-02 are in the past on 2026-11-29.
    events = parse_quote_summary(
        _load("THYAO.IS"), symbol="THYAO.IS", fetched_at=FETCHED, url=URL, today=date(2026, 11, 29)
    )
    assert events == []


def test_stale_date_is_noted_by_parser_internals() -> None:
    events, notes = module._parse(
        _load("THYAO.IS"), symbol="THYAO.IS", fetched_at=FETCHED, url=URL, today=date(2026, 11, 29)
    )
    assert events == []
    assert any("in the past" in note for note in notes)
    assert any("too old" in note for note in notes)


def test_thyao_with_upcoming_date_keeps_blank_estimates_as_none() -> None:
    events = _parse("THYAO.IS", date(2026, 11, 4))
    ev = _by_type(events, "earnings")[0]
    assert ev.date == date(2026, 11, 4)
    assert ev.status == "confirmed"
    assert ev.fields["eps_estimate"] is None
    assert ev.fields["revenue_estimate"] is None
    assert "eps_history" not in ev.fields  # the history is empty, so nothing is stored under the event


def test_eps_history_not_stored_without_upcoming_event() -> None:
    payload = _load("AAPL")
    payload["quoteSummary"]["result"][0]["calendarEvents"]["earnings"]["earningsDate"] = []
    events, notes = module._parse(
        payload, symbol="AAPL", fetched_at=FETCHED, url=URL, today=date(2026, 11, 10)
    )
    assert _by_type(events, "earnings") == []
    assert any("not stored" in note for note in notes)


# ── malformed input ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "payload",
    [
        None,
        "not a dict",
        {},
        {"quoteSummary": {"result": None, "error": {"code": "Not Found"}}},
        {"quoteSummary": {"result": []}},
        {"quoteSummary": {"result": ["nope"]}},
    ],
)
def test_malformed_payload_yields_no_events(payload: Any) -> None:
    assert (
        parse_quote_summary(payload, symbol="AAPL", fetched_at=FETCHED, url=URL, today=date(2026, 11, 10))
        == []
    )


def test_blank_and_junk_values_stay_none() -> None:
    payload = {
        "quoteSummary": {
            "result": [
                {
                    "calendarEvents": {
                        "earnings": {
                            "earningsDate": [{"raw": "garbage"}],
                        }
                    }
                }
            ]
        }
    }
    assert (
        parse_quote_summary(payload, symbol="AAPL", fetched_at=FETCHED, url=URL, today=date(2026, 11, 10))
        == []
    )

    payload = {
        "quoteSummary": {
            "result": [
                {
                    "calendarEvents": {
                        "earnings": {
                            "earningsDate": [{"raw": 1801170000}],
                            "earningsAverage": {},
                            "isEarningsDateEstimate": "maybe",
                        },
                        "dividendDate": {},
                    },
                    "summaryDetail": {"dividendRate": {}},
                }
            ]
        }
    }
    events = parse_quote_summary(
        payload, symbol="AAPL", fetched_at=FETCHED, url=URL, today=date(2026, 11, 10)
    )
    ev = _by_type(events, "earnings")[0]
    assert ev.status == "scheduled"  # a non-boolean estimate flag is not guessed at
    assert ev.fields["date_confirmed"] is None
    assert ev.fields["eps_estimate"] is None
    assert ev.fields["earnings_call_at"] is None


def test_window_rotates_and_wraps() -> None:
    items = ["A", "B", "C", "D", "E"]
    assert _window(items, 0, 2) == ["A", "B"]
    assert _window(items, 4, 3) == ["E", "A", "B"]
    assert _window(items, 0, 0) == []
    assert _window([], 0, 3) == []


# ── collector with a fake client ───────────────────────────────────────────


class _Recorder:
    def __init__(self) -> None:
        self.crumb_calls = 0
        self.quote_calls: list[str] = []
        self.quote_params: list[dict[str, str]] = []
        self.user_agents: set[str] = set()
        self.accept_headers: set[str] = set()


def _client_factory(handler_fn, recorder: _Recorder):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        recorder.user_agents.add(request.headers.get("user-agent", ""))
        recorder.accept_headers.add(request.headers.get("accept", ""))
        host = request.url.host
        path = request.url.path
        if host == "fc.yahoo.com":
            return httpx.Response(404, headers={"Set-Cookie": "A3=cookieval; Domain=.yahoo.com; Path=/"})
        if path == "/v1/test/getcrumb":
            recorder.crumb_calls += 1
            return httpx.Response(200, text="crumbabcdef" + str(recorder.crumb_calls % 10), request=request)
        if path.startswith("/v10/finance/quoteSummary/"):
            symbol = path.rsplit("/", 1)[-1]
            recorder.quote_calls.append(symbol)
            recorder.quote_params.append(dict(request.url.params))
            return handler_fn(symbol, request)
        return httpx.Response(500)

    return lambda user_agent: httpx.AsyncClient(
        transport=httpx.MockTransport(handler), headers={"User-Agent": user_agent}, follow_redirects=True
    )


def _fixture_response(symbol: str, request: httpx.Request) -> httpx.Response:
    if symbol not in FIXTURE_BY_SYMBOL:
        return httpx.Response(404, request=request)
    return httpx.Response(200, content=(FIXTURES / FIXTURE_BY_SYMBOL[symbol]).read_bytes(), request=request)


async def _no_sleep(_seconds: float) -> None:
    return None


class _Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def _ctx(tmp_path: Path, store: MarketsStore, now: datetime = NOW) -> CollectorContext:
    settings = MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon")
    return CollectorContext(
        settings=settings,
        store=store,
        http=None,  # type: ignore[arg-type]
        registry=None,  # type: ignore[arg-type]
        now=lambda: now,
    )


def _store(tmp_path: Path) -> MarketsStore:
    return MarketsStore(tmp_path / "m.sqlite")


async def test_collector_stores_events_and_uses_bot_ua_and_crumb(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.set_watchlist(["AAPL", "BTC", "MSFT", "SAP.DE", "THYAO.IS"])
    recorder = _Recorder()
    sleeps = _Sleeps()
    collector = YahooCorporateCollector(
        client_factory=_client_factory(_fixture_response, recorder), sleep=sleeps
    )
    ctx = _ctx(tmp_path, store, now=datetime(2026, 11, 10, 12, tzinfo=UTC))

    result = await collector.run(ctx)

    assert recorder.quote_calls == ["AAPL", "MSFT", "SAP.DE", "THYAO.IS"]  # BTC skipped, watchlist order kept
    assert recorder.crumb_calls == 1
    assert recorder.user_agents == {ctx.settings.bot_user_agent}
    assert recorder.accept_headers == {"*/*"}  # no Accept: application/json header
    assert all(params.get("crumb") == "crumbabcdef1" for params in recorder.quote_params)
    assert all(
        params.get("modules") == "calendarEvents,earnings,earningsHistory,summaryDetail,price"
        for params in recorder.quote_params
    )
    assert sleeps.calls and all(s == 1.0 for s in sleeps.calls)
    assert result.items == len(
        store.query_corp(date(2026, 1, 1), date(2028, 1, 1), types=["earnings", "dividend"])
    )
    aapl = store.get_corp(corp_event_id("earnings", "AAPL", date(2027, 1, 28)))
    assert aapl is not None and aapl.status == "confirmed"
    assert aapl.fields["field_sources"]["eps_estimate"] == PROVIDER
    assert store.get_corp(corp_event_id("dividend", "AAPL", date(2026, 11, 12), "yahoo")) is not None


async def test_collector_refreshes_crumb_once_after_401(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.set_watchlist(["AAPL"])
    recorder = _Recorder()
    state = {"refused": False}

    def handler(symbol: str, request: httpx.Request) -> httpx.Response:
        if not state["refused"]:
            state["refused"] = True
            return httpx.Response(401, request=request)
        return _fixture_response(symbol, request)

    collector = YahooCorporateCollector(client_factory=_client_factory(handler, recorder), sleep=_no_sleep)
    result = await collector.run(_ctx(tmp_path, store))

    assert recorder.crumb_calls == 2  # the first crumb, then one refresh after the 401
    assert recorder.quote_calls == ["AAPL", "AAPL"]
    assert result.items >= 1
    assert store.get_corp(corp_event_id("earnings", "AAPL", date(2027, 1, 28))) is not None


async def test_collector_persistent_403_stops_run_with_fetch_error(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.set_watchlist(["AAPL", "MSFT"])
    recorder = _Recorder()

    def handler(symbol: str, request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, request=request)

    collector = YahooCorporateCollector(client_factory=_client_factory(handler, recorder), sleep=_no_sleep)
    with pytest.raises(FetchError):
        await collector.run(_ctx(tmp_path, store))
    assert recorder.crumb_calls == 2  # one refresh, then stop: no retry loop, no second symbol
    assert recorder.quote_calls == ["AAPL", "AAPL"]


async def test_collector_all_symbols_missing_raises_fetch_error(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.set_watchlist(["ZZZZ"])
    recorder = _Recorder()
    collector = YahooCorporateCollector(
        client_factory=_client_factory(
            lambda symbol, request: httpx.Response(404, request=request), recorder
        ),
        sleep=_no_sleep,
    )
    with pytest.raises(FetchError):
        await collector.run(_ctx(tmp_path, store))


async def test_collector_200_with_null_result_on_every_symbol_is_fetch_error(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.set_watchlist(["AAPL", "MSFT"])
    recorder = _Recorder()
    body = {"quoteSummary": {"result": None, "error": {"code": "Not Found", "description": "No data"}}}

    def handler(symbol: str, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body, request=request)

    collector = YahooCorporateCollector(client_factory=_client_factory(handler, recorder), sleep=_no_sleep)
    with pytest.raises(FetchError):
        await collector.run(_ctx(tmp_path, store))
    assert recorder.quote_calls == ["AAPL", "MSFT"]
    assert store.query_corp(date(2026, 1, 1), date(2028, 1, 1), types=["earnings", "dividend"]) == []


async def test_collector_null_result_symbol_does_not_stop_run(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.set_watchlist(["ZZZZ", "AAPL"])
    recorder = _Recorder()
    body = {"quoteSummary": {"result": None, "error": {"code": "Not Found"}}}

    def handler(symbol: str, request: httpx.Request) -> httpx.Response:
        if symbol == "ZZZZ":
            return httpx.Response(200, json=body, request=request)
        return _fixture_response(symbol, request)

    collector = YahooCorporateCollector(client_factory=_client_factory(handler, recorder), sleep=_no_sleep)
    result = await collector.run(_ctx(tmp_path, store))
    assert recorder.quote_calls == ["AAPL", "ZZZZ"]  # the store returns the watchlist sorted
    assert result.items >= 1
    assert any("without a quoteSummary result" in note for note in result.notes)


async def test_kv_cursor_advances_and_wraps_across_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "SYMBOL_CAP", 3)  # one watchlist symbol leaves room for two extras per run
    store = _store(tmp_path)
    store.set_watchlist(["AAPL"])
    soon = NOW.date() + timedelta(days=3)
    large = [
        CorpEvent(
            id=corp_event_id("earnings", symbol, soon),
            type="earnings",
            symbol=symbol,
            company=symbol,
            date=soon,
            fields={"market_cap": 2.0e11},
            sources=[ProviderRef(provider="nasdaq", fetched_at=NOW)],
        )
        for symbol in ["NFLX", "AMZN", "META", "GOOG", "BABA"]
    ]
    store.upsert_corp_events(large)
    recorder = _Recorder()
    collector = YahooCorporateCollector(
        client_factory=_client_factory(_fixture_response, recorder), sleep=_no_sleep
    )

    windows: list[list[str]] = []
    cursors: list[Any] = []
    for _ in range(3):
        before = len(recorder.quote_calls)
        await collector.run(_ctx(tmp_path, store))
        windows.append(recorder.quote_calls[before:])
        cursors.append(store.kv_get(module.CURSOR_KEY))

    # Extras sorted: AMZN, BABA, GOOG, META, NFLX. Run 3 wraps from index 4 back to index 0.
    assert windows == [["AAPL", "AMZN", "BABA"], ["AAPL", "GOOG", "META"], ["AAPL", "NFLX", "AMZN"]]
    assert cursors == [2, 4, 1]


async def test_collector_reuses_cached_crumb_within_ttl(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.set_watchlist(["AAPL"])
    recorder = _Recorder()
    collector = YahooCorporateCollector(
        client_factory=_client_factory(_fixture_response, recorder), sleep=_no_sleep
    )
    await collector.run(_ctx(tmp_path, store))
    await collector.run(_ctx(tmp_path, store))
    assert recorder.crumb_calls == 1


async def test_collector_adds_large_cap_earnings_symbols_from_store(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.set_watchlist(["AAPL"])
    soon = NOW.date() + timedelta(days=3)
    big = CorpEvent(
        id=corp_event_id("earnings", "NFLX", soon),
        type="earnings",
        symbol="NFLX",
        company="Netflix",
        date=soon,
        fields={"market_cap": 2.0e11},
        sources=[ProviderRef(provider="nasdaq", fetched_at=NOW)],
    )
    small = CorpEvent(
        id=corp_event_id("earnings", "TINY", soon),
        type="earnings",
        symbol="TINY",
        company="Tiny Co",
        date=soon,
        fields={"market_cap": 1.0e9},
        sources=[ProviderRef(provider="nasdaq", fetched_at=NOW)],
    )
    store.upsert_corp_events([big, small])
    recorder = _Recorder()
    collector = YahooCorporateCollector(
        client_factory=_client_factory(_fixture_response, recorder), sleep=_no_sleep
    )
    await collector.run(_ctx(tmp_path, store))
    assert recorder.quote_calls == ["AAPL", "NFLX"]


async def test_collector_no_symbols_returns_empty_result(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.set_watchlist(["BTC", "ETH"])
    recorder = _Recorder()
    collector = YahooCorporateCollector(
        client_factory=_client_factory(_fixture_response, recorder), sleep=_no_sleep
    )
    result = await collector.run(_ctx(tmp_path, store))
    assert result.items == 0
    assert recorder.quote_calls == []


def test_company_name_from_price_module_and_blank_without_it() -> None:
    base = {"quoteSummary": {"result": [{"calendarEvents": {"earnings": {
        "earningsDate": [{"raw": 1797292800}], "isEarningsDateEstimate": False}}}], "error": None}}
    no_name = parse_quote_summary(base, symbol="AAPL", fetched_at=NOW, url="u", today=date(2026, 11, 29))
    assert no_name and no_name[0].company == ""  # never the ticker: a later provider's name wins on merge
    base["quoteSummary"]["result"][0]["price"] = {"longName": "Apple Inc.", "shortName": "Apple"}
    named = parse_quote_summary(base, symbol="AAPL", fetched_at=NOW, url="u", today=date(2026, 11, 29))
    assert named[0].company == "Apple Inc."
