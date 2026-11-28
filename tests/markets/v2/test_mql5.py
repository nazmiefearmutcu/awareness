"""MQL5 economic calendar: parser on the real captured page, provenance, and the collector with a fake fetcher."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from awareness.markets.calendar.econ_common import event_id
from awareness.markets.calendar.mql5 import (
    COUNTRY_SLUGS,
    MQL5_URL,
    Mql5CalendarCollector,
    Mql5Row,
    parse_mql5_rows,
    to_econ_events,
)
from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError, FetchResult
from awareness.markets.store import MarketsStore

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "mql5" / "economic_calendar.html"
FETCHED = datetime(2026, 11, 29, 3, 0, tzinfo=UTC)
ALL_TIME = (datetime(2000, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC))


@pytest.fixture(scope="module")
def page() -> str:
    return FIXTURE.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def parsed(page: str):  # type: ignore[no-untyped-def]
    return parse_mql5_rows(page)


@pytest.fixture(scope="module")
def events(parsed):  # type: ignore[no-untyped-def]
    rows, _ = parsed
    return to_econ_events(rows, fetched_at=FETCHED, url=MQL5_URL)


def _find(events, title: str, country: str):  # type: ignore[no-untyped-def]
    matches = [e for e in events if e.title == title and e.country == country]
    assert len(matches) == 1, (title, country, len(matches))
    return matches[0]


def test_row_count_and_counters(parsed) -> None:  # type: ignore[no-untyped-def]
    rows, counters = parsed
    assert len(rows) == 331
    assert counters == {"holidays": 3, "unknown_country": 0, "malformed": 0}
    assert {row.slug for row in rows} <= set(COUNTRY_SLUGS)


def test_holidays_are_skipped(events) -> None:  # type: ignore[no-untyped-def]
    titles = {e.title for e in events}
    assert "Labour Thanksgiving Day" not in titles
    assert "Thanksgiving Day" not in titles
    assert "Guru Nanak Jayanti" not in titles


def test_nz_retail_sales_mapping(events) -> None:  # type: ignore[no-untyped-def]
    event = _find(events, "Retail Sales q/q", "NZ")
    assert event.currency == "NZD"
    assert event.scheduled_at == datetime(2026, 11, 22, 21, 45, tzinfo=UTC)
    assert event.actual == "2.2%"
    assert event.actual_value == 2.2
    assert event.forecast_value == -0.2
    assert event.previous_value == -0.4
    assert event.unit == "%"
    assert event.category == "consumer"
    assert event.importance == 3
    assert event.all_day is False
    assert event.status == "scheduled"  # merge/finalize derives status; the mapper leaves the default


def test_eur_rows_take_country_from_link_slug(events) -> None:  # type: ignore[no-untyped-def]
    france = [e for e in events if e.currency == "EUR" and e.country == "FR"]
    assert france, "France rows must map to FR, not EU"
    assert any(e.title == "3-Month BTF Auction" for e in france)
    eu = [e for e in events if e.currency == "EUR" and e.country == "EU"]
    assert eu, "European Union rows must map to EU"
    assert all(e.currency == "EUR" for e in eu)


def test_html_entity_titles_are_unescaped(events) -> None:  # type: ignore[no-untyped-def]
    assert any(e.title == "S&P Global Manufacturing PMI" for e in events)
    assert not any("&amp;" in e.title for e in events)


def test_missing_values_stay_none(events) -> None:  # type: ignore[no-untyped-def]
    btf = [
        e for e in events if e.title == "3-Month BTF Auction" and e.country == "FR" and e.previous == "2.850%"
    ]
    assert len(btf) == 1
    assert btf[0].actual is None and btf[0].actual_value is None
    assert btf[0].forecast is None and btf[0].forecast_value is None
    assert btf[0].previous_value == 2.85


def test_country_prefixed_currency_values_parse_without_multiplying(events) -> None:  # type: ignore[no-untyped-def]
    # Numbers, units and the record currency code are correct. The displayed sign is a known issue (see below).
    hk = _find(events, "Trade Balance", "HK")
    assert hk.currency == "HKD"
    assert hk.actual_value == -19.3
    assert hk.unit == "B"
    sg = [e for e in events if e.title == "Bank Loans" and e.country == "SG"]
    assert len(sg) == 1
    assert sg[0].currency == "SGD"
    assert sg[0].actual is None and sg[0].actual_value is None
    assert sg[0].forecast_value == 990.258
    assert sg[0].previous_value == 978.787


@pytest.mark.xfail(
    strict=True,
    reason="KNOWN ISSUE: stored display drops the HK$/S$ prefix and shows '$' (reads as US dollars). "
    "Fixing it needs the shared merge (econ_merge) to read prefixed strings; escalated to the owner.",
)
def test_country_currency_sign_is_displayed_correctly(events) -> None:  # type: ignore[no-untyped-def]
    assert _find(events, "Trade Balance", "HK").actual == "HK$-19.300 B"
    sg = [e for e in events if e.title == "Bank Loans" and e.country == "SG"]
    assert sg[0].forecast == "S$990.258 B"


def test_suffix_is_kept_as_unit_not_multiplied(events) -> None:  # type: ignore[no-untyped-def]
    mx = [e for e in events if e.title == "Current Account" and e.country == "MX"]
    assert len(mx) == 1
    assert mx[0].actual_value == 1.142
    assert mx[0].unit == "B"


def test_events_carry_mql5_provenance(events) -> None:  # type: ignore[no-untyped-def]
    assert events
    for event in events:
        assert len(event.sources) == 1
        ref = event.sources[0]
        assert ref.provider == "mql5"
        assert ref.url == MQL5_URL
        assert ref.fetched_at == FETCHED


def test_ids_are_stable_and_follow_event_id(page: str) -> None:
    first, _ = parse_mql5_rows(page)
    second, _ = parse_mql5_rows(page)
    ids_first = [e.id for e in to_econ_events(first, fetched_at=FETCHED, url=MQL5_URL)]
    ids_second = [e.id for e in to_econ_events(second, fetched_at=FETCHED, url=MQL5_URL)]
    assert ids_first == ids_second
    retail = next(r for r in first if r.title == "Retail Sales q/q" and r.country == "NZ")
    assert event_id("NZ", "Retail Sales q/q", retail.when) in ids_first


@pytest.mark.xfail(
    strict=True,
    reason="KNOWN ISSUE: event_id(country, title, UTC date) gives same-day rows one id, so one is dropped. "
    "Needs an owner decision on the shared id contract (time of day in the id or a stable suffix).",
)
def test_same_day_duplicates_are_both_kept(parsed) -> None:  # type: ignore[no-untyped-def]
    rows, _ = parsed
    events = to_econ_events(rows, fetched_at=FETCHED, url=MQL5_URL)
    same_day = [
        r
        for r in rows
        if r.title == "ECB President Lagarde Speech" and r.when.date() == datetime(2026, 11, 30).date()
    ]
    assert len(same_day) == 2
    kept = [
        e
        for e in events
        if e.title == "ECB President Lagarde Speech" and e.scheduled_at.date() == same_day[0].when.date()
    ]
    assert len(kept) == 2


def test_all_day_needs_midnight_and_no_values() -> None:
    midnight = datetime(2026, 11, 26, 0, 0, tzinfo=UTC)
    row = Mql5Row(
        when=midnight,
        currency="USD",
        country="US",
        title="Some Observance",
        slug="united-states",
        actual=None,
        forecast=None,
        previous=None,
    )
    timed = Mql5Row(
        when=midnight,
        currency="USD",
        country="US",
        title="Other Observance",
        slug="united-states",
        actual=None,
        forecast="1.0%",
        previous=None,
    )
    all_day, valued = to_econ_events([row, timed], fetched_at=FETCHED, url=MQL5_URL)
    assert all_day.all_day is True
    assert valued.all_day is False


# ── parser edge cases on small inline pages ────────────────────────────────


def _page(body: str) -> str:
    return f'<html><body><div class="ec-table"><div class="ec-table__body" id="economicCalendarTable">{body}</div></div></body></html>'


def test_layout_without_table_yields_no_rows() -> None:
    rows, counters = parse_mql5_rows("<html><body><p>maintenance</p></body></html>")
    assert rows == []
    assert counters == {"holidays": 0, "unknown_country": 0, "malformed": 0}


def test_empty_document_yields_no_rows() -> None:
    assert parse_mql5_rows("")[0] == []


def test_malformed_and_unknown_country_rows_are_counted() -> None:
    body = (
        '<div class="ec-table__item ec-table__item_inline">not-a-date, NZD, '
        '<a href="/en/economic-calendar/new-zealand/x">X</a>, Actual: 1%</div>'
        '<div class="ec-table__item ec-table__item_inline">2026.11.22 21:45, NZD, '
        '<a href="/en/economic-calendar/atlantis/x">Y</a>, Actual: 1%</div>'
        '<div class="ec-table__item ec-table__item_inline">2026.11.22 21:45, NZD, '
        '<a href="/en/economic-calendar/new-zealand/z">Z</a>, Actual: 1%</div>'
    )
    rows, counters = parse_mql5_rows(_page(body))
    assert [r.title for r in rows] == ["Z"]
    assert counters == {"holidays": 0, "unknown_country": 1, "malformed": 1}


def test_values_with_thousands_commas_are_not_split() -> None:
    body = (
        '<div class="ec-table__item ec-table__item_inline">2026.11.22 21:45, USD, '
        '<a href="/en/economic-calendar/united-states/c">Core Thing</a>, Actual: 1,234K, Forecast: 1,000K, '
        "Previous: 900K</div>"
    )
    rows, _ = parse_mql5_rows(_page(body))
    assert rows[0].actual == "1,234K"
    assert rows[0].forecast == "1,000K"
    events = to_econ_events(rows, fetched_at=FETCHED, url=MQL5_URL)
    assert events[0].actual_value == 1234.0 and events[0].unit == "K"


# ── collector ──────────────────────────────────────────────────────────────


class FakeFetcher:
    def __init__(self, text: str, status: int = 200) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._content = text.encode("utf-8")
        self._status = status

    async def get(self, url: str, **kw) -> FetchResult:  # type: ignore[no-untyped-def]
        self.calls.append((url, kw))
        return FetchResult(
            url=url,
            status=self._status,
            content=self._content,
            headers={"content-type": "text/html; charset=utf-8"},
            fetched_at=FETCHED,
        )


def _ctx(tmp_path: Path, http: FakeFetcher) -> tuple[CollectorContext, MarketsStore]:
    settings = MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon")
    store = MarketsStore(tmp_path / "m.sqlite")
    ctx = CollectorContext(
        settings=settings,
        store=store,
        http=http,
        registry=None,
        now=lambda: datetime(2026, 11, 29, 3, 5, tzinfo=UTC),
    )
    return ctx, store


def test_collector_identity() -> None:
    collector = Mql5CalendarCollector()
    assert collector.name == "econ.mql5"
    assert collector.interval_s == 1800
    assert collector.lock_group == "econ"


async def test_collector_stores_events_and_is_idempotent(tmp_path: Path, page: str) -> None:
    http = FakeFetcher(page)
    ctx, store = _ctx(tmp_path, http)
    collector = Mql5CalendarCollector()

    rows, _ = parse_mql5_rows(page)
    expected = len(to_econ_events(rows, fetched_at=FETCHED, url=MQL5_URL))  # what the mapper keeps today

    first = await collector.run(ctx)
    assert first.items > 0
    assert http.calls == [(MQL5_URL, {"profile": "bot"})]  # one page per run, no undocumented endpoints
    stored = store.query_econ(*ALL_TIME, min_importance=0, limit=100_000)
    assert len(stored) == expected
    retail = [e for e in stored if e.title == "Retail Sales q/q" and e.country == "NZ"]
    assert len(retail) == 1 and retail[0].actual_value == 2.2
    assert any("holiday" in note for note in first.notes)
    assert any("currency prefix" in note for note in first.notes)  # known issue is reported, not silent

    second = await collector.run(ctx)
    assert second.items == 0
    assert len(store.query_econ(*ALL_TIME, min_importance=0, limit=100_000)) == expected
    store.close()


async def test_collector_layout_change_raises(tmp_path: Path) -> None:
    http = FakeFetcher("<html><body><div>new layout</div></body></html>")
    ctx, store = _ctx(tmp_path, http)
    with pytest.raises(FetchError, match="no calendar rows parsed"):
        await Mql5CalendarCollector().run(ctx)
    assert store.query_econ(*ALL_TIME, min_importance=0, limit=10) == []
    store.close()


async def test_collector_notes_unknown_country_slugs(tmp_path: Path) -> None:
    body = (
        '<div class="ec-table__item ec-table__item_inline">2026.11.22 21:45, NZD, '
        '<a href="/en/economic-calendar/new-zealand/z">Z</a>, Actual: 1%</div>'
        '<div class="ec-table__item ec-table__item_inline">2026.11.22 21:45, XXX, '
        '<a href="/en/economic-calendar/atlantis/q">Q</a>, Actual: 1%</div>'
    )
    ctx, store = _ctx(tmp_path, FakeFetcher(_page(body)))
    result = await Mql5CalendarCollector().run(ctx)
    assert result.items == 1
    assert any("atlantis" in note for note in result.notes)
    store.close()
