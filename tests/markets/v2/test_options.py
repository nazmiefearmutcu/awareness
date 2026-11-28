"""CBOE put/call ratios, SKEW and VVIX (T12). No network: real fixtures and a fake fetcher."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError, FetchResult
from awareness.markets.models import IndicatorPoint, ProviderRef
from awareness.markets.sentiment.indicators import _cboe_stamp
from awareness.markets.sentiment.options import (
    BACKFILL_CURSOR_KEY,
    NONPUBLISHED_KEY,
    PAGE_URL_TEMPLATE,
    CboeOptionsCollector,
    _recent_missing,
    _RunState,
    daily_page_points,
    parse_cboe_daily_page,
    parse_single_value_history_csv,
)
from awareness.markets.store import MarketsStore

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "cboe"
PAGE_DAY = date(2026, 11, 27)
FETCHED = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)  # a Sunday


def _read(name: str) -> str:
    return (FIXTURES / name).read_bytes().decode("utf-8")


DAILY_HTML = _read("daily_2026-11-27_optionsdata.html")
SKEW_CSV = _read("SKEW_History_tail300.csv")
VVIX_CSV = _read("VVIX_History_tail300.csv")


class FakeHttp:
    """Serves the fixtures for any daily page URL and the CSV URLs; ``fail`` lists URL substrings to refuse."""

    def __init__(
        self, *, daily: str = DAILY_HTML, skew: str = SKEW_CSV, vvix: str = VVIX_CSV, fail=()
    ) -> None:
        self.daily = daily
        self.skew = skew
        self.vvix = vvix
        self.fail = tuple(fail)
        self.calls: list[str] = []

    async def get(self, url: str, **kwargs) -> FetchResult:
        self.calls.append(url)
        if any(token in url for token in self.fail):
            raise FetchError(url, 503, "unavailable")
        if "market_statistics/daily" in url:
            body = self.daily
        elif "SKEW_History" in url:
            body = self.skew
        elif "VVIX_History" in url:
            body = self.vvix
        else:
            raise AssertionError(f"unexpected URL {url}")
        return FetchResult(
            url=url,
            status=200,
            content=body.encode("utf-8"),
            headers={"content-type": "text/html; charset=utf-8"},
            fetched_at=FETCHED,
        )

    def daily_days(self) -> list[date]:
        return [date.fromisoformat(url.split("dt=")[1]) for url in self.calls if "market_statistics" in url]


def _ctx(
    tmp_path: Path, http: FakeHttp, store: MarketsStore | None = None, now: datetime = FETCHED
) -> CollectorContext:
    return CollectorContext(
        settings=MarketsSettings(
            data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon"
        ),
        store=store or MarketsStore(tmp_path / "m.sqlite"),
        http=http,
        registry=None,
        now=lambda: now,
    )


# ── daily page parser ─────────────────────────────────────────────────────


def test_daily_page_maps_six_ratios_and_page_date() -> None:
    snap = parse_cboe_daily_page(DAILY_HTML)
    assert snap.reason is None
    assert snap.page_date == PAGE_DAY
    assert snap.ratios == {
        "cboe.pc.total": 0.83,
        "cboe.pc.index": 1.08,
        "cboe.pc.etp": 0.81,
        "cboe.pc.equity": 0.58,
        "cboe.pc.vix": 0.90,
        "cboe.pc.spx": 1.09,
    }


def test_daily_page_volume_tables_in_meta() -> None:
    snap = parse_cboe_daily_page(DAILY_HTML)
    assert snap.volume["SUM OF ALL PRODUCTS"] == {"call": 5541673, "put": 4625479, "total": 10167152}
    assert snap.volume["EQUITY OPTIONS"] == {"call": 1987376, "put": 1161329, "total": 3148705}
    points = daily_page_points(snap, fetched_at=FETCHED, url=PAGE_URL_TEMPLATE.format(day="2026-11-27"))
    total = next(p for p in points if p.indicator == "cboe.pc.total")
    assert total.meta["volume"]["INDEX OPTIONS"]["put"] == 2376254
    assert all("volume" not in p.meta for p in points if p.indicator != "cboe.pc.total")


def test_daily_points_are_stamped_with_page_date_and_provenance() -> None:
    url = PAGE_URL_TEMPLATE.format(day="2026-11-27")
    points = daily_page_points(parse_cboe_daily_page(DAILY_HTML), fetched_at=FETCHED, url=url)
    assert len(points) == 6
    stamp = _cboe_stamp(PAGE_DAY)
    assert stamp == datetime(2026, 11, 27, 21, 15, tzinfo=UTC)  # 16:15 New York in EST
    for point in points:
        assert point.ts == stamp
        assert point.source.provider == "cboe"
        assert point.source.url == url
        assert point.source.fetched_at == FETCHED


def test_page_without_optionsdata_is_empty_with_reason() -> None:
    snap = parse_cboe_daily_page("<html><body>Service unavailable</body></html>")
    assert snap.page_date is None
    assert snap.ratios == {}
    assert "optionsData" in (snap.reason or "")
    assert daily_page_points(snap, fetched_at=FETCHED, url="u") == []


def test_page_without_selected_date_is_empty_with_reason() -> None:
    broken = DAILY_HTML.replace('\\"selectedDate\\":\\"2026-11-27\\"', "")
    assert broken != DAILY_HTML
    snap = parse_cboe_daily_page(broken)
    assert snap.page_date is None
    assert "selectedDate" in (snap.reason or "")


def test_blank_and_negative_ratio_values_are_skipped() -> None:
    blank_equity = DAILY_HTML.replace('\\"value\\":\\"0.58\\"', '\\"value\\":\\"\\"')
    negative_index = DAILY_HTML.replace('\\"value\\":\\"1.08\\"', '\\"value\\":\\"-1.08\\"')
    snap = parse_cboe_daily_page(blank_equity)
    assert "cboe.pc.equity" not in snap.ratios
    assert snap.ratios["cboe.pc.total"] == 0.83
    assert "cboe.pc.index" not in parse_cboe_daily_page(negative_index).ratios


def test_undecodable_rsc_chunk_is_reported() -> None:
    snap = parse_cboe_daily_page('<script>self.__next_f.push([1,"\\q bad"])</script>')
    assert snap.page_date is None
    assert snap.reason


# ── history CSV parser ────────────────────────────────────────────────────


def test_skew_csv_maps_single_column_rows() -> None:
    points = parse_single_value_history_csv(
        SKEW_CSV, indicator="cboe.skew", column="SKEW", fetched_at=FETCHED, url="u"
    )
    assert len(points) == 300
    last = points[-1]
    assert last.indicator == "cboe.skew"
    assert last.value == pytest.approx(145.9)
    assert last.ts == _cboe_stamp(PAGE_DAY)
    assert last.source.provider == "cboe"


def test_vvix_csv_maps_single_column_rows() -> None:
    points = parse_single_value_history_csv(
        VVIX_CSV, indicator="cboe.vvix", column="VVIX", fetched_at=FETCHED, url="u"
    )
    assert len(points) == 300
    assert points[-1].value == pytest.approx(107.84)


def test_csv_skips_bad_rows_and_rejects_wrong_header() -> None:
    body = "DATE,SKEW\n11/25/2026,142.06\nnot-a-date,1\n11/26/2026,\n11/27/2026,0\n11/30/2026,150\n"
    points = parse_single_value_history_csv(
        body, indicator="cboe.skew", column="SKEW", fetched_at=FETCHED, url="u"
    )
    assert [p.value for p in points] == [142.06, 150.0]
    with pytest.raises(ValueError):
        parse_single_value_history_csv(
            "<html>error</html>", indicator="cboe.skew", column="SKEW", fetched_at=FETCHED, url="u"
        )
    with pytest.raises(ValueError):
        parse_single_value_history_csv(
            SKEW_CSV, indicator="cboe.vvix", column="VVIX", fetched_at=FETCHED, url="u"
        )


# ── collector ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_collector_writes_points_from_fixtures(tmp_path: Path) -> None:
    http = FakeHttp()
    ctx = _ctx(tmp_path, http)
    result = await CboeOptionsCollector().run(ctx)

    total = ctx.store.query_indicator("cboe.pc.total")
    assert [p.value for p in total] == [0.83]  # page date 2026-11-27 only; other days are non-trading here
    assert total[0].ts == _cboe_stamp(PAGE_DAY)
    assert len(ctx.store.query_indicator("cboe.pc.spx")) == 1
    assert len(ctx.store.query_indicator("cboe.skew")) == 300
    assert ctx.store.latest_indicator("cboe.vvix").value == pytest.approx(107.84)
    assert result.items > 0
    assert result.notes and result.notes[-1].startswith("backfill:")


@pytest.mark.asyncio
async def test_recent_scan_fetches_three_business_days_before_today(tmp_path: Path) -> None:
    http = FakeHttp()
    ctx = _ctx(tmp_path, http)
    await CboeOptionsCollector().run(ctx)
    first_three = http.daily_days()[:3]
    # Sunday 2026-11-29 -> the three business days before it, newest first; today is never requested
    assert first_three == [date(2026, 11, 27), date(2026, 11, 26), date(2026, 11, 25)]


def test_recent_missing_skips_weekends_stored_and_non_trading_days(tmp_path: Path) -> None:
    http = FakeHttp()
    ctx = _ctx(tmp_path, http)
    state = _RunState(
        ctx=ctx, today=date(2026, 11, 30), stored={date(2026, 11, 27)}, nonpublished={date(2026, 11, 25)}
    )
    # Monday: Sunday and Saturday are skipped, Friday is stored, Wednesday is non-trading
    assert _recent_missing(state) == [date(2026, 11, 26), date(2026, 11, 24), date(2026, 11, 23)]


@pytest.mark.asyncio
async def test_backfill_cursor_advances_across_runs(tmp_path: Path) -> None:
    store = MarketsStore(tmp_path / "m.sqlite")
    http = FakeHttp()
    await CboeOptionsCollector().run(_ctx(tmp_path, http, store))
    first_run_days = http.daily_days()
    cursor_1 = date.fromisoformat(store.kv_get(BACKFILL_CURSOR_KEY))
    assert cursor_1 < date(2026, 11, 25)
    assert len(first_run_days) == 3 + 30  # three recent days and a 30-day backfill walk

    http.calls.clear()
    await CboeOptionsCollector().run(_ctx(tmp_path, http, store))
    second_run_days = http.daily_days()
    assert second_run_days, "second run should keep backfilling"
    assert max(second_run_days) < cursor_1
    assert date.fromisoformat(store.kv_get(BACKFILL_CURSOR_KEY)) < cursor_1
    nonpublished = {date.fromisoformat(d) for d in store.kv_get(NONPUBLISHED_KEY)}
    assert date(2026, 11, 25) in nonpublished and cursor_1 in nonpublished


async def test_backfill_stops_at_target_count(tmp_path: Path) -> None:
    store = MarketsStore(tmp_path / "m.sqlite")
    stamp_base = _cboe_stamp(PAGE_DAY)
    source = ProviderRef(provider="cboe", url="stored", fetched_at=FETCHED)
    filler = [
        IndicatorPoint(indicator="cboe.pc.total", ts=stamp_base - timedelta(days=i), value=0.9, source=source)
        for i in range(1, 251)
    ]
    store.upsert_indicator_points(filler)
    http = FakeHttp()
    result = await CboeOptionsCollector().run(_ctx(tmp_path, http, store))
    assert store.kv_get(BACKFILL_CURSOR_KEY) is None  # 250 points already stored: no backfill walk
    assert not any(note.startswith("backfill:") for note in result.notes)
    assert len(http.daily_days()) <= 3  # recent scan only


@pytest.mark.asyncio
async def test_single_failing_series_is_a_note(tmp_path: Path) -> None:
    http = FakeHttp(fail=("SKEW_History",))
    ctx = _ctx(tmp_path, http)
    result = await CboeOptionsCollector().run(ctx)
    assert any(note.startswith("SKEW") for note in result.notes)
    assert ctx.store.query_indicator("cboe.skew") == []
    assert ctx.store.latest_indicator("cboe.vvix") is not None


@pytest.mark.asyncio
async def test_all_requests_failing_raises_fetch_error(tmp_path: Path) -> None:
    http = FakeHttp(fail=("cboe.com", "cdn.cboe.com"))
    with pytest.raises(FetchError):
        await CboeOptionsCollector().run(_ctx(tmp_path, http))


@pytest.mark.asyncio
async def test_history_keeps_last_400_days_after_first_import(tmp_path: Path) -> None:
    store = MarketsStore(tmp_path / "m.sqlite")
    store.upsert_indicator_points(
        [
            IndicatorPoint(
                indicator="cboe.skew",
                ts=FETCHED,
                value=1.0,
                source=ProviderRef(provider="cboe", url="stored", fetched_at=FETCHED),
            )
        ]
    )
    full_csv = "DATE,SKEW\n01/02/1990,126.09\n11/27/2026,145.9\n"
    http = FakeHttp(skew=full_csv)
    await CboeOptionsCollector().run(_ctx(tmp_path, http, store))
    kept = store.query_indicator("cboe.skew", since=datetime(1990, 1, 1, tzinfo=UTC))
    assert all(p.ts >= FETCHED - timedelta(days=400) for p in kept)
    assert not any(p.ts.year == 1990 for p in kept)
