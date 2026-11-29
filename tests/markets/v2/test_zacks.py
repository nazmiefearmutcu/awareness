"""Zacks earnings calendar: field mapping on real payloads, edge cases, the collector run and the merge."""

from __future__ import annotations

import asyncio
import calendar
import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from awareness.markets.calendar.corp_merge import upsert_merged
from awareness.markets.calendar.corporate import corp_event_id
from awareness.markets.calendar.zacks import (
    DATE_FIX_KEY,
    ZacksEarningsCollector,
    decode_zacks_payload,
    parse_zacks_payload,
    zacks_url,
)
from awareness.markets.collectors.base import CollectorContext
from awareness.markets.config import MarketsSettings
from awareness.markets.http import FetchError, FetchResult
from awareness.markets.models import CorpEvent, ProviderRef
from awareness.markets.store import MarketsStore

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v2" / "zacks"
PAST_DAY = date(2026, 11, 25)
PAST_DAY_2 = date(2026, 11, 20)
FUTURE_DAY = date(2026, 12, 2)
NOW = datetime(2026, 11, 28, 21, 0, tzinfo=UTC)  # Saturday: the past days are before "today"


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _parse(text: str, day: date, fetched_at: datetime = NOW) -> list[CorpEvent]:
    return parse_zacks_payload(text, day=day, fetched_at=fetched_at, url=zacks_url(day))


def _by_symbol(events: list[CorpEvent]) -> dict[str, CorpEvent]:
    return {event.symbol: event for event in events if event.symbol}


def _mutate(text: str, fn: Any) -> str:
    """Apply ``fn`` to the decoded rows of a real payload and re-serialise it in the same JS shape."""
    body = text.strip()[len("window.app_data = ") :].rstrip().rstrip(";")
    doc = json.loads(body)
    fn(doc["data"])
    return "window.app_data = " + json.dumps(doc) + ";"


# ── URL and payload shape ───────────────────────────────────────────────────


def test_url_uses_utc_noon_timestamp_for_the_day() -> None:
    # Zacks reads the stamp in US Central time: 00:00 UTC would be the previous day there (verified live 2026-11-29).
    ts = calendar.timegm(FUTURE_DAY.timetuple()) + 12 * 3600
    url = zacks_url(FUTURE_DAY)
    assert ts % 86400 == 12 * 3600
    assert url.startswith("https://www.zacks.com/includes/classes/z2_class_calendarfunctions_data.php?")
    assert f"date={ts}&" in url
    assert url.endswith(f"&_={ts}")
    assert "calltype=eventscal" in url and "type=1" in url


def test_payload_without_app_data_is_rejected() -> None:
    with pytest.raises(ValueError):
        decode_zacks_payload("<html>blocked</html>")


def test_payload_with_no_data_list_is_rejected() -> None:
    with pytest.raises(ValueError):
        decode_zacks_payload('window.app_data = { "rows" : [] };')


def test_empty_day_gives_no_events() -> None:
    assert _parse('window.app_data = { "data" : [  ] };', PAST_DAY) == []


# ── field mapping on real payloads ──────────────────────────────────────────


def test_row_counts_on_real_fixtures_are_complete() -> None:
    # pagesize=50 did not cap the 2026-11-20 day (62 rows), so no truncation is assumed.
    assert len(_parse(_load("zacks_2026-11-25.js"), PAST_DAY)) == 51
    assert len(_parse(_load("zacks_2026-11-20.js"), PAST_DAY_2)) == 62
    assert len(_parse(_load("zacks_2026-12-02.js"), FUTURE_DAY)) == 45


def test_reported_row_maps_verified_columns() -> None:
    events = _by_symbol(_parse(_load("zacks_2026-11-25.js"), PAST_DAY))
    bby = events["BBY"]
    assert bby.id == corp_event_id("earnings", "BBY", PAST_DAY)
    assert bby.type == "earnings"
    assert bby.company == "Best Buy"
    assert bby.date == PAST_DAY
    assert bby.time_of_day == "bmo"
    assert bby.status == "reported"
    assert bby.fields == {
        "eps_estimate": 1.48,
        "eps_actual": 1.62,
        "eps_surprise": 0.14,
        "eps_surprise_pct": 9.46,
        "market_cap_musd": 21514.0,
    }
    assert bby.sources == [
        ProviderRef(provider="zacks", url=zacks_url(PAST_DAY), fetched_at=NOW),
    ]


def test_negative_estimate_surprise_pct_uses_absolute_base() -> None:
    kss = _by_symbol(_parse(_load("zacks_2026-11-25.js"), PAST_DAY))["KSS"]
    assert kss.fields["eps_estimate"] == -0.01
    assert kss.fields["eps_actual"] == 0.32
    assert kss.fields["eps_surprise"] == 0.33
    assert kss.fields["eps_surprise_pct"] == 3300.0


def test_zero_surprise_is_kept_not_dropped() -> None:
    mdt = _by_symbol(_parse(_load("zacks_2026-11-25.js"), PAST_DAY))["MDT"]
    assert mdt.fields["eps_surprise"] == 0.0
    assert mdt.fields["eps_surprise_pct"] == 0.0


def test_missing_estimate_keeps_actual_only() -> None:
    bzun = _by_symbol(_parse(_load("zacks_2026-11-25.js"), PAST_DAY))["BZUN"]
    assert bzun.status == "reported"
    assert bzun.fields["eps_actual"] == -0.12
    for key in ("eps_estimate", "eps_surprise", "eps_surprise_pct"):
        assert key not in bzun.fields


def test_unreported_past_row_is_unconfirmed_with_only_market_cap() -> None:
    cmpgy = _by_symbol(_parse(_load("zacks_2026-11-25.js"), PAST_DAY))["CMPGY"]
    assert cmpgy.status == "unconfirmed"
    assert cmpgy.fields == {"market_cap_musd": 61148.0}


def test_dash_time_maps_to_unknown_and_na_market_cap_is_absent() -> None:
    events = _by_symbol(_parse(_load("zacks_2026-11-25.js"), PAST_DAY))
    ggal = events["GGAL"]
    assert ggal.time_of_day == "unknown"
    assert ggal.fields["market_cap_musd"] == 4282.0
    gahc = events["GAHC"]
    assert "market_cap_musd" not in gahc.fields


def test_upcoming_row_has_estimate_only_and_scheduled_status() -> None:
    events = _parse(_load("zacks_2026-12-02.js"), FUTURE_DAY, fetched_at=datetime(2026, 11, 28, tzinfo=UTC))
    ntap = _by_symbol(events)["NTAP"]
    assert ntap.company == "NetApp"
    assert ntap.time_of_day == "amc"
    assert ntap.status == "scheduled"
    assert ntap.fields == {"eps_estimate": 2.14, "market_cap_musd": 32409.0}
    for event in events:
        assert "eps_actual" not in event.fields
        assert "eps_surprise" not in event.fields
        assert "eps_surprise_pct" not in event.fields


def test_html_and_entities_are_stripped_from_company_and_symbol() -> None:
    def edit(rows: list[list[Any]]) -> None:
        rows[0][1] = '<span title="Dick&#39;s &amp; Co" >Dick&#39;s &amp; Co</span>'
        rows[0][0] = '<a rel="brk.b" class="x"><span class="hoverquote-symbol">BRK.B</span></a>'

    events = parse_zacks_payload(
        _mutate(_load("zacks_2026-11-25.js"), edit), day=PAST_DAY, fetched_at=NOW, url=zacks_url(PAST_DAY)
    )
    first = events[0]
    assert first.company == "Dick's & Co"
    assert first.symbol == "BRK-B"
    assert first.id == corp_event_id("earnings", "BRK-B", PAST_DAY)


# ── edge cases ──────────────────────────────────────────────────────────────


def test_row_without_company_is_skipped() -> None:
    def edit(rows: list[list[Any]]) -> None:
        rows[0][1] = '<span title="" ></span>'

    base = len(_parse(_load("zacks_2026-11-25.js"), PAST_DAY))
    events = _parse(_mutate(_load("zacks_2026-11-25.js"), edit), PAST_DAY)
    assert len(events) == base - 1
    assert "BBY" not in _by_symbol(events)


def test_unknown_cell_count_is_skipped_not_guessed() -> None:
    def edit(rows: list[list[Any]]) -> None:
        rows.append(rows[0] + ["extra"])

    base = len(_parse(_load("zacks_2026-11-25.js"), PAST_DAY))
    assert len(_parse(_mutate(_load("zacks_2026-11-25.js"), edit), PAST_DAY)) == base


def test_inconsistent_surprise_is_dropped_but_estimate_and_actual_are_kept() -> None:
    def edit(rows: list[list[Any]]) -> None:
        bby = next(row for row in rows if "Best Buy" in row[1])
        bby[6] = "+0.50"  # does not equal 1.62 - 1.48
        bby[7] = "+33.78%"

    bby = _by_symbol(_parse(_mutate(_load("zacks_2026-11-25.js"), edit), PAST_DAY))["BBY"]
    assert bby.fields["eps_estimate"] == 1.48
    assert bby.fields["eps_actual"] == 1.62
    assert "eps_surprise" not in bby.fields
    assert "eps_surprise_pct" not in bby.fields


def test_malformed_numeric_cell_becomes_none() -> None:
    def edit(rows: list[list[Any]]) -> None:
        bby = next(row for row in rows if "Best Buy" in row[1])
        bby[2] = "n/a soon"  # market cap junk

    bby = _by_symbol(_parse(_mutate(_load("zacks_2026-11-25.js"), edit), PAST_DAY))["BBY"]
    assert "market_cap_musd" not in bby.fields
    assert bby.fields["eps_actual"] == 1.62


# ── collector run with a fake fetcher ───────────────────────────────────────


class FakeHttp:
    """Serves one payload per requested day; ``FetchError`` instances are raised for the days they are keyed to."""

    def __init__(self, by_day: dict[date, str | Exception], default: str | None = None) -> None:
        self.by_day = by_day
        self.default = default
        self.calls: list[str] = []

    async def get(self, url: str, **kwargs: Any) -> FetchResult:
        self.calls.append(url)
        day = datetime.fromtimestamp(int(re.search(r"date=(\d+)", url).group(1)), UTC).date()
        outcome = self.by_day.get(day, self.default)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is None:
            raise FetchError(url, 503, "provider down")
        return FetchResult(url=url, status=200, content=outcome.encode("utf-8"), headers={}, fetched_at=NOW)


class FakeSleep:
    """Records every pause the collector asks for instead of waiting."""

    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def _ctx(tmp_path: Path, http: FakeHttp) -> CollectorContext:
    settings = MarketsSettings(data_dir=tmp_path / "m", autostart_runner=False, sentiment_backend="lexicon")
    return CollectorContext(
        settings=settings,
        store=MarketsStore(tmp_path / "m.sqlite"),
        http=http,  # type: ignore[arg-type]
        registry=None,  # type: ignore[arg-type]
        now=lambda: NOW,
    )


def _business_days(today: date) -> list[date]:
    days = []
    cursor = today - timedelta(days=3)
    while cursor <= today + timedelta(days=45):
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


EMPTY = 'window.app_data = { "data" : [  ] };'


def test_collector_identity() -> None:
    collector = ZacksEarningsCollector()
    assert collector.name == "corp.zacks"
    assert collector.interval_s == 3600 * 3
    assert collector.lock_group == "corp"


def test_collector_run_walks_business_days_and_stores_events(tmp_path: Path) -> None:
    http = FakeHttp(
        {PAST_DAY: _load("zacks_2026-11-25.js"), FUTURE_DAY: _load("zacks_2026-12-02.js")}, default=EMPTY
    )
    ctx = _ctx(tmp_path, http)
    result = asyncio.run(ZacksEarningsCollector(sleep=FakeSleep()).run(ctx))

    expected = _business_days(NOW.date())
    assert len(http.calls) == len(expected)
    assert result.items == 51 + 45
    assert result.notes == []
    bby = ctx.store.get_corp(corp_event_id("earnings", "BBY", PAST_DAY))
    assert bby is not None and bby.status == "reported"
    ntap = ctx.store.get_corp(corp_event_id("earnings", "NTAP", FUTURE_DAY))
    assert ntap is not None and ntap.status == "scheduled"


def test_collector_awaits_at_least_one_second_between_day_requests(tmp_path: Path) -> None:
    http = FakeHttp({PAST_DAY: _load("zacks_2026-11-25.js")}, default=EMPTY)
    sleep = FakeSleep()
    asyncio.run(ZacksEarningsCollector(sleep=sleep).run(_ctx(tmp_path, http)))

    # one pause before every request except the first, each at least 1.0 s
    assert len(sleep.calls) == len(http.calls) - 1
    assert len(sleep.calls) > 0
    assert all(gap >= 1.0 for gap in sleep.calls)


def test_collector_partial_day_failure_is_a_note(tmp_path: Path) -> None:
    http = FakeHttp(
        {PAST_DAY: FetchError("u", 503, "down"), FUTURE_DAY: _load("zacks_2026-12-02.js")},
        default=EMPTY,
    )
    result = asyncio.run(ZacksEarningsCollector(sleep=FakeSleep()).run(_ctx(tmp_path, http)))
    assert result.items == 45
    assert any(note.startswith("2026-11-25") for note in result.notes)


def test_three_consecutive_failures_stop_the_run_early(tmp_path: Path) -> None:
    http = FakeHttp(
        {
            PAST_DAY: _load("zacks_2026-11-25.js"),
            date(2026, 11, 26): FetchError("u", 503, "down"),
            date(2026, 11, 27): FetchError("u", 503, "down"),
            date(2026, 11, 30): FetchError("u", 503, "down"),
        },
        default=EMPTY,
    )
    result = asyncio.run(ZacksEarningsCollector(sleep=FakeSleep()).run(_ctx(tmp_path, http)))
    assert len(http.calls) == 4  # 11-25 ok, then three failing business days, then stop
    assert result.items == 51
    assert any("stopped" in note for note in result.notes)


def test_all_days_failing_raises_fetch_error(tmp_path: Path) -> None:
    http = FakeHttp({}, default=None)
    with pytest.raises(FetchError):
        asyncio.run(ZacksEarningsCollector(sleep=FakeSleep()).run(_ctx(tmp_path, http)))
    assert len(http.calls) == 3


# ── merge with another provider ─────────────────────────────────────────────


def test_zacks_and_yahoo_events_with_same_id_keep_both_sources(tmp_path: Path) -> None:
    store = MarketsStore(tmp_path / "m.sqlite")
    yahoo = CorpEvent(
        id=corp_event_id("earnings", "BBY", PAST_DAY),
        type="earnings",
        symbol="BBY",
        company="Best Buy",
        date=PAST_DAY,
        time_of_day="bmo",
        status="reported",
        fields={"eps_estimate": 1.5},
        sources=[ProviderRef(provider="yahoo", url="https://example.invalid/yahoo", fetched_at=NOW)],
    )
    upsert_merged(store, [yahoo])
    zacks_events = _parse(_load("zacks_2026-11-25.js"), PAST_DAY)
    upsert_merged(store, zacks_events)
    merged = store.get_corp(corp_event_id("earnings", "BBY", PAST_DAY))
    assert merged is not None
    assert len(merged.sources) == 2
    assert {ref.provider for ref in merged.sources} == {"zacks", "yahoo"}


def test_first_run_after_the_date_fix_drops_shifted_zacks_only_rows(tmp_path: Path) -> None:
    http = FakeHttp({FUTURE_DAY: _load("zacks_2026-12-02.js")}, default=EMPTY)
    ctx = _ctx(tmp_path, http)
    shifted = CorpEvent(id=corp_event_id("earnings", "CRM", FUTURE_DAY + timedelta(days=1)), type="earnings",
                        symbol="CRM", company="Salesforce", date=FUTURE_DAY + timedelta(days=1),
                        sources=[ProviderRef(provider="zacks", fetched_at=NOW)])
    shared = CorpEvent(id=corp_event_id("earnings", "AAPL", FUTURE_DAY), type="earnings", symbol="AAPL",
                       company="Apple", date=FUTURE_DAY, sources=[ProviderRef(provider="zacks", fetched_at=NOW),
                                                 ProviderRef(provider="sec", fetched_at=NOW)])
    ctx.store.upsert_corp_events([shifted, shared])
    result = asyncio.run(ZacksEarningsCollector(sleep=FakeSleep()).run(ctx))
    assert ctx.store.get_corp(shifted.id) is None
    assert ctx.store.get_corp(shared.id) is not None
    assert ctx.store.kv_get(DATE_FIX_KEY)["removed"] == 1
    assert any("one-day date shift" in n for n in result.notes)
    again = asyncio.run(ZacksEarningsCollector(sleep=FakeSleep()).run(ctx))
    assert not any("date shift" in n for n in again.notes)
